"""One scheduled, non-executable Telegram preview for the assigned pool author.

A normal eligible play supplies the preparation turn. Only the worker can use
it, after the existing mandate evaluation and inside the usual cost context.
A pool assignment cannot become a campaign slot or publication approval.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from app.action_drafting import ActionTargetSelector, DistributionActionComposer
from app.autonomy_schemas import GrowthMandateView
from app.distribution_play_schemas import DistributionPlayView
from app.distribution_policy import DISTRIBUTION_IDENTITY_REQUIRED
from app.distribution_schemas import DistributionOpportunityView
from app.llm import get_llm_provider
from app.product_revisions import assert_source_current, require_current_result
from app.project_marketing_memory import ProjectMarketingMemoryService
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_draft_capacity import TelegramDraftCapacityError, telegram_draft_capacity
from app.telegram_group_cadence import require_group_draft_cadence
from app.telegram_group_draft_scope import find_group_draft_scope
from app.telegram_group_format import latest_group_message
from app.telegram_processed_targets import (
    POOL_DRAFTS,
    processed_telegram_target_keys,
    telegram_target_keys,
    telegram_target_peer,
)
from app.telegram_public_post_links import canonical_public_post
from app.telegram_publication_language import TelegramTargetLanguageError
from app.telegram_writer_v18 import PROMPT_VERSION, telegram_v18_enabled
from app.voice_draft_cache import PreviouslyRejectedDraft, VoiceDraftCache
from app.voice_profiles import VoiceProfileService
from app.workspace_llm_attribution import is_scheduled_workspace_work

if TYPE_CHECKING:
    from app.workspace_pool_allocation import DraftAssignment
    from app.workspace_pool_targets import PoolTarget


class _AlreadyRequested(RuntimeError):
    """The incumbent already owns this request. No pool request was made."""


class _AuthorCache(VoiceDraftCache):
    """Even a shared project voice must not reuse a different author's draft."""

    def __init__(self, store, account_id, original_identity):
        super().__init__(store)
        self.account_id = account_id
        self.original_identity = str(original_identity)

    def reserve(self, *, request_context=None, **kwargs):
        # An earlier request might have been charged without producing an
        # Action. Check the ordinary worker's billing key without touching it.
        original = kwargs.copy()
        if request_context is not None and "identity" in request_context:
            original["request_context"] = {**request_context, "identity": self.original_identity}
            original["project_id"] = None  # Ordinary drafts without a persisted voice.
        if self.already_requested(**original):
            raise _AlreadyRequested
        return super().reserve(
            **kwargs, request_context={**(request_context or {}), "pool_author": self.account_id},
        )


def _selected(store, play, target):
    group = target.mode in {"GROUP_REPLY", "STANDALONE_POST"}
    tactic = {
        "CHANNEL_COMMENT": "telegram_channel_comment",
        "GROUP_REPLY": "telegram_group_reply",
        "STANDALONE_POST": "telegram_group_post",
    }
    private_group = (
        group and play.status == "BLOCKED" and play.selected_identity_id is None
        and play.blockers == [DISTRIBUTION_IDENTITY_REQUIRED]
    )
    if not (
        play.platform == "TELEGRAM" and play.action_type == target.action
        and play.tactic_id == tactic[target.mode]
        and (private_group or play.status == "READY" and not play.blockers)
        and play.opportunity_kind == ("GROUP" if group else "CHANNEL")
        and not play.community_policy_required
    ):
        raise ValueError("pool_play_ineligible")
    # Use the live product map. Archived opportunities can outlive the project
    # revision or still point at the previous post of the same channel.
    product_id = str(play.product_id)
    mapping = store.get("audience_distribution_map", product_id) or {}
    if mapping.get("product_id") != product_id:
        raise ValueError("pool_map_mismatch")
    require_current_result(store, play.product_id, mapping.get("product_revision_id"))
    matches = [x for x in mapping.get("opportunities", ()) if x.get("id") == str(play.opportunity_id)]
    if len(matches) != 1:
        raise ValueError("pool_opportunity_missing")
    opportunity = DistributionOpportunityView.model_validate(matches[0])
    metadata = opportunity.metadata
    if not (
        opportunity.icp_id == play.icp_id and opportunity.platform == "TELEGRAM"
        and opportunity.kind == play.opportunity_kind and metadata.get("action_target_mode") == target.mode
        and telegram_target_peer(metadata) == target.peer_id
        and (group or metadata.get("linked_discussion_id") == target.linked_discussion_id)
        and metadata.get("community_fit_pass") is True
    ):
        raise ValueError("pool_opportunity_changed")
    selected = ActionTargetSelector().select(play, opportunity)
    if group:
        group_url = f"https://t.me/{target.handle}"
        message = latest_group_message(metadata, group_url)
        preflight = metadata.get("publisher_participation_preflight") or {}
        if (str(opportunity.url) != group_url or not message or message.get("text") != target.excerpt
                or message["message_id"] != target.message_id or selected.url != target.url
                or preflight.get("status") != "READY" or preflight.get("action_target_mode") != target.mode
                or preflight.get("handle") != target.handle
                or preflight.get("post_id") != (target.message_id if target.mode == "GROUP_REPLY" else None)
                or metadata.get("publisher_target_eligible") is False):
            raise ValueError("pool_group_changed")
        return mapping, opportunity, selected
    ids = [item.get("message_id") for item in metadata["recent_context"]]
    if (
        any(type(post_id) is not int or post_id <= 0 for post_id in ids)
        or len(set(ids)) != len(ids) or max(ids) != target.message_id
        or canonical_public_post(selected.url) != target.url
        or selected.context_text != target.excerpt.strip()
    ):
        raise ValueError("pool_post_changed")
    return mapping, opportunity, replace(selected, url=target.url)


