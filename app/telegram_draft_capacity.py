"""The project-wide Telegram preparation ceiling, not a publication grant.

Only read persisted project evidence. Hold the existing project advisory lock
from the final count until the prepared text is persisted (including pool work).
A confirmed delivery replaces its draft reservation, not an extra slot.
"""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID

from app.customer_telegram_communities import telegram_handle, timestamp
from app.database_advisory_lock import runtime_advisory_lock
from app.project_profile_assignments import CLAIMS
from app.runtime_store import SnapshotChange
from app.telegram_channel_review import restored_comment_current
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_cadence import CLOSABLE_GROUP_FAILURES
from app.telegram_message_cadence import (
    AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS,
    CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
)
from app.telegram_participation_target import outdated_channel_post
from app.telegram_processed_targets import POOL_DRAFTS
from app.telegram_public_post_links import canonical_public_post
from app.telegram_publication_language import action_language_blocker

_LOCK = "telegram_draft_capacity"
_DAY = timedelta(days=1)
_FORMATS = {"COMMENT", "REPLY", "STANDALONE_POST"}
_OPEN = {"PREPARED", "APPROVED"}


class TelegramDraftCapacityError(ValueError):
    """A known preparation ceiling or incomplete/concurrent evidence."""

    def __init__(self, reason):
        self.reason = reason
        message = {
            "FULL": "Telegram draft capacity exhausted; no new draft was requested",
            "BUSY": "Telegram draft capacity is busy; no new draft was requested",
            "UNKNOWN": "Telegram draft capacity is unknown; no new draft was requested",
        }[reason]
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class TelegramDraftCapacitySnapshot:
    """One project-wide count; no reservation, lock or grant to execute work."""

    limit: int
    confirmed_24h: int
    reserved_24h: int
    unresolved: int
    # Existing ordinary draft rows, for the pool's optimistic assignment CAS.
    # The writer still counts all current evidence under its advisory lock.
    guards: tuple[SnapshotChange, ...] = field(default=(), repr=False, compare=False)

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.confirmed_24h - self.reserved_24h)

    @property
    def drafts_24h(self) -> int:
        return self.reserved_24h - self.unresolved


def _unknown():
    return TelegramDraftCapacityError("UNKNOWN")


def _time(value, now):
    at = timestamp(value)
    if at is None or at > now:
        raise _unknown()
    return at


def _bulk(store, namespace, keys):
    keys = list(dict.fromkeys(keys))
    if hasattr(store, "get_many"):
        return store.get_many(namespace, keys)
    return {key: row for key in keys if (row := store.get(namespace, key)) is not None}


def _rows(store, product, project):
    """Keep legacy action ownership product-scoped, honoring explicit project bindings."""
    identities = {}
    projects = store.list_namespace("customer_acquisition_projects", match={"product_id": product})
    owners = [row["id"] for row in projects if not row.get("deleted_at") and row.get("id")]
    experiments = store.list_namespace("distribution_experiment", match={"product_id": product})
    keys = [str(exp.get("action_id")) for exp in experiments]
    actions = _bulk(store, "distribution_action", keys)
    receipts = _bulk(store, CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, keys)
    for exp in experiments:
        action_id = exp.get("action_id")
        action = actions.get(str(action_id)) or {}
        receipt = receipts.get(str(action_id))
        if not action:
            if (exp.get("status") in {"DRAFT", "APPROVED", "RUNNING"}
                    or receipt is not None):
                raise _unknown()
            continue
        if action.get("platform") != "TELEGRAM" or action.get("action_type") not in _FORMATS:
            continue
        meta = action.get("operational_metadata") or {}
        if not isinstance(meta, dict):
            raise _unknown()
        if any(meta.get(key) and str(meta[key]) != project for key in ("customer_project_id", "project_id")):
            continue
        if meta.get("telegram_group_review_only") or meta.get("telegram_group_review_previous_play"):
            if not meta.get("customer_project_id"):
                raise _unknown()
        identity_id = action.get("distribution_identity_id")
        if identity_id and not meta.get("customer_project_id"):
            if identity_id not in identities:
                identity = store.get("distribution_identity", str(identity_id)) or {}
                identities[identity_id] = (identity.get("profile_config") or {}).get("customer_project_id")
            if identities[identity_id] not in (None, project):
                continue
        if len(owners) > 1 and not (meta.get("customer_project_id") or meta.get("project_id")
                                    or identities.get(identity_id)):
            raise _unknown()
        if (
            not action_id or action.get("id") != action_id or not exp.get("id")
            or action.get("experiment_id") != exp["id"]
            or action.get("opportunity_id") != exp.get("opportunity_id")
        ):
            raise _unknown()
        yield action, exp, receipt


