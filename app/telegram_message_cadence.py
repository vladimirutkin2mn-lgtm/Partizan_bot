"""Use confirmed and unresolved sends to space messages from one Telegram account."""

from datetime import UTC, datetime, timedelta

from app.runtime_store import RuntimeStateStore

TELEGRAM_ACCOUNT_MESSAGE_INTERVAL = timedelta(minutes=90)
TELEGRAM_CHANNEL_COMMENT_INTERVAL = timedelta(hours=24)
CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE = "customer_telegram_publish_receipt"
AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS = frozenset({"PUBLISH_FAILED"})


def _receipt_time(value: object) -> datetime | None:
    try:
        timestamp = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return timestamp.astimezone(UTC) if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)


def telegram_message_history(
    store: RuntimeStateStore,
    account_id: int,
    *,
    comment_channel: str | None = None,
    source_community_id: int | None = None,
) -> tuple[datetime | None, datetime | None, int | None]:
    """Return the latest account message and same-channel comment from durable receipts."""
    match = None if store.ephemeral else {"metadata": {"telegram_user_id": account_id}}
    rows = store.list_namespace(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, match=match)
    last_message = last_comment = None
    last_post_id = None
    for row in rows:
        metadata = row.get("metadata") or {}
        if metadata.get("telegram_user_id") != account_id:
            continue
        outcome = row.get("outcome")
        if outcome == "EXECUTED":
            observed = _receipt_time(row.get("published_at") or row.get("created_at"))
        elif outcome == "IN_PROGRESS" or (
            outcome == "FAILED"
            and (
                metadata.get("provider_error_type")
                or metadata.get("error_code") in AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS
            )
        ):
            # A dropped connection can leave a message on Telegram without a receipt.
            observed = _receipt_time(row.get("created_at"))
        else:
            continue
        if observed is None:
            continue
        if last_message is None or observed > last_message:
            last_message = observed

        if comment_channel is None or metadata.get("action_type") != "COMMENT":
            continue
        previous_community_id = metadata.get("source_community_id")
        if source_community_id is not None and previous_community_id is not None:
            same_channel = previous_community_id == source_community_id
        else:
            same_channel = str(metadata.get("target_username") or "").casefold() == comment_channel
        if same_channel and (last_comment is None or observed > last_comment):
            last_comment = observed
            post_id = metadata.get("comment_to_message_id") or metadata.get("reply_to_message_id")
            last_post_id = post_id if type(post_id) is int and post_id > 0 else None
    return last_message, last_comment, last_post_id
