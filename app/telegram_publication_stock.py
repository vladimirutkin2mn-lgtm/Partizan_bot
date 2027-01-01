"""Project the current actions onto a fresh Telegram selection. No grants or writes."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from uuid import UUID

from app.action_preparation_basis import ACTION_BASIS_NAMESPACE, content_fingerprint
from app.customer_execution_boundary import is_telegram_group_review_only, telegram_group_draft_visible
from app.customer_telegram_communities import telegram_handle, timestamp
from app.distribution_execution_schemas import DistributionExperimentView
from app.distribution_play_service import InMemoryDistributionPlayService
from app.distribution_schemas import DistributionActionView
from app.product_revisions import require_current_result
from app.telegram_channel_review import restored_comment_current
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_cadence import CLOSABLE_GROUP_FAILURES, GroupDeliveryHistory
from app.telegram_group_delivery import account_retry_at, review_delivery
from app.telegram_group_draft_scope import resolve_group_review
from app.telegram_group_format import GROUP_REPLY_WINDOW, latest_group_message
from app.telegram_message_cadence import (
    AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS,
    CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
    TELEGRAM_CHANNEL_COMMENT_INTERVAL,
    telegram_message_history,
)
from app.telegram_paid_messages import PRICE_FAILURES
from app.telegram_participation_target import outdated_channel_post
from app.telegram_public_post_links import canonical_public_post
from app.telegram_publication_language import action_language_blocker
from app.telegram_review_sender import telegram_review_sender

_OPEN = {"PREPARED", "APPROVED"}
_CANDIDATES = {"PENDING", "GROUP_DRAFT_PENDING", "ELIGIBLE", "GROUP_DRAFT_AVAILABLE"}
_COUNTED = {"READY", "AVAILABLE"}


@dataclass(frozen=True, slots=True)
class Target:
    handle: str
    surface: str
    reason: str


@dataclass(frozen=True, slots=True)
class Stock:
    targets: tuple[Target, ...]
    partial: bool

    def count(self, surface):
        return sum(t.surface == surface and t.reason in _COUNTED for t in self.targets)

    def public(self):
        ready = sum(t.reason == "READY" for t in self.targets)
        available = sum(t.reason == "AVAILABLE" for t in self.targets)
        return {
            "ready": ready,
            "available": available,
            "excluded": len(self.targets) - ready - available,
            "partial": self.partial,
            "targets": [asdict(t) for t in self.targets],
        }


class _StockReads:
    """One calculation only. Never reuse these observations for a second decision or a write."""

    def __init__(self, store):
        self.source = store
        self.ephemeral = store.ephemeral
        self.rows = {}
        self.receipt_history = None

    def preload(self, namespace, keys):
        if not hasattr(self.source, "get_many"):
            return
        keys = list(dict.fromkeys(keys))
        rows = self.source.get_many(namespace, keys)
        for key in keys:
            self.rows[namespace, key] = rows.get(key)

    def get(self, namespace, key):
        if (namespace, key) not in self.rows:
            self.rows[namespace, key] = self.source.get(namespace, key)
        return self.rows[namespace, key]

    def list_namespace(self, namespace, *, match=None):
        if namespace != CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE:
            return self.source.list_namespace(namespace, match=match)
        if self.receipt_history is None or self.receipt_history[0] != match:
            self.receipt_history = (match, self.source.list_namespace(namespace, match=match))
        return self.receipt_history[1]


def _entries(store, product, project):
    experiments = store.list_namespace("distribution_experiment", match={"product_id": str(product)})
    store.preload("distribution_action", (str(exp.get("action_id")) for exp in experiments))
    for exp in experiments:
        raw = store.get("distribution_action", str(exp.get("action_id"))) or {}
        if raw.get("platform") != "TELEGRAM" or raw.get("action_type") not in {
            "COMMENT",
            "REPLY",
            "STANDALONE_POST",
        }:
            continue
        meta = raw.get("operational_metadata") or {}
        if not telegram_group_draft_visible(meta, project) or meta.get("customer_project_id") not in (
            None,
            str(project),
        ):
            continue
        if (
            raw.get("id") != exp.get("action_id")
            or raw.get("experiment_id") != exp.get("id")
            or raw.get("opportunity_id") != exp.get("opportunity_id")
        ):
            raise ValueError("Inconsistent Telegram action")
        yield DistributionActionView.model_validate(raw), DistributionExperimentView.model_validate(exp), None


def _fresh_question(meta, target, now):
    latest = latest_group_message(meta, target.rsplit("/", 1)[0])
    if not latest or canonical_public_post(latest.get("url")) != target:
        return None
    published = timestamp(latest.get("published_at"))
    if not published or not published <= now < published + GROUP_REPLY_WINDOW:
        return None
    if meta.get("target_published_at") and timestamp(meta["target_published_at"]) != published:
        return None
    text = latest.get("text")
    return text.strip() if isinstance(text, str) else None


class _Review:
    """Request-local joins only. A reservation can protect against duplicates without adding supply."""

    def __init__(self, store, product, project, run, now):
        self.store, self.product, self.project, self.now = store, product, project, now
        self.connection = store.get("customer_telegram_connection", str(project)) or {}
        self.owner = store.get("customer_acquisition_projects", str(project)) or {}
        self.access = TelegramCommunityRestrictionMemory(store)
        self.started = timestamp(run.get("attempted_at") or run["last_success_at"])
        entries = list(_entries(store, product, project))
        store.preload(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, (str(a.id) for a, _, _ in entries))
        self.history = GroupDeliveryHistory(store, project, product, now=now, entries=entries)
        self.actions = defaultdict(list)
        self.plays = {}
        self.packs = {}
        self.planned = {}
        self.scoped = "telegram_play_ids" in run
        if self.scoped or entries:
            try:
                current = InMemoryDistributionPlayService(store).get(product)
            except KeyError:
                current = None
            if current and current.product_id == product:
                scope = run.get("telegram_play_ids")
                self.plays = {
                    p.id: p
                    for p in current.plays
                    if p.platform == "TELEGRAM"
                    and p.product_id == product
                    and (scope is None or str(p.id) in scope)
                }
            mapping = store.get("audience_distribution_map", str(product)) or {}
            if mapping.get("product_id") == str(product):
                require_current_result(store, product, mapping.get("product_revision_id"))
                opportunities = {
                    o["id"]: o for o in mapping.get("opportunities", ()) if o.get("platform") == "TELEGRAM"
                }
                for play in self.plays.values():
                    opportunity = opportunities.get(str(play.opportunity_id)) or {}
                    meta = opportunity.get("metadata") or {}
                    url = meta.get("action_target_url")
                    handle, mode = telegram_handle(url), meta.get("action_target_mode")
                    if (
                        play.status == "READY"
                        and handle
                        and handle == telegram_handle(opportunity.get("url"))
                        and play.action_type
                        == {
                            "CHANNEL_COMMENT": "COMMENT",
                            "GROUP_REPLY": "REPLY",
                            "STANDALONE_POST": "STANDALONE_POST",
                        }.get(mode)
                    ):
                        self.planned[handle, mode] = (play, meta)
        if entries:
            for pack in store.list_namespace(
                "telegram_profile_conversion_pack",
                match={
                    "project_id": str(project),
                },
            ):
                if pack.get("status") != "ARCHIVED":
                    key = pack.get("action_id")
                    order = (pack.get("updated_at", ""), pack.get("id", ""))
                    if key not in self.packs or order > self.packs[key][0]:
                        self.packs[key] = (order, pack.get("status"))
        for action, exp, _ in entries:
            surface = "CHANNEL" if action.action_type == "COMMENT" else "GROUP"
            self.actions[surface, telegram_handle(action.target_url)].append((action, exp))
        self.retry = account_retry_at(store, self.connection, now)

    def _current(self, action, exp):
        return exp.distribution_play_id in self.plays or (
            action.prepared_at and timestamp(action.prepared_at) >= self.started
        )

    def _receipt(self, action):
        receipt = self.store.get(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, str(action.id))
        if receipt is None:
            return None
        if receipt.get("action_id") != str(action.id):
            return "UNKNOWN"
        if receipt.get("outcome") == "EXECUTED":
            published = timestamp(receipt.get("published_at"))
            return "HANDLED" if published and published <= self.now else "UNKNOWN"
        detail = receipt.get("metadata") or {}
        code = detail.get("error_code")
        if (
            receipt.get("outcome") != "FAILED"
            or detail.get("provider_error_type")
            or code in AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS
            or code not in CLOSABLE_GROUP_FAILURES
        ):
            return "UNKNOWN"
        return "PAID" if code == "PAID_MESSAGE_REQUIRED" else "BLOCKED"

    def _reply_current(self, action, target):
        # Never repair a missing original question using a more recent observation.
        _, native = self.planned.get((telegram_handle(target), "GROUP_REPLY"), (None, {}))
        question = _fresh_question(native, target, self.now)
        original = action.content_payload.get("context_text")
        binding = action.operational_metadata
        basis = self.store.get(ACTION_BASIS_NAMESPACE, str(action.id)) or {}
        peer = binding.get("telegram_target_entity_id")
        return (
            question
            and isinstance(original, str)
            and original.strip() == question
            and type(peer) is int
            and peer > 0
            and peer == native.get("telegram_entity_id")
            and str(binding.get("telegram_draft_account_id")) == str(self.connection.get("telegram_user_id"))
            and content_fingerprint(question) == binding.get("telegram_reply_text_sha256")
            and basis.get("action_id") == str(action.id)
            and basis.get("target_fingerprint") == content_fingerprint(action.target_url)
        )

    def _pending(self, action, exp, post_id):
        if receipt := self._receipt(action):
            return receipt
        meta = action.operational_metadata
        review_only = is_telegram_group_review_only(action)
        play = self.plays.get(exp.distribution_play_id)
        if meta.get("telegram_group_review_archived") or (not review_only and not play):
            return "OLD_PLAN"
        if (
            exp.status not in {"DRAFT", "APPROVED"}
            or not (action.content_text or "").strip()
            or meta.get("customer_execution_request_id")
            or meta.get("customer_publish_confirmation_required")
            or meta.get("customer_skipped_target")
            or self.owner.get("product_id") != str(self.product)
            or (self.owner.get("channel_publisher_modes") or {}).get("TELEGRAM") != "CLIENT_OWNED"
            or telegram_review_sender(self.store, self.project, action, self.connection)[0]
        ):
            return "BLOCKED"
        if review_only or meta.get("telegram_group_review_previous_play"):
            review = resolve_group_review(self.store, self.product, self.project, action)
            if not review.assignment or review.assignment[0].id not in self.plays:
                return "OLD_PLAN" if review.blocker == "GROUP_PLAN_REQUIRED" else "BLOCKED"
        elif (
            play.status != "READY"
            or play.action_type != action.action_type
            or play.opportunity_id != action.opportunity_id
            or play.selected_identity_id != action.distribution_identity_id
        ):
            return "OLD_PLAN"
        if action.action_type in {"REPLY", "COMMENT"}:
            target = canonical_public_post(action.target_url)
            if not target or (post_id and target.rsplit("/", 1)[-1] != str(post_id)):
                return "NO_CONTEXT"
            if action.action_type == "REPLY" and not self._reply_current(action, target):
                return "NO_CONTEXT"
            if action.action_type == "COMMENT":
                saved = self.store.get("audience_distribution_opportunity", str(action.opportunity_id)) or {}
                native = saved.get("metadata") or {}
                if outdated_channel_post(native, target, self.now) or not restored_comment_current(
                    self.store, self.project, self.product, action
                ):
                    return "NO_CONTEXT"
        if action.action_type != "COMMENT":
            delivery = review_delivery(
                self.store,
                self.project,
                action,
                None,
                connection=self.connection,
                now=self.now,
                group=self.history.status(action),
                retry_at=self.retry,
                current=True,
            )
            if delivery.status == "DELIVERY_UNKNOWN":
                return "UNKNOWN"
            if delivery.status in PRICE_FAILURES:
                return "PAID" if delivery.status == "PAID_MESSAGE_REQUIRED" else "BLOCKED"
            if delivery.blocker:
                return {"FRESH_CONTEXT_REQUIRED": "NO_CONTEXT", "COOLDOWN": "COOLDOWN"}.get(
                    delivery.status,
                    "BLOCKED",
                )
        pack = self.packs.get(str(action.id))
        if (pack and pack[1] != "APPLIED") or action_language_blocker(self.store, self.product, action):
            return "BLOCKED"
        return "COOLDOWN" if self.retry else "READY"

    def reason(self, row, surface):
        # The cadence history also records ambiguous attempts. A pause is not proof
        # that the attempt completed and must not open a new verification budget.
        for action, exp in self.actions[surface, row.handle]:
            if action.status in _OPEN or self._current(action, exp):
                if self._receipt(action) == "UNKNOWN":
                    return "UNKNOWN"
        if row.access_failure == "PAID_MESSAGE_REQUIRED":
            return "PAID"
        if row.reason == "PROCESSED" or row.draft_reason == "HANDLED":
            return "HANDLED"
        if row.access != "READY" or row.reason not in _CANDIDATES:
            return "BLOCKED"
        if row.comment_review not in (None, "RESTORED"):
            return "OLD_PLAN"
        # No newer topic for a replacement. The saved standalone still has
        # to pass _pending, including the context required after a delivery.
        no_new_topic = row.draft_reason == "NO_FRESH_CONTEXT"
        if row.draft_reason == "UNSUITABLE_CONTEXT" or (
            no_new_topic and (row.reason != "PENDING" or row.mode != "STANDALONE_POST")
        ):
            return "NO_CONTEXT"
        if self.access.get(self.project, row.handle):
            return "BLOCKED"
        access = self.access.latest_access(self.project, row.handle) or {}
        checked = timestamp(access.get("checked_at"))
        play, meta = self.planned.get((row.handle, row.mode), (None, {}))
        post_id = row.latest_message_id
        if row.mode != "STANDALONE_POST" and meta:
            post = canonical_public_post(meta.get("action_target_url"))
            if not post:
                return "NO_CONTEXT"
            if row.mode == "GROUP_REPLY":
                if not _fresh_question(meta, post, self.now):
                    return "NO_CONTEXT"
            elif outdated_channel_post(meta, post, self.now):
                return "NO_CONTEXT"
            post_id = int(post.rsplit("/", 1)[-1])
        if checked and checked >= self.started:
            if checked > self.now:
                return "UNKNOWN"
            if access.get("reason") == "PAID_MESSAGE_REQUIRED":
                return "PAID"
            if access.get("status") != "READY":
                return "BLOCKED"
            if surface == "CHANNEL":
                if post_id and access.get("post_id") not in (None, post_id):
                    return "NO_CONTEXT"
                post_id = post_id or access.get("post_id")
        if surface == "CHANNEL" and (account := self.connection.get("telegram_user_id")):
            _, sent, last_post = telegram_message_history(
                self.store,
                account,
                comment_channel=row.handle,
                source_community_id=meta.get("telegram_entity_id"),
            )
            if (sent and self.now - sent < TELEGRAM_CHANNEL_COMMENT_INTERVAL) or (
                last_post and post_id and post_id <= last_post + 2
            ):
                return "COOLDOWN"

        # A past post in the same chat must not consume the new post. A pending
        # group action, however, reserves both reply and standalone formats.
        pending, closed = [], []
        for action, exp in self.actions[surface, row.handle]:
            if action.status in _OPEN:
                if (
                    surface == "CHANNEL"
                    and row.reason == "ELIGIBLE"
                    and exp.distribution_play_id not in self.plays
                ):
                    continue
                result = self._pending(action, exp, post_id)
                if no_new_topic and action.action_type != "STANDALONE_POST" and result == "READY":
                    result = "NO_CONTEXT"
                pending.append(result)
            elif self._current(action, exp):
                if (
                    post_id
                    and action.action_type != "STANDALONE_POST"
                    and not str(
                        action.target_url,
                    ).endswith(f"/{post_id}")
                ):
                    continue
                closed.append(
                    self._receipt(action) or ("SKIPPED" if action.status == "SKIPPED" else "HANDLED")
                )
        if "UNKNOWN" in pending or "UNKNOWN" in closed:
            return "UNKNOWN"
        if pending:
            if "READY" in pending:
                return "COOLDOWN" if self.retry else "READY"
            return pending[0]
        if closed:
            return "SKIPPED" if "SKIPPED" in closed else closed[0]
        if row.reason == "GROUP_DRAFT_AVAILABLE":
            # A preview with no selected sender cannot cover a publication.
            return "BLOCKED"
        if row.reason != "ELIGIBLE":
            return "UNKNOWN"
        if self.scoped and not play:
            return "OLD_PLAN"
        if play:
            identity = self.store.get("distribution_identity", str(play.selected_identity_id)) or {}
            profile = identity.get("profile_config") or {}
            if (
                identity.get("status") != "ACTIVE"
                or identity.get("platform") != "TELEGRAM"
                or profile.get("customer_project_id") not in (None, str(self.project))
                or profile.get("telegram_user_id") not in (None, self.connection.get("telegram_user_id"))
            ):
                return "BLOCKED"
        if surface == "GROUP":
            status = self.history.candidate(
                "REPLY" if row.mode == "GROUP_REPLY" else "STANDALONE_POST",
                meta or {"action_target_url": f"https://t.me/{row.handle}"},
            )
            if status.blocked_reason == "GROUP_DELIVERY_UNKNOWN":
                return "UNKNOWN"
            if status.blocked_reason:
                return {"GROUP_INTERVAL": "COOLDOWN", "GROUP_CONTEXT_REQUIRED": "NO_CONTEXT"}.get(
                    status.blocked_reason,
                    "BLOCKED",
                )
        return "COOLDOWN" if self.retry else "AVAILABLE"


def publication_stock(store, product, project, run, selection, allowed, now):
    review = _Review(_StockReads(store), UUID(str(product)), UUID(str(project)), run, now)
    targets = {}
    partial = selection.partial
    for row in selection.targets:
        if not row.handle or row.mode == "UNKNOWN":
            partial |= row.reason in _CANDIDATES
            continue
        surface = "CHANNEL" if row.mode == "CHANNEL_COMMENT" else "GROUP"
        if surface not in allowed:
            continue
        reason = review.reason(row, surface)
        previous = targets.get(row.handle)
        if previous and reason != "UNKNOWN":
            if previous.reason in {"UNKNOWN", "READY"}:
                continue
            if previous.reason == "AVAILABLE" and reason != "READY":
                continue
        targets[row.handle] = Target(row.handle, surface, reason)
    return Stock(tuple(targets.values()), partial or any(t.reason == "UNKNOWN" for t in targets.values()))