def _fingerprint(action, detail):
    """Mirror the client publish guard without modifying its history."""
    handle = detail.get("target_username") or telegram_handle(action.get("target_url"))
    text = action.get("content_text")
    reply = detail.get("reply_to_message_id")
    if action.get("action_type") != "STANDALONE_POST" and reply is None:
        target = canonical_public_post(action.get("target_url"))
        if target:
            reply = int(target.rsplit("/", 1)[-1])
    if not handle or not isinstance(text, str) or not text.strip():
        return None
    normalized = " ".join(text.casefold().split())
    return sha256(f"{str(handle).casefold()}:{reply}:{normalized}".encode()).hexdigest()


def _confirmed_count(guard, actual):
    # New guards have fingerprints, and confirmed native receipts own distinct
    # actions. Count proven overlap once, including the receipt-before-guard
    # crash window. Unknown legacy fingerprints cannot establish overlap;
    # conservatively reserve each unmatched successful observation.
    unmatched = list(guard)
    for fingerprint in actual:
        if fingerprint and fingerprint in unmatched:
            unmatched.remove(fingerprint)
    return len(actual) + len(unmatched)


def _receipt(raw, action, now):
    if raw is None:
        if action.get("status") == "EXECUTED":
            if not action.get("executed_at"):
                raise _unknown()
            return "SENT", _time(action["executed_at"], now)
        return "NONE", None
    if raw.get("action_id") != action["id"]:
        raise _unknown()
    detail = raw.get("metadata") or {}
    if raw.get("outcome") == "EXECUTED":
        return "SENT", _time(raw.get("published_at"), now)
    if raw.get("outcome") == "UNAVAILABLE":
        return "CLOSED", None
    if raw.get("outcome") == "FAILED":
        code = detail.get("error_code")
        if (
            not detail.get("provider_error_type") and isinstance(code, str) and code
            and code not in AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS
            and (action.get("action_type") == "COMMENT" or code in CLOSABLE_GROUP_FAILURES)
        ):
            # The native publish transport returned a definite error code;
            # preserve the existing target-level retry restrictions separately.
            return "CLOSED", None
        at = _time(raw.get("created_at"), now)
        # An older attempted send cannot consume today's rolling quota. The
        # target-specific unknown outcome is still protected by existing guards.
        return ("UNKNOWN" if at >= now - _DAY else "CLOSED"), at
    if raw.get("outcome") == "IN_PROGRESS":
        return "UNKNOWN", _time(raw.get("created_at"), now)
    raise _unknown()


def _old_plan(action, exp, generation, plays, *, now):
    meta = action.get("operational_metadata") or {}
    prepared = _time(action.get("prepared_at"), now)
    preview = meta.get("telegram_group_review_only")
    if preview:
        # Review-only drafts deliberately precede executable plans. A new live
        # review reserves a slot, but an orphaned older preview alone does not.
        edited = meta.get("telegram_group_edited_at")
        touched = max(prepared, _time(edited, now)) if edited else prepared
        if now - touched >= _DAY and exp.get("distribution_play_id") not in plays:
            return True
        return False
    if not generation:
        # A missing snapshot isn't proof of a stale action. Count a recent
        # unknown; do not carry an unverified orphan indefinitely.
        return now - prepared >= _DAY
    play = plays.get(exp.get("distribution_play_id"))
    if not play:
        # The execution path cannot publish an ordinary draft absent from the
        # persisted current plan. Existing explicit review rebinding may restore
        # it later; it will then count as a live action again.
        return not meta.get("telegram_group_review_previous_play")
    if (
        play.get("platform") != "TELEGRAM"
        or play.get("action_type") != action.get("action_type")
        or play.get("opportunity_id") != action.get("opportunity_id")
        or play.get("selected_identity_id") != action.get("distribution_identity_id")
    ):
        return True
    return play.get("status") not in (None, "READY")


