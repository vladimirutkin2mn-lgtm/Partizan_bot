"""Recover an unapproved group draft only under a newly verified manual plan."""

import logging
from collections import Counter
from datetime import UTC, datetime

from app.action_preparation_basis import ACTION_BASIS_NAMESPACE, content_fingerprint
from app.customer_telegram_communities import telegram_handle, timestamp
from app.distribution_schemas import DistributionActionView, DistributionOpportunityView
from app.telegram_group_draft_history import (
    group_context_marker,
    group_destination,
    pending_group_reservations,
    pool_group_holds,
)
from app.telegram_group_draft_scope import resolve_group_review
from app.telegram_message_cadence import CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE
from app.telegram_public_post_links import canonical_public_post
from app.telegram_publication_language import action_language_allowed
from app.telegram_sender_formats import IDENTITY, SLOT, _review_context


def previous_group_review(store, product_id, project_id, action, exp, now):
    """Project an orphan onto the existing manual review path. Never grant an approval.

    The caller either proves the original target is still current or atomically archives
    the old text with a replacement. Merely seeing another plan does neither.
    """
    try:
        return _checked_preview(store, product_id, project_id, action, exp, now)
    except (KeyError, TypeError, ValueError, AttributeError):
        # Malformed legacy evidence cannot release a reservation or stop the search.
        return None


def _checked_preview(store, product_id, project_id, action, exp, now):
    key = str(product_id)
    meta = action.get("operational_metadata") or {}
    play_id = exp.get("distribution_play_id")
    peer = meta.get("telegram_target_entity_id")
    prepared = timestamp(action.get("prepared_at"))
    target = action.get("target_url")
    group = group_destination(target)
    kind = action.get("action_type")
    if (
        action.get("platform") != "TELEGRAM" or kind not in {"REPLY", "STANDALONE_POST"}
        or action.get("status") != "PREPARED" or exp.get("status") != "DRAFT"
        or not action.get("id") or action["id"] != exp.get("action_id")
        or not exp.get("id") or action.get("experiment_id") != exp["id"]
        or not action.get("opportunity_id") or action["opportunity_id"] != exp.get("opportunity_id")
        or exp.get("product_id") != key or not play_id or play_id != meta.get("distribution_play_id")
        or not group or not prepared or prepared > now or type(peer) is not int or peer <= 0
        or not action.get("distribution_identity_id") or not action.get("campaign_slot_id")
        or not (action.get("content_text") or "").strip()
        or action.get("scheduled_at") or action.get("executed_at")
        or meta.get("customer_project_id") not in (None, str(project_id))
        or any(meta.get(k) for k in (
            "customer_execution_request_id", "customer_exact_content_locked",
            "customer_publish_confirmation_required", "customer_skipped_target",
            "telegram_group_review_only", "telegram_group_review_previous_play",
            "telegram_group_review_archived", "telegram_group_edited_at",
        ))
        or store.get(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, action["id"]) is not None
    ):
        return None
    context = _review_context(store, project_id, product_id, now)
    if not context:
        return None
    _, connection, guards = context
    account = str(connection["telegram_user_id"])
    pinned = meta.get("telegram_draft_account_id")
    since = timestamp(connection.get("connected_at"))
    if not since or (str(pinned) != account if pinned is not None else since > prepared):
        return None

    def read(namespace, ident):
        row = store.get(namespace, ident)
        if row is not None:
            guards.append((namespace, ident, row, row))
        return row or {}

    generation = read("distribution_play_generation", key)
    basis = read(ACTION_BASIS_NAMESPACE, action["id"])
    identity = read(IDENTITY, action["distribution_identity_id"])
    slot = read(SLOT, action["campaign_slot_id"])
    profile = identity.get("profile_config") or {}
    if (
        generation.get("product_id") != key or not generation.get("plays")
        or any(p.get("id") == play_id for p in generation["plays"])
        or basis.get("action_id") != action["id"] or basis.get("product_id") != key
        or (basis.get("approach") or {}).get("play_id") != play_id
        or timestamp(basis.get("prepared_at")) != prepared
        or basis.get("target_fingerprint") != content_fingerprint(target)
        or basis.get("content_fingerprint") != content_fingerprint(action["content_text"])
        or identity.get("id") != action["distribution_identity_id"]
        or slot.get("id") != action["campaign_slot_id"] or slot.get("product_id") != key
        or slot.get("distribution_identity_id") != identity.get("id")
        or profile.get("customer_project_id") != str(project_id)
        or str(profile.get("telegram_user_id")) != account
    ):
        return None
    # Use the original saved message, never a fresh observation with the same handle.
    evidence = dict(meta)
    if "telegram_group_message_id" not in meta:
        original = read("audience_distribution_opportunity", action["opportunity_id"])
        native = original.get("metadata") or {}
        checked = timestamp(native.get("source_checked_at"))
        if (
            original.get("id") != action["opportunity_id"] or not checked or checked > prepared
            or native.get("telegram_entity_id") != peer or group_destination(original.get("url")) != group
            or native.get("native_research_status") != "VERIFIED"
        ):
            return None
        evidence.update(group_context_marker(DistributionOpportunityView.model_validate(original)))
    old_id = evidence.get("telegram_group_message_id")
    if kind == "REPLY":
        if type(old_id) is not int or canonical_public_post(target) != f"{group}/{old_id}":
            return None
    elif str(target).casefold() != group:
        return None
    evidence.update(
        telegram_group_review_only=True, telegram_draft_entity_id=peer, telegram_draft_account_id=account,
        customer_project_id=str(project_id), publisher_mode="CLIENT_OWNED",
        telegram_group_original_identity=identity["id"], telegram_group_original_slot=slot["id"],
    )
    return {
        **action, "distribution_identity_id": None, "campaign_slot_id": None,
        "operational_metadata": evidence,
    }, guards


def restore_group_reviews(store, project_id, product_id, record):
    """Keep an exact, still eligible draft in manual review without redrafting or sending."""

    pending = {
        row.get("handle") for row in (record.get("telegram_target_selection") or {}).get("targets", ())
        if row.get("reason") == "PENDING" and row.get("access") == "READY"
        and row.get("mode") in {"GROUP_REPLY", "STANDALONE_POST"} and row.get("handle")
    }
    if not pending:
        return
    now = datetime.now(UTC)
    reserved = list(pending_group_reservations(store, product_id))
    counts = Counter(key for _, _, keys in reserved for key in keys)
    pooled = pool_group_holds(store, product_id, now)
    for exp, action, keys in reserved:
        try:
            if telegram_handle(action.get("target_url")) not in pending:
                continue
            if any(counts[key] != 1 or key[-1] in pooled for key in keys):
                continue
            result = previous_group_review(store, product_id, project_id, action, exp, now)
            if not result:
                continue
            candidate, guards = result
            preview = DistributionActionView.model_validate(candidate)
            match = resolve_group_review(store, product_id, project_id, preview).assignment
            if not match or not action_language_allowed(store, product_id, preview):
                continue
            play, scope = match
            if (
                str(play.id) not in record["telegram_play_ids"]
                or str(scope.identity_id) != action["distribution_identity_id"]
                or str(scope.campaign_slot_id) != action["campaign_slot_id"]
            ):
                continue
            store.replace_snapshots([
                *guards, ("autonomous_opportunity_refresh", str(product_id), record, record),
                ("distribution_experiment", exp["id"], exp, exp),
                ("distribution_action", action["id"], action, candidate),
            ])
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            logging.getLogger(__name__).info("Skipped group draft recovery (%s)", type(exc).__name__)
