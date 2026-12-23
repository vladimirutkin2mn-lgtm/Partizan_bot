"""One pending group conversation per project and sending account, across both draft formats."""

from datetime import UTC, datetime
from typing import Literal

from app.action_preparation_basis import ACTION_BASIS_NAMESPACE, content_fingerprint
from app.customer_telegram_communities import telegram_handle, timestamp
from app.runtime_store import SnapshotChange
from app.telegram_group_format import GROUP_REPLY_WINDOW, latest_group_message, meaningful_group_message
from app.telegram_processed_targets import MIN_GROUP_DRAFT_AGE, POOL_DRAFTS, pool_group_pending
from app.telegram_public_post_links import canonical_public_post
from app.telegram_writer_v18 import telegram_v18_enabled

_GROUP_ACTIONS = {"STANDALONE_POST", "REPLY"}
_REVIEW_CURSOR = "telegram_group_review_cursor_v1"
GroupReviewDecision = Literal[
    "NEW", "REPLACE", "RECENT", "UNCHANGED", "NO_FRESH_CONTEXT", "UNSUITABLE_CONTEXT",
    "PROTECTED", "HANDLED",
]


class TelegramGroupReviewChanged(ValueError):
    """The selected opportunity, account or review state changed during preparation."""


def group_destination(url) -> str | None:
    handle = telegram_handle(url)
    return f"https://t.me/{handle}" if handle else None


def group_peer_key(peer) -> str | None:
    return f"peer:{peer}" if type(peer) is int and peer > 0 else None


def pool_group_holds(store, product_id, now):
    """A preview on the other author reserves both group formats for one day.

    Unknown outcomes stay reserved. Exact-message duplicates are also excluded
    by processed_telegram_target_keys even after that interval.
    """
    return {
        key for row in store.list_namespace(POOL_DRAFTS, match={"product_id": str(product_id)})
        if pool_group_pending(row, now)
        for key in (group_destination(row.get("target_url")), group_peer_key(row.get("peer_id"))) if key
    }


def group_is_reserved(reserved, project, account, url, peer) -> bool:
    return any(
        (str(project), str(account), key) in reserved
        for key in (group_destination(url), group_peer_key(peer)) if key
    )


def _text_key(message, *, excerpt=False):
    raw = str(message.get("text") or "")
    # Standalone v18 sees only the first 220 characters for the group's register.
    text = " ".join((raw[:220] if excerpt else raw).casefold().split())
    return content_fingerprint(text) if text else None


def group_context_marker(opportunity) -> dict:
    """Keep the evidence of the original target even if discovery replaces its opportunity."""
    message = latest_group_message(opportunity.metadata, str(opportunity.url))
    if message is None:
        return {}
    return {
        "telegram_group_message_id": message["message_id"],
        "telegram_group_message_hash": _text_key(message),
        "telegram_group_excerpt_hash": _text_key(message, excerpt=True),
    }


def _original_context(store, action, group_url, prepared):
    """Read legacy evidence without moving a draft to a new owner of its public handle."""
    meta = action["operational_metadata"]
    old_peer = meta.get("telegram_draft_entity_id")
    old_id = meta.get("telegram_group_message_id")
    old_hash = meta.get("telegram_group_message_hash")
    old_excerpt = meta.get("telegram_group_excerpt_hash")
    if old_peer is None or old_id is None or old_excerpt is None:
        # A legacy preview may predate message markers. Its original opportunity,
        # when retained, must be a snapshot taken no later than its preparation.
        original = store.get("audience_distribution_opportunity", str(action["opportunity_id"])) or {}
        old_meta = original.get("metadata") or {}
        checked = timestamp(old_meta.get("source_checked_at"))
        if (
            group_destination(original.get("url")) == group_url and checked and checked <= prepared
            and old_meta.get("native_research_status") == "VERIFIED"
            and (old_peer is None or str(old_peer) == str(old_meta.get("telegram_entity_id")))
        ):
            if old_peer is None:
                old_peer = old_meta.get("telegram_entity_id")
            previous = latest_group_message(old_meta, group_url)
            if previous and (old_id is None or previous["message_id"] == old_id):
                old_id = previous["message_id"]
                old_hash = old_hash or _text_key(previous)
                old_excerpt = old_excerpt or _text_key(previous, excerpt=True)
    return old_peer, old_id, old_hash, old_excerpt


