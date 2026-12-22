"""Public Telegram posts already handled for a product and publishing identity."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid5

from app.customer_telegram_communities import public_telegram_url, timestamp
from app.runtime_store import RuntimeStateStore
from app.telegram_public_post_links import canonical_public_post

POOL_DRAFTS = "workspace_pool_comment_drafts_v1"
MIN_GROUP_DRAFT_AGE = timedelta(days=1)
_ALL_IDENTITIES = object()
_POST_MODES = {"COMMENT": "CHANNEL_COMMENT", "REPLY": "GROUP_REPLY"}
_HANDLED = {"PREPARED", "APPROVED", "EXECUTED", "FAILED"}


def telegram_target_peer(metadata: dict) -> int | None:
    if metadata.get("native_research_status") != "VERIFIED":
        return None
    try:
        return int(str(metadata.get("telegram_entity_id"))) or None
    except (ValueError, TypeError):
        return None


def telegram_target_key(mode: str, url: object, entity_id: int | None = None) -> tuple[str, str]:
    mode = _POST_MODES.get(mode, mode)
    canonical = public_telegram_url(url) if mode == "STANDALONE_POST" else canonical_public_post(url)
    if entity_id is not None and canonical and mode in _POST_MODES.values():
        return mode, f"entity:{entity_id}:message:{canonical.rsplit('/', 1)[-1]}"
    normalized = (canonical or str(url or "").strip().split("?", 1)[0].rstrip("/")).casefold()
    return mode, normalized


def telegram_target_keys(mode: str, url: object, entity_id: int | None) -> set[tuple[str, str]]:
    # For older actions with no verifiable original peer, preserve exact-URL history.
    return {telegram_target_key(mode, url, entity_id), telegram_target_key(mode, url)}


def pool_group_pending(row, now):
    """A new message in a group may be considered a day after a successful preview."""
    if row.get("action_type") not in {"REPLY", "STANDALONE_POST"}:
        return False
    if row.get("status") in {"RESERVED", "UNKNOWN"}:
        return True
    at = timestamp(row.get("created_at"))
    return row.get("status") == "READY" and (not at or now - at < MIN_GROUP_DRAFT_AGE)


def _target_history(store: RuntimeStateStore, product_id: UUID, identity_id):
    # Private draft reservations are product-wide. A new author or an expired
    # allocation is not a reason to pay for the same comment again.
    for row in store.list_namespace(POOL_DRAFTS, match={"product_id": str(product_id)}):
        if row.get("status") not in {"RESERVED", "READY", "UNKNOWN"}:
            continue
        action_type = row.get("action_type", "COMMENT")
        if action_type in {"REPLY", "STANDALONE_POST"}:
            # The latest message supplied the context for either group format.
            # Keep its key even if the next plan chooses the other format.
            for key in telegram_target_keys("REPLY", row["context_url"], row["peer_id"]):
                yield "*", key, row["id"], True, "PROCESSED"
            if not pool_group_pending(row, datetime.now(UTC)):
                continue
            action_type = "STANDALONE_POST"
            url = row["context_url"].rsplit("/", 1)[0]
        else:
            url = row["target_url"]
        for key in telegram_target_keys(action_type, url, row["peer_id"]):
            yield "*", key, row["id"], True, "PROCESSED"
    for experiment in store.list_namespace("distribution_experiment", match={"product_id": str(product_id)}):
        action_id = str(experiment.get("action_id"))
        action = store.get("distribution_action", action_id) or {}
        if action.get("platform") != "TELEGRAM" or not action.get("target_url"):
            continue
        actor = action.get("distribution_identity_id")
        action_type, status = action.get("action_type"), action.get("status")
        metadata = action.get("operational_metadata") or {}
        # An ordinary standalone draft has a deterministic ID. After recovery
        # its original sender still needs the ID in the retry history. The
        # conversation reservation handles open previews separately.
        if (
            action_type == "STANDALONE_POST" and metadata.get("telegram_group_review_only")
            and metadata.get("telegram_group_original_identity")
        ):
            actor = metadata["telegram_group_original_identity"]
            if identity_id is _ALL_IDENTITIES or str(actor) == str(identity_id):
                key = telegram_target_key(action_type, action["target_url"])
                yield str(actor), key, action_id, False, status
            continue
        # A skipped preview never had a distribution identity. Preserve the
        # owner's decision for that exact message when a sender becomes eligible.
        if (
            actor is None and action_type == "REPLY" and status == "SKIPPED"
            and metadata.get("telegram_group_review_only") is True
            and metadata.get("customer_skipped_target") is True
        ):
            actor = "*"
        if actor != "*" and identity_id is not _ALL_IDENTITIES and str(actor) != str(identity_id):
            continue
        if action_type == "STANDALONE_POST" and not metadata.get("telegram_group_review_only"):
            handled = status in {"PREPARED", "APPROVED"}
        elif action_type in _POST_MODES:
            owner_skipped = status == "SKIPPED" and metadata.get("customer_skipped_target") is True
            handled = status in _HANDLED or owner_skipped
        else:
            continue
        entity_id = metadata.get("telegram_target_entity_id")
        if "telegram_target_entity_id" not in metadata and action_type in _POST_MODES:
            original = store.get(
                "audience_distribution_opportunity", str(action.get("opportunity_id")),
            ) or {}
            entity_id = telegram_target_peer(original.get("metadata") or {})
        key = telegram_target_key(action_type, action["target_url"], entity_id)
        yield str(actor), key, action_id, handled, status


def processed_telegram_target_keys(
    store: RuntimeStateStore, product_id: UUID, *, identity_id=_ALL_IDENTITIES,
) -> set[tuple[str, str]]:
    """Pending group drafts reserve a chat. A resolved group message only consumes that action."""
    return {key for _, key, _, handled, _ in _target_history(store, product_id, identity_id) if handled}


def telegram_target_dispositions(store: RuntimeStateStore, product_id: UUID, *, identity_id):
    """Same reservations as processed_telegram_target_keys, with a public reason for each."""
    reasons = {}
    for _, key, _, handled, status in _target_history(store, product_id, identity_id):
        if handled:
            if status in {"PREPARED", "APPROVED"}:
                reasons[key] = "PENDING"
            else:
                reasons.setdefault(key, "PROCESSED")
    return reasons


def processed_telegram_targets_by_identity(
    store: RuntimeStateStore, product_id: UUID,
) -> dict[str, set[tuple[str, str]]]:
    """Index one product's handled targets once for an entire autonomous portfolio."""
    by_identity: dict[str, set[tuple[str, str]]] = {}
    for actor, key, _, handled, _ in _target_history(store, product_id, _ALL_IDENTITIES):
        if handled:
            by_identity.setdefault(actor, set()).add(key)
    return by_identity


def telegram_draft_id(
    store: RuntimeStateStore, product_id: UUID, identity_id, action_type, url, entity_id: int | None = None,
) -> UUID:
    """Concurrent workers with the same target history must contend on the same INSERT."""
    target = telegram_target_key(action_type, url, entity_id)
    matching = telegram_target_keys(action_type, url, entity_id)
    previous = []
    for _, key, action_id, handled, _ in _target_history(store, product_id, identity_id):
        if key in matching:
            if handled:
                raise ValueError("This Telegram target has already been prepared or handled")
            previous.append(action_id)
    # After an eligible retry or a resolved group message, start a new action.
    # Older, randomly assigned action IDs participate in this history as well.
    scope = ":".join(("telegram-draft", str(identity_id), *target, *sorted(previous)))
    return uuid5(product_id, scope)
