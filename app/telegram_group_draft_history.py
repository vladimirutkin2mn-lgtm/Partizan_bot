"""One pending group conversation per project and sending account, across both draft formats."""

from datetime import UTC, datetime, timedelta

from app.action_preparation_basis import ACTION_BASIS_NAMESPACE, content_fingerprint
from app.customer_telegram_communities import telegram_handle, timestamp
from app.runtime_store import SnapshotChange
from app.telegram_group_format import GROUP_REPLY_WINDOW, latest_group_message
from app.telegram_public_post_links import canonical_public_post

_GROUP_ACTIONS = {"STANDALONE_POST", "REPLY"}
_REVIEW_CURSOR = "telegram_group_review_cursor_v1"
# Do not spend another generation on every chat message. Time alone never expires a draft.
MIN_GROUP_DRAFT_AGE = timedelta(days=1)


class TelegramGroupReviewChanged(ValueError):
    """The selected opportunity, account or review state changed during preparation."""


def group_destination(url) -> str | None:
    handle = telegram_handle(url)
    return f"https://t.me/{handle}" if handle else None


def group_peer_key(peer) -> str | None:
    return f"peer:{peer}" if type(peer) is int and peer > 0 else None


def group_is_reserved(reserved, project, account, url, peer) -> bool:
    return any(
        (str(project), str(account), key) in reserved
        for key in (group_destination(url), group_peer_key(peer)) if key
    )


def _text_key(message):
    text = " ".join(str(message.get("text") or "").casefold().split())
    return content_fingerprint(text) if text else None


def group_context_marker(opportunity) -> dict:
    """Keep the evidence of the original target even if discovery replaces its opportunity."""
    message = latest_group_message(opportunity.metadata, str(opportunity.url))
    if message is None:
        return {}
    return {"telegram_group_message_id": message["message_id"],
            "telegram_group_message_hash": _text_key(message)}


def _superseded(store, play, group_url, action, experiment, now) -> bool:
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
        or action.get("opportunity_id") != experiment.get("opportunity_id")
        or not prepared or now - max(prepared, edited or prepared) < MIN_GROUP_DRAFT_AGE
    ):
        return False
    from app.telegram_group_draft_scope import current_group_draft_opportunity

    try:
        current = current_group_draft_opportunity(store, play.product_id, play)
    except (KeyError, ValueError):
        return False
    basis = store.get(ACTION_BASIS_NAMESPACE, str(action["id"])) or {}
    peer = current.metadata.get("telegram_entity_id")
    old_peer = meta.get("telegram_draft_entity_id")
    old_id = meta.get("telegram_group_message_id")
    old_hash = meta.get("telegram_group_message_hash")
    if old_peer is None or old_id is None:
        original = store.get("audience_distribution_opportunity", str(action["opportunity_id"])) or {}
        old_meta = original.get("metadata") or {}
        checked = timestamp(old_meta.get("source_checked_at"))
        if group_destination(original.get("url")) == group_url and checked and checked <= prepared:
            old_peer = old_peer or old_meta.get("telegram_entity_id")
            previous = latest_group_message(old_meta, group_url)
            if previous and old_id is None:
                old_id, old_hash = previous["message_id"], _text_key(previous)
    if (
        type(peer) is not int or peer <= 0 or str(peer) != str(old_peer)
        or basis.get("product_id") != str(play.product_id)
        or basis.get("action_id") != str(action["id"])
        or basis.get("target_fingerprint") != content_fingerprint(action.get("target_url"))
    ):
        return False
    latest = latest_group_message(current.metadata, group_url)
    published = timestamp(latest.get("published_at")) if latest else None
    checked = timestamp(current.metadata.get("source_checked_at"))
    if (
        not latest or not published or not checked or not prepared < published <= checked <= now
        or now - published >= GROUP_REPLY_WINDOW
        or (old_id is not None and (type(old_id) is not int or latest["message_id"] <= old_id))
        or not _text_key(latest) or _text_key(latest) == old_hash
    ):
        return False
    # A new question has a concrete target. A reply whose thread has moved on is stale too.
    # An evergreen introduction does not need rewriting for every new standalone chat line.
    return play.action_type == "REPLY" or action.get("action_type") == "REPLY"


def group_review_changes(store, play, scope, *, new_id=None) -> list[SnapshotChange] | None:
    """Return CAS guards and archival changes. None means the target is already occupied.

    Reads have no side effects. Persist this set ONLY with a successfully composed replacement.
    """
    group_url = group_destination(scope.target_url)
    if not group_url:
        return None
    peer = group_peer_key(getattr(scope, "peer_id", None))
    cursor_key = f"{play.product_id}:{scope.project_id}:{scope.telegram_user_id}:{peer or group_url}"
    cursor = store.get(_REVIEW_CURSOR, cursor_key) if new_id else None
    now = datetime.now(UTC)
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
                return None
            continue
        if action.get("opportunity_id") == str(play.opportunity_id):
            return None
        if (
            play.action_type == "REPLY" and action.get("action_type") == "REPLY"
            and canonical_public_post(action.get("target_url")) == canonical_public_post(scope.target_url)
            and (action.get("status") in {"EXECUTED", "FAILED"} or meta.get("customer_skipped_target"))
        ):
            return None
        if action.get("status") not in {"PREPARED", "APPROVED"}:
            continue
        if changes or not _superseded(store, play, group_url, action, exp, now):
            return None
        archived = {**action, "status": "SKIPPED", "operational_metadata": {
            **meta, "telegram_group_review_archived": True,
            "telegram_group_replaced_at": now.isoformat(), "telegram_group_replaced_by": str(new_id),
        }}
        changes.extend([
            ("distribution_action", str(action["id"]), action, archived),
            ("distribution_experiment", str(exp["id"]), exp, {**exp, "status": "CANCELLED"}),
        ])
    if new_id:
        changes.append((_REVIEW_CURSOR, cursor_key, cursor, {"action_id": str(new_id)}))
    return changes


def telegram_group_review_already_handled(store, play, scope) -> bool:
    return group_review_changes(store, play, scope) is None


def pending_group_review_scopes(store, product_id):
    """Pending replies and standalone messages reserve the same chat for this sender."""
    reserved = set()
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
            reserved.add((str(project), str(account), target))
            peer = group_peer_key(
                meta.get("telegram_draft_entity_id") or meta.get("telegram_target_entity_id")
            )
            if peer:
                reserved.add((str(project), str(account), peer))
    return reserved


def pending_group_review_opportunities(store, product_id):
    """Map reserved group drafts to executable opportunities in the saved plan."""
    reserved = pending_group_review_scopes(store, product_id)
    if not reserved:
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
        if group_is_reserved(
            reserved, profile.get("customer_project_id"), profile.get("telegram_user_id"),
            target.get("url"), (target.get("metadata") or {}).get("telegram_entity_id"),
        ):
            result.add(play["opportunity_id"])
    return result