def _replacement_decision(store, play, scope, group_url, action, experiment, now) -> GroupReviewDecision:
    """Only an older, unbound preview of this exact peer may move into read-only history."""
    meta = action.get("operational_metadata") or {}
    prepared = timestamp(action.get("prepared_at"))
    edited = timestamp(meta.get("telegram_group_edited_at"))
    if (
        action.get("status") != "PREPARED" or experiment.get("status") != "DRAFT"
        or meta.get("telegram_group_review_only") is not True or meta.get("customer_exact_content_locked")
        or meta.get("telegram_group_review_previous_play") or meta.get("customer_execution_request_id")
        or action.get("distribution_identity_id") or action.get("campaign_slot_id")
        or not action.get("id") or str(experiment.get("action_id")) != str(action["id"])
        or not action.get("opportunity_id") or action["opportunity_id"] != experiment.get("opportunity_id")
        or not prepared or ("telegram_group_edited_at" in meta and not edited)
    ):
        return "PROTECTED"
    last_touch = max(prepared, edited or prepared)
    if now - last_touch < MIN_GROUP_DRAFT_AGE:
        return "RECENT"
    from app.telegram_group_draft_scope import current_group_draft_opportunity

    try:
        current = current_group_draft_opportunity(store, play.product_id, play)
    except (KeyError, ValueError):
        return "PROTECTED"
    basis = store.get(ACTION_BASIS_NAMESPACE, str(action["id"])) or {}
    peer = current.metadata.get("telegram_entity_id")
    old_peer, old_id, old_hash, old_excerpt = _original_context(store, action, group_url, prepared)
    if (
        type(peer) is not int or peer <= 0 or str(peer) != str(old_peer)
        or basis.get("product_id") != str(play.product_id)
        or basis.get("action_id") != str(action["id"])
        or basis.get("target_fingerprint") != content_fingerprint(action.get("target_url"))
    ):
        return "PROTECTED"
    latest = latest_group_message(current.metadata, group_url)
    published = timestamp(latest.get("published_at")) if latest else None
    checked = timestamp(current.metadata.get("source_checked_at"))
    preflight = current.metadata.get("publisher_participation_preflight") or {}
    access_at = timestamp(preflight.get("checked_at"))
    # The scope pins the latest native message to the registry and the current map.
    # A new access check for the group alone does not establish a change of topic.
    if (
        not getattr(scope, "reply_context_hash", None)
        or not latest or not published or not checked or not last_touch < published <= checked <= now
        or now - published >= GROUP_REPLY_WINDOW or not _text_key(latest)
        or preflight.get("status") != "READY" or not access_at or not published <= access_at <= now
    ):
        return "NO_FRESH_CONTEXT"
    if (
        (old_id is not None and (type(old_id) is not int or latest["message_id"] <= old_id))
        or _text_key(latest) == old_hash
    ):
        return "UNCHANGED"
    if play.action_type == "STANDALONE_POST":
        # A link or promotion cannot displace a previous reply by changing the format.
        signals = current.metadata.get("conversation_signals") or ()
        if (
            not meaningful_group_message(latest)
            or current.metadata.get("source_post_category") == "PROMOTIONAL"
            or not isinstance(signals, (tuple, list)) or "PROMOTIONAL_POST" in signals
        ):
            return "UNSUITABLE_CONTEXT"
        if action.get("action_type") == "STANDALONE_POST":
            if _text_key(latest, excerpt=True) == old_excerpt:
                return "UNCHANGED"
            # The older standalone writer would not receive this new excerpt.
            if not telegram_v18_enabled():
                return "PROTECTED"
    return "REPLACE"