def matches_play(play: DistributionPlayView, target: PoolTarget, *, store=None) -> bool:
    try:
        _selected(store or get_runtime_store(), play, target)
    except (KeyError, AttributeError, ValueError, TypeError):
        return False
    return True


def _post_id(product_id, target):
    return f"{product_id}:{target.peer_id}:{target.message_id}"


def _public(row):
    # No opportunity URL, profile ID, private prompt or provider response.
    return {key: row[key] for key in ("community", "author", "text", "created_at")}


def read_pool_history(
    store: RuntimeStateStore, *, owner_id: UUID, project_id: UUID, product_id: UUID, limit: int = 5,
) -> list[dict]:
    """Owner-scoped display only. The caller verifies the current owner grant."""
    project = store.get("customer_acquisition_projects", str(project_id)) or {}
    if (
        project.get("deleted_at") or project.get("customer_account_id") != str(owner_id)
        or project.get("product_id") != str(product_id)
    ):
        return []
    rows = store.list_namespace(POOL_DRAFTS, match={
        "owner_id": str(owner_id), "project_id": str(project_id), "product_id": str(product_id),
        "status": "READY",
    })
    rows.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
    return [_public(row) for row in rows[:max(0, min(limit, 20))]]


def read_pool_drafts(store: RuntimeStateStore, assignment: DraftAssignment) -> list[dict]:
    project = store.get("customer_acquisition_projects", str(assignment.project_id)) or {}
    if project.get("deleted_at") or project.get("customer_account_id") != str(assignment.owner_id):
        return []
    key = _post_id(project.get("product_id"), assignment.target)
    row = store.get(POOL_DRAFTS, key)
    if not (
        row and row.get("status") == "READY"
        and row["owner_id"] == str(assignment.owner_id) and row["project_id"] == str(assignment.project_id)
        and row["assignment_id"] == str(assignment.id)
        and row["account_id"] == str(assignment.candidate.account_id)
    ):
        return []
    return [_public(row)]


async def _prepare(store, product, play, mandate, assignment):
    candidate = assignment.candidate
    target = assignment.target
    now = datetime.now(UTC)
    if (
        not telegram_v18_enabled() or not assignment.guards
        or now >= min(assignment.valid_until, target.valid_until)
        or candidate.valid_until is None or now >= candidate.valid_until
        or candidate.identity.native_account_id not in target.eligible_ids
        or not candidate.username or str(play.selected_identity_id) == str(candidate.account_id)
        or play.product_id != product.id or product.status != "CONFIRMED"
    ):
        return "BLOCKED"
    assert_source_current(store, product)
    require_current_result(store, product.id, play.product_revision_id)
    mapping, opportunity, selected = _selected(store, play, target)
    if telegram_target_keys(target.mode, target.url, target.peer_id) & processed_telegram_target_keys(
        store, product.id,
    ):
        return "BLOCKED"
    review_scope = None
    if target.mode != "CHANNEL_COMMENT":
        from app.workspace_pool_allocation import verify_group_assignment

        require_group_draft_cadence(
            store, assignment.project_id, product.id, play.action_type, opportunity.metadata,
            account_id=candidate.identity.native_account_id,
        )

        if not await verify_group_assignment(store, product.id, play, assignment):
            return "BLOCKED"
        if play.status == "BLOCKED":
            review_scope = find_group_draft_scope(store, product.id, play)
            if not review_scope or review_scope.target_url != target.url:
                return "BLOCKED"
        now = datetime.now(UTC)
        if now >= min(assignment.valid_until, target.valid_until, candidate.valid_until):
            return "BLOCKED"
    provider = get_llm_provider(max_retries=0)
    if provider is None:
        return "BLOCKED"
    composer = DistributionActionComposer(
        provider=provider, memory_service=ProjectMarketingMemoryService(store),
        voice_profiles=VoiceProfileService(store),
        voice_cache=_AuthorCache(store, candidate.account_id, play.selected_identity_id),
    )
    # Discard the legacy author's ID for composition only. Never persist the
    # changed play in the distribution control plane.
    author_play = play.model_copy(update={"selected_identity_id": UUID(candidate.account_id)})
    key = _post_id(product.id, target)
    reserved = {
        "id": key, "assignment_id": str(assignment.id), "account_id": str(candidate.account_id),
        "owner_id": str(assignment.owner_id), "project_id": str(assignment.project_id),
        "product_id": str(product.id), "play_id": str(play.id), "peer_id": target.peer_id,
        "target_url": target.url, "snapshot_id": target.snapshot_id,
        "author": candidate.username, "community": target.handle, "action_type": target.action,
        "context_url": f"https://t.me/{target.handle}/{target.message_id}",
        "status": "RESERVED", "created_at": now.isoformat(), "writer": PROMPT_VERSION,
    }
    guards = {(ns, k): (old, new) for ns, k, old, new in assignment.guards}
    # Re-check the mandate that allowed this exact scheduled generation and the
    # current opportunity. Never record the underlying guard rows in a draft.
    current = store.get("growth_mandate", str(product.id))
    if not current or GrowthMandateView.model_validate(current) != mandate or not mandate.autonomous_prepare:
        return "BLOCKED"
    for ns, expected in (("growth_mandate", current), ("audience_distribution_map", mapping)):
        scope = (ns, str(product.id))
        if scope in guards and guards[scope][0] != expected:
            return "BLOCKED"
        guards[scope] = (expected, expected)
    changes = [(ns, k, old, new) for (ns, k), (old, new) in guards.items()]
    if not store.replace_snapshots([*changes, (POOL_DRAFTS, key, None, reserved)]):
        return "BLOCKED"
    try:
        draft = await composer.compose(
            product=product, play=author_play, opportunity=opportunity, target=selected,
            policy=None, project_id=assignment.project_id, review_scope=review_scope,
        )
        complete = {**reserved, "status": "READY", "text": draft.content_text}
        checks = [(ns, k, new, new) for ns, k, _, new in changes]
        if datetime.now(UTC) < min(assignment.valid_until, target.valid_until, candidate.valid_until):
            if store.replace_snapshots([*checks, (POOL_DRAFTS, key, reserved, complete)]):
                return "READY"
    except (_AlreadyRequested, TelegramTargetLanguageError, PreviouslyRejectedDraft) as exc:
        # No generation started. Release only our own unchanged reservation.
        if store.replace_snapshots([(POOL_DRAFTS, key, reserved, None)]):
            if not isinstance(exc, _AlreadyRequested):
                raise
            return "BLOCKED"
    except Exception:
        # The provider may already have billed. Do not forward errors or
        # generate another comment after failure, restart or account change.
        pass
    # If the store is unavailable the reservation itself remains a durable
    # exclusion. In either case stop this turn after a possible provider call.
    with suppress(Exception):
        store.compare_and_swap(POOL_DRAFTS, key, reserved, {**reserved, "status": "UNKNOWN"})
    return "UNKNOWN"


