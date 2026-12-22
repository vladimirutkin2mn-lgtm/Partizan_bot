"""Return a checked, unsent channel comment to manual review after a plan rebuild."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

from app.action_preparation_basis import ACTION_BASIS_NAMESPACE, content_fingerprint
from app.customer_telegram_communities import CustomerTelegramCommunityService, telegram_handle, timestamp
from app.distribution_play_schemas import DistributionPlayGenerationResponse
from app.distribution_schemas import CampaignSlotView
from app.product_revisions import product_revision, require_current_result
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, TelegramCommunityRegistry
from app.telegram_community_restrictions import TELEGRAM_PUBLISHER_ACCESS_NAMESPACE
from app.telegram_group_draft_scope import _checked_for_connection, group_sender_binding
from app.telegram_message_cadence import CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE
from app.telegram_participation_target import outdated_channel_post, saved_channel_post_fingerprint
from app.telegram_public_post_links import canonical_public_post
from app.telegram_publication_language import action_language_allowed
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_sender_formats import IDENTITY, SLOT, _review_context
from app.telegram_target_selection import CommentReview

RECHECK_NOTICE = "The channel post and this sender's access need a fresh check."
_RESTORED = "telegram_comment_previous_play"


def _verified_plan(store, project_id, product_id, action, *, restoring=False):
    """Resolve one current play and retain its inputs for an atomic compare-and-swap."""
    now = datetime.now(UTC)
    context = _review_context(store, project_id, product_id, now)
    if not context or "COMMENT" not in context[0].allowed_actions:
        return None
    _, connection, guards = context
    account = connection["telegram_user_id"]
    meta = action.operational_metadata
    target = canonical_public_post(action.target_url)
    handle = telegram_handle(target)
    peer = meta.get("telegram_target_entity_id")
    prepared = timestamp(action.prepared_at)
    since = timestamp(connection.get("connected_at"))
    pinned = meta.get("telegram_draft_account_id")
    if (
        action.platform != "TELEGRAM" or action.action_type != "COMMENT"
        or not target or not handle or type(peer) is not int or peer <= 0
        or not prepared or not since or prepared > now
        or meta.get("customer_project_id") not in (None, str(project_id))
        or (str(pinned) != str(account) if pinned is not None else since > prepared)
    ):
        return None
    key = str(product_id)

    def read(namespace, row_id):
        row = store.get(namespace, str(row_id))
        if row is None:
            raise KeyError(namespace)
        guards.append((namespace, str(row_id), row, row))
        return row

    identity = read(IDENTITY, action.distribution_identity_id)
    slot = CampaignSlotView.model_validate(read(SLOT, action.campaign_slot_id))
    binding = group_sender_binding(store, product_id, project_id, account, now, action_type="COMMENT")
    if (isinstance(binding, str) or binding.format_blocker or binding.slot_id != slot.id
            or binding.identity_id != action.distribution_identity_id or identity["status"] != "ACTIVE"):
        return None
    basis = read(ACTION_BASIS_NAMESPACE, action.id)
    product = read("product_intake", key)["product"]
    plan = DistributionPlayGenerationResponse.model_validate(read("distribution_play_generation", key))
    mapping = read("audience_distribution_map", key)
    refresh = read(REFRESH_NAMESPACE, key)
    require_current_result(store, product_id, plan.product_revision_id)
    require_current_result(store, product_id, mapping.get("product_revision_id"))
    if (
        plan.product_id != product_id or mapping["product_id"] != key
        or basis.get("product_id") != key or basis.get("action_id") != str(action.id)
        or basis.get("target_fingerprint") != content_fingerprint(action.target_url)
        or basis.get("product_revision_id") != product_revision(product)
        or timestamp(basis.get("prepared_at")) != prepared
    ):
        return None

    opportunities = {
        row["id"]: row for row in mapping["opportunities"]
        if row.get("platform") == "TELEGRAM" and row.get("kind") == "CHANNEL"
        and canonical_public_post(row["metadata"].get("action_target_url")) == target
    }
    matches = [
        p for p in plan.plays if p.product_id == product_id and p.status == "READY"
        and p.platform == "TELEGRAM" and p.action_type == "COMMENT" and p.opportunity_kind == "CHANNEL"
        and p.selected_identity_id == binding.identity_id and str(p.opportunity_id) in opportunities
        and p.tactic_id == meta.get("tactic_id") and str(p.id) in refresh.get("telegram_play_ids", [])
    ]
    if len(matches) != 1:
        return None
    play = matches[0]
    if restoring:
        if any(str(p.id) == meta.get("distribution_play_id") for p in plan.plays):
            return None
    elif str(play.id) != meta.get("distribution_play_id") or action.opportunity_id != play.opportunity_id:
        return None
    row = read("audience_distribution_opportunity", play.opportunity_id)
    if row != opportunities[str(play.opportunity_id)] or row["icp_id"] != str(play.icp_id):
        return None
    native = row["metadata"]
    proof = saved_channel_post_fingerprint(native, target)
    if (
        not proof or native.get("telegram_entity_id") != peer
        or str(native.get("handle") or "").casefold() != handle
        or native.get("action_target_mode") != "CHANNEL_COMMENT"
        or native.get("action_target_specific") is not True
        or (native.get("surface_capabilities") or {}).get("comment") != "AVAILABLE"
        or outdated_channel_post(native, target, now)
        or telegram_handle(row.get("url")) != handle
    ):
        return None
    # Older actions have a bound peer and an archived native opportunity, but
    # no post digest. Never accept an editable draft summary as source evidence.
    original = meta.get("telegram_comment_post_sha256")
    if not original and restoring:
        if play.opportunity_id == action.opportunity_id:
            return "ARCHIVED_POST_UNVERIFIED"  # The refreshed row cannot attest to its previous contents.
        try:
            old = read("audience_distribution_opportunity", action.opportunity_id)
        except KeyError:
            return "ARCHIVED_POST_UNVERIFIED"
        original = saved_channel_post_fingerprint(old["metadata"], target)
        if not original:
            return "ARCHIVED_POST_UNVERIFIED"
    if proof != original:
        return "ARCHIVED_POST_CHANGED" if restoring else None

    registry = TelegramCommunityRegistry(store)
    channels = [
        channel for channel in registry.list_for_product(product_id)
        if telegram_handle(channel.get("url")) == handle and channel["kind"] == "CHANNEL"
    ]
    if len(channels) != 1:
        return None
    saved = registry.hydrate_metadata(read(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, channels[0]["id"]))
    if (
        saved.get("telegram_entity_id") != peer
        or CustomerTelegramCommunityService(store)._channel_post(project_id, handle, saved, now) != target
    ):
        return None
    read(TELEGRAM_PUBLISHER_ACCESS_NAMESPACE, f"{project_id}:{handle}")
    if not _checked_for_connection(
        store, project_id, product_id, connection, target, native.get("publisher_comment_preflight") or {},
        now, refresh=refresh, channel=True,
    ):
        return None
    return play, slot, account, proof, guards


def restored_comment_current(store, project_id, product_id, action) -> bool:
    """Recheck a restored action on each read and before sending. Never repair a plan on GET."""
    if not action.operational_metadata.get(_RESTORED):
        return True
    try:
        return isinstance(_verified_plan(store, project_id, product_id, action), tuple)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def restore_channel_comments(store, project_id, product_id, preflight, record):
    """Run only after a successful refresh. No provider, Telegram or approval operations."""
    from app.distribution_execution_service import InMemoryDistributionExecutionService

    verified = {}
    for check, result in preflight.current.items():
        mode, _, url = check.partition("|")
        if (
            mode == "CHANNEL_COMMENT" and result.status == "READY"
            and getattr(result, "latest_comment_post", None)
            and preflight.channel_posts.get(telegram_handle(url)) == url
        ):
            verified[url] = result.latest_comment_post
    if not verified or not preflight.publisher or not record.get("telegram_play_ids"):
        return
    outcomes: dict[str, CommentReview] = {}
    execution = InMemoryDistributionExecutionService(store)
    entries = store.list_namespace("distribution_experiment", match={"product_id": str(product_id)})
    candidates = {}
    for row in entries:
        raw = store.get("distribution_action", str(row.get("action_id"))) or {}
        target = canonical_public_post(raw.get("target_url"))
        if raw.get("action_type") == "COMMENT" and target in verified:
            candidates.setdefault((target, raw.get("distribution_identity_id")), []).append(row)
    for (target, _), rows in candidates.items():
        if len(rows) != 1 or rows[0].get("status") != "DRAFT":
            continue
        try:
            experiment = execution.get_experiment(UUID(rows[0]["id"]))
            action = execution.get_action(experiment.action_id)
            meta = action.operational_metadata
            if (
                action.status != "PREPARED" or action.scheduled_at or action.executed_at
                or meta.get("distribution_play_id") in record["telegram_play_ids"]
                or meta.get("customer_project_id") not in (None, str(project_id))
                or not (action.content_text or "").strip() or experiment.product_id != product_id
                or experiment.opportunity_id != action.opportunity_id
                or str(experiment.distribution_play_id) != meta.get("distribution_play_id")
                or any(meta.get(k) for k in (
                    "customer_execution_request_id", "customer_exact_content_locked",
                    "customer_publish_confirmation_required", "customer_skipped_target",
                ))
                or store.get(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, str(action.id)) is not None
            ):
                continue
            handle = telegram_handle(target)
            outcomes.setdefault(handle, "ARCHIVED_RECHECK")
            match = _verified_plan(store, project_id, product_id, action, restoring=True)
            if not match:
                continue
            if isinstance(match, str):
                outcomes[handle] = match
                continue
            play, slot, account, proof, guards = match
            if (
                preflight.publisher[:2] != (project_id, str(account))
                or str(play.id) not in record["telegram_play_ids"]
            ):
                continue
            if verified[target] != proof:
                outcomes[handle] = "ARCHIVED_POST_CHANGED"
                continue
            if not action_language_allowed(
                store, product_id, action.model_copy(update={"opportunity_id": play.opportunity_id}),
            ):
                outcomes[handle] = "ARCHIVED_LANGUAGE"
                continue
            updated = {
                **meta, _RESTORED: str(experiment.distribution_play_id),
                "distribution_play_id": str(play.id), "customer_project_id": str(project_id),
                "telegram_draft_account_id": str(account), "telegram_comment_post_sha256": proof,
            }
            execution.rebind_telegram_review(action, experiment, play, slot, updated, guards=guards)
            outcomes[handle] = "RESTORED"
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            # A lost race or incomplete legacy action must never fail an otherwise valid search.
            logging.getLogger(__name__).info("Skipped channel draft recovery (%s)", type(exc).__name__)
    if outcomes:
        _record_review_outcomes(store, product_id, record, outcomes)


def _record_review_outcomes(store, product_id, record, outcomes):
    """Describe this search only. A restored draft is still occupied, never a new free target."""
    selection = record.get("telegram_target_selection") or {}
    rows = selection.get("targets") or []
    targets = [
        {**row, "comment_review": outcomes[row["handle"]]}
        if (row.get("handle") in outcomes and row.get("mode") == "CHANNEL_COMMENT"
            and row.get("access") == "READY" and row.get("reason") == "PENDING") else row
        for row in rows
    ]
    updated = {**record, "telegram_target_selection": {**selection, "targets": targets}}
    if targets != rows and store.compare_and_swap(REFRESH_NAMESPACE, str(product_id), record, updated):
        record.update(updated)