def _evaluate_review(
    store, play, scope, new_id=None,
) -> tuple[GroupReviewDecision, list[SnapshotChange] | None]:
    """Use the same read-only verdict for the search report, ranking and the final atomic write."""
    group_url = group_destination(scope.target_url)
    if not group_url:
        return "PROTECTED", None
    peer = group_peer_key(getattr(scope, "peer_id", None))
    cursor_key = f"{play.product_id}:{scope.project_id}:{scope.telegram_user_id}:{peer or group_url}"
    cursor = store.get(_REVIEW_CURSOR, cursor_key) if new_id else None
    now = datetime.now(UTC)
    if {group_url, peer} & pool_group_holds(store, play.product_id, now):
        return "HANDLED", None
    decision: GroupReviewDecision = "NEW"
    changes = []
    for exp in store.list_namespace("distribution_experiment", match={"product_id": str(play.product_id)}):
        action = store.get("distribution_action", str(exp.get("action_id"))) or {}
        if (
            action.get("experiment_id") != exp.get("id") or action.get("platform") != "TELEGRAM"
            or action.get("action_type") not in _GROUP_ACTIONS
        ):
            continue
        meta = action.get("operational_metadata") or {}
        if meta.get("telegram_group_review_only"):
            if (
                meta.get("customer_project_id") != str(scope.project_id)
                or str(meta.get("telegram_draft_account_id")) != str(scope.telegram_user_id)
            ):
                continue
        elif action.get("distribution_identity_id") != str(scope.identity_id):
            continue
        if group_destination(action.get("target_url")) != group_url:
            # A renamed group keeps its reservation. Never move the pending text to another URL.
            prior = meta.get("telegram_draft_entity_id") or meta.get("telegram_target_entity_id")
            if peer and peer == group_peer_key(prior) and action.get("status") in {"PREPARED", "APPROVED"}:
                return "PROTECTED", None
            continue
        if action.get("opportunity_id") == str(play.opportunity_id):
            return "HANDLED", None
        if (
            play.action_type == "REPLY" and action.get("action_type") == "REPLY"
            and canonical_public_post(action.get("target_url")) == canonical_public_post(scope.target_url)
            and (action.get("status") in {"EXECUTED", "FAILED"} or meta.get("customer_skipped_target"))
        ):
            return "HANDLED", None
        if action.get("status") not in {"PREPARED", "APPROVED"}:
            continue
        if decision == "REPLACE":
            return "PROTECTED", None
        if "telegram_group_original_identity" in meta and (
            meta.get("telegram_group_original_identity") not in (None, str(scope.identity_id))
            or meta.get("telegram_group_original_slot") not in (None, str(scope.campaign_slot_id))
        ):
            return "PROTECTED", None
        previous = action
        if not meta.get("telegram_group_review_only"):
            from app.telegram_previous_group_drafts import previous_group_review

            if (
                play.status != "READY" or action.get("campaign_slot_id") != str(scope.campaign_slot_id)
                or meta.get("telegram_target_entity_id") != scope.peer_id
            ):
                return "PROTECTED", None
            recovered = previous_group_review(store, play.product_id, scope.project_id, action, exp, now)
            if not recovered:
                return "PROTECTED", None
            previous, guards = recovered
            if previous["operational_metadata"]["telegram_draft_account_id"] != str(scope.telegram_user_id):
                return "PROTECTED", None
            if new_id:
                changes.extend(guards)
        decision = _replacement_decision(store, play, scope, group_url, previous, exp, now)
        if decision != "REPLACE":
            return decision, None
        if new_id is None:
            continue
        archived = {**action, "status": "SKIPPED", "operational_metadata": {
            **previous["operational_metadata"], "telegram_group_review_archived": True,
            "telegram_group_replaced_at": now.isoformat(), "telegram_group_replaced_by": str(new_id),
        }}
        changes.extend([
            ("distribution_action", str(action["id"]), action, archived),
            ("distribution_experiment", str(exp["id"]), exp, {**exp, "status": "CANCELLED"}),
        ])
    if new_id:
        changes.append((_REVIEW_CURSOR, cursor_key, cursor, {"action_id": str(new_id)}))
    return decision, changes