def prioritize_pool_comments(store: RuntimeStateStore, product_id: UUID, items: list) -> list:
    """Move assigned Telegram work into existing comment or assigned group slots."""
    if not is_scheduled_workspace_work() or len(items) < 2:
        return items
    from app.workspace_pool_allocation import priority_ids

    try:
        ids = priority_ids(store, product_id)
    except Exception:
        # Ordering is optional. The actual route checks the assignment again.
        return items
    if not ids:
        return items
    slots = [i for i, item in enumerate(items) if item.play.platform == "TELEGRAM" and (
        item.play.action_type == "COMMENT" or str(item.play.id) in ids
    )]
    ordered = items.copy()
    for i, source in zip(slots, sorted(slots, key=lambda j: str(items[j].play.id) not in ids), strict=True):
        ordered[i] = items[source]
    return ordered


async def route_pool_draft(store: RuntimeStateStore, *, product, play, mandate) -> str | None:
    """None means keep the normal sender. Never fall back after pool generation."""
    if (not is_scheduled_workspace_work() or play.platform != "TELEGRAM"
            or play.action_type not in {"COMMENT", "STANDALONE_POST", "REPLY"}):
        return None
    from app.workspace_llm_cost_pilot import _PRODUCT_ID

    if str(product.id) != _PRODUCT_ID:
        return None
    from app.workspace_pool_allocation import draft_assignment

    try:
        assignment = draft_assignment(store, product_id=product.id, play=play, now=datetime.now(UTC))
        if assignment is None:
            return None
        # The normal writer and the pool author consume the same project slots.
        # Hold across the reservation, generation, and persisted preview.
        with telegram_draft_capacity(store, product.id, assignment.project_id):
            # Another writer may have occupied a slot after the first forecast.
            # A free slot alone no longer proves incremental coverage. Re-read
            # the exact assignment under the shared writer lock before any LLM
            # request; a lost binding cannot fall through to the main sender.
            refreshed = draft_assignment(store, product_id=product.id, play=play, now=datetime.now(UTC))
            if (
                refreshed is None or refreshed.id != assignment.id
                or refreshed.owner_id != assignment.owner_id or refreshed.project_id != assignment.project_id
                or refreshed.candidate != assignment.candidate or refreshed.target != assignment.target
                or refreshed.valid_until != assignment.valid_until
            ):
                return "BLOCKED"
            return await _prepare(store, product, play, mandate, refreshed)
    except (TelegramDraftCapacityError, TelegramTargetLanguageError, PreviouslyRejectedDraft):
        raise
    except Exception:
        # An inconsistent snapshot must not switch authors on a claimed post.
        return "BLOCKED"