def _live_draft(store, action, exp, generation, plays, now, project):
    if action.get("status") not in _OPEN:
        return False
    if exp.get("status") not in {"DRAFT", "APPROVED"}:
        if exp.get("status") == "RUNNING":
            raise _unknown()
        return False
    meta = action.get("operational_metadata") or {}
    if meta.get("customer_skipped_target") or meta.get("telegram_group_review_archived"):
        return False
    if not (action.get("content_text") or "").strip():
        return False
    if _old_plan(action, exp, generation, plays, now=now):
        return False

    opportunity = store.get("audience_distribution_opportunity", str(action.get("opportunity_id"))) or {}
    native = opportunity.get("metadata") or {}
    peer = meta.get("telegram_target_entity_id") or meta.get("telegram_draft_entity_id")
    current_peer = native.get("telegram_entity_id")
    if (native.get("native_research_status") == "VERIFIED" and peer is not None
            and current_peer is not None and str(peer) != str(current_peer)):
        return False
    target = canonical_public_post(action.get("target_url"))
    if action.get("action_type") == "COMMENT" and target and outdated_channel_post(native, target, now):
        return False
    if action.get("action_type") == "REPLY":
        # A saved reply expires on the source message's own timestamp; a
        # refreshed discovery observation cannot extend that window.
        published = timestamp(native.get("target_published_at"))
        if now - _time(action.get("prepared_at"), now) >= _DAY or (
            canonical_public_post(native.get("action_target_url")) == target
            and published and now - published >= _DAY
        ):
            return False
    handle = telegram_handle(action.get("target_url"))
    connection = store.get("customer_telegram_connection", project) or {}
    account = meta.get("telegram_draft_account_id")
    identity = store.get("distribution_identity", str(action.get("distribution_identity_id"))) or {}
    account = account or (identity.get("profile_config") or {}).get("telegram_user_id")
    current_account = connection.get("telegram_user_id") if connection.get("status") == "ACTIVE" else None
    if account is not None and current_account is not None:
        if str(account) != str(current_account):
            # Exact sender pin changed; this customer action cannot publish.
            return False
        if handle:
            memory = TelegramCommunityRestrictionMemory(store)
            restriction = memory.get(project, handle)
            if restriction and not restriction.get("account_scope_unverified"):
                return False
            access = memory.latest_access(project, handle) or {}
            checked = timestamp(access.get("checked_at"))
            prepared = timestamp(action.get("prepared_at"))
            hard_denial = access.get("reason") in {
                "PAID_MESSAGE_REQUIRED", "WRITE_FORBIDDEN", "ACCOUNT_BANNED_IN_COMMUNITY",
                "UserBannedInChannelError", "ChatWriteForbiddenError",
                "PARTICIPANT_SEND_MESSAGES_BLOCKED", "DEFAULT_SEND_MESSAGES_BLOCKED",
                "WRITE_ACCESS_RIGHTS_BLOCKED",
            } or access.get("status") == "NO_WRITE_ACCESS"
            if checked and prepared and prepared <= checked <= now and hard_denial:
                return False
    # Reuse the current review and language evidence; an unverified language
    # is not proof that an existing paid-for text lost its slot.
    view = SimpleNamespace(
        **{**action, "id": UUID(action["id"]), "opportunity_id": UUID(action["opportunity_id"]),
           "distribution_identity_id": UUID(action["distribution_identity_id"])
           if action.get("distribution_identity_id") else None,
           "campaign_slot_id": UUID(action["campaign_slot_id"]) if action.get("campaign_slot_id") else None,
           "content_payload": action.get("content_payload") or {}, "operational_metadata": meta}
    )
    if meta.get("telegram_comment_previous_play") and not restored_comment_current(
        store, UUID(project), UUID(exp["product_id"]), view,
    ):
        return False
    if action_language_blocker(store, exp["product_id"], view) == "TELEGRAM_LANGUAGE_MISMATCH":
        return False

    return True