def group_review_decision(store, play, scope) -> GroupReviewDecision:
    """Only NEW and REPLACE leave this verified group eligible for a draft."""
    return _evaluate_review(store, play, scope)[0]


def group_review_changes(store, play, scope, *, new_id=None) -> list[SnapshotChange] | None:
    """Persist guards and archival changes only with a successfully composed replacement."""
    decision, changes = _evaluate_review(store, play, scope, new_id)
    # A concurrent Skip can remove the old preview after ranking. A READY
    # replacement must not silently turn into a new unrelated draft.
    if getattr(play, "status", None) == "READY" and decision != "REPLACE":
        return None
    return changes


def telegram_group_review_already_handled(store, play, scope) -> bool:
    return group_review_changes(store, play, scope) is None


def pending_group_reservations(store, product_id):
    """Keep individual reservations distinguishable when recovering a missing plan."""
    for exp in store.list_namespace("distribution_experiment", match={"product_id": str(product_id)}):
        if exp.get("status") not in {"DRAFT", "APPROVED"}:
            continue
        action = store.get("distribution_action", str(exp.get("action_id"))) or {}
        if (
            action.get("status") not in {"PREPARED", "APPROVED"}
            or action.get("experiment_id") != exp.get("id")
            or action.get("platform") != "TELEGRAM" or action.get("action_type") not in _GROUP_ACTIONS
        ):
            continue
        meta = action.get("operational_metadata") or {}
        if meta.get("telegram_group_review_only") or meta.get("telegram_group_review_previous_play"):
            project, account = meta.get("customer_project_id"), meta.get("telegram_draft_account_id")
        else:
            identity = store.get("distribution_identity", str(action.get("distribution_identity_id"))) or {}
            profile = identity.get("profile_config") or {}
            project, account = profile.get("customer_project_id"), profile.get("telegram_user_id")
        target = group_destination(action.get("target_url"))
        if project and account and target:
            keys = {(str(project), str(account), target)}
            peer = group_peer_key(
                meta.get("telegram_draft_entity_id") or meta.get("telegram_target_entity_id")
            )
            if peer:
                keys.add((str(project), str(account), peer))
            yield exp, action, keys


def pending_group_review_scopes(store, product_id):
    """Pending replies and standalone messages reserve the same chat for this sender."""
    return {key for _, _, keys in pending_group_reservations(store, product_id) for key in keys}


def pending_group_review_opportunities(store, product_id):
    """Map reserved group drafts to executable opportunities in the saved plan."""
    reserved = pending_group_review_scopes(store, product_id)
    pooled = pool_group_holds(store, product_id, datetime.now(UTC))
    if not reserved and not pooled:
        return set()
    generation = store.get("distribution_play_generation", str(product_id)) or {}
    mapping = store.get("audience_distribution_map", str(product_id)) or {}
    groups = {
        row["id"]: row
        for row in mapping.get("opportunities") or []
        if row.get("kind") == "GROUP" and row.get("platform") == "TELEGRAM"
    }
    result = set()
    for play in generation.get("plays") or []:
        target = groups.get(play.get("opportunity_id"))
        if not target or play.get("action_type") not in _GROUP_ACTIONS or play.get("status") != "READY":
            continue
        identity = store.get("distribution_identity", str(play.get("selected_identity_id"))) or {}
        profile = identity.get("profile_config") or {}
        peer = (target.get("metadata") or {}).get("telegram_entity_id")
        if {group_destination(target.get("url")), group_peer_key(peer)} & pooled or group_is_reserved(
            reserved, profile.get("customer_project_id"), profile.get("telegram_user_id"),
            target.get("url"), peer,
        ):
            result.add(play["opportunity_id"])
    return result