def _capacity_snapshot(store, product, project, now, replace_action_id):
    owner = store.get("customer_acquisition_projects", project) or {}
    if str(owner.get("product_id")) != product or owner.get("deleted_at"):
        raise _unknown()
    grant = store.get("customer_telegram_automation_authorization", project) or {}
    limit = grant.get("max_publishes_per_day", 1)
    if (grant.get("project_id", project) != project or type(limit) is not int or not 1 <= limit <= 10):
        raise _unknown()
    cutoff = now - _DAY
    guard = store.get("customer_telegram_publish_guard", project) or {}
    history = guard.get("history", [])
    if guard.get("project_id", project) != project or not isinstance(history, list):
        raise _unknown()
    guarded = []
    for row in history:
        if not isinstance(row, dict):
            raise _unknown()
        if _time(row.get("published_at"), now) >= cutoff:
            guarded.append(row.get("fingerprint"))

    generation = store.get("distribution_play_generation", product) or {}
    if generation and generation.get("product_id", product) != product:
        raise _unknown()
    plays = {p["id"]: p for p in generation.get("plays", []) if p.get("id")}
    sent = {}
    reserved, unresolved = set(), set()
    action_guards = []
    for action, exp, receipt in _rows(store, product, project):
        ident = action["id"]
        state, at = _receipt(receipt, action, now)
        if state == "UNKNOWN":
            reserved.add(ident)
            unresolved.add(ident)
        elif state == "SENT":
            if at >= cutoff:
                sent[ident] = _fingerprint(action, (receipt or {}).get("metadata") or {})
        elif state == "NONE" and _live_draft(store, action, exp, generation, plays, now, project):
            if (str(ident) != str(replace_action_id)
                    or action.get("action_type") not in {"REPLY", "STANDALONE_POST"}):
                reserved.add(ident)
                action_guards.append(("distribution_action", ident, action, action))

    # Pool previews and ordinary actions share the same preparation ceiling.
    # A possible writer request stays reserved within the planning window; its
    # target-level exclusion remains independently protected by the pool.
    for row in store.list_namespace(POOL_DRAFTS, match={"project_id": project}):
        if row.get("product_id") != product:
            continue
        at = _time(row.get("created_at"), now)
        if row.get("status") in {"READY", "RESERVED", "UNKNOWN"} and at >= cutoff:
            if not row.get("id"):
                raise _unknown()
            reserved.add(row["id"])

    for claim in store.list_namespace(CLAIMS, match={"project_id": project}):
        if claim.get("status") in {"UNKNOWN", "RESERVED"}:
            if not claim.get("action_id"):
                raise _unknown()
            reserved.add(claim["action_id"])
            unresolved.add(claim["action_id"])
        elif claim.get("status") == "SIMULATED_CONFIRMED":
            at = _time(claim.get("closed_at") or claim.get("slot_at"), now)
            ident = claim.get("action_id")
            if not ident:
                raise _unknown()
            if at >= cutoff and ident not in sent:
                reserved.add(ident)
        elif claim.get("status") != "PROVEN_NO_EFFECT":
            raise _unknown()

    return TelegramDraftCapacitySnapshot(
        limit=limit,
        confirmed_24h=_confirmed_count(guarded, list(sent.values())),
        reserved_24h=len(reserved - sent.keys()),
        unresolved=len(unresolved - sent.keys()),
        guards=tuple(action_guards),
    )


def telegram_draft_capacity_snapshot(store, product_id, project_id, *, now=None, replace_action_id=None):
    """Read the same persisted quota evidence as the final writer.

    This is a planning observation only. It neither acquires the project lock
    nor permits generation. The writer must repeat it under its existing lock.
    """
    try:
        return _capacity_snapshot(
            store, str(product_id), str(project_id), now or datetime.now(UTC), replace_action_id,
        )
    except TelegramDraftCapacityError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError) as exc:
        raise _unknown() from exc


@contextmanager
def telegram_draft_capacity(store, product_id, project_id, *, replace_action_id=None, now=None):
    """Reserve a project preparation turn without changing publication permission.

    replace_action_id is only for an already proved same-group replacement that
    will be archived atomically by the existing review persistence. A receipt
    with unknown outcome never becomes replaceable by this option.
    """
    if project_id is None:
        yield
        return
    product, project = str(product_id), str(project_id)
    with runtime_advisory_lock(store, _LOCK, project) as acquired:
        if not acquired:
            raise TelegramDraftCapacityError("BUSY")
        snapshot = telegram_draft_capacity_snapshot(
            store, product, project, now=now, replace_action_id=replace_action_id,
        )
        if not snapshot.remaining:
            raise TelegramDraftCapacityError("FULL")
        yield
