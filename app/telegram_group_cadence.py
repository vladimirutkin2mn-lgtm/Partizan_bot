"""Read-only group history. A new play, handle or sender does not reset a conversation."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.action_preparation_basis import content_fingerprint
from app.customer_telegram_communities import telegram_handle, timestamp
from app.telegram_group_format import GROUP_REPLY_WINDOW, latest_group_message, meaningful_group_message
from app.telegram_group_target_guard import verified_group_metadata
from app.telegram_message_cadence import (
    AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS,
    CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
    TELEGRAM_ACCOUNT_MESSAGE_INTERVAL,
    telegram_message_history,
)
from app.telegram_paid_messages import PRICE_FAILURES
from app.telegram_processed_targets import telegram_target_peer

PILOT_GROUP_INTERVAL = timedelta(hours=72)
_GROUP_MODES = {"STANDALONE_POST", "REPLY"}
# Only explicit, definitive pre-send denials can release a potentially delivered message.
CLOSABLE_GROUP_FAILURES = PRICE_FAILURES | {
    "WRITE_FORBIDDEN", "ACCOUNT_BANNED_IN_COMMUNITY",
    "PUBLISH_PRECHECK_FAILED", "COMMUNITY_TARGET_CHANGED", "GROUP_TOO_SMALL",
    "COMMUNITY_TARGET_REQUIRED", "PUBLISHER_ACCOUNT_CHANGED", "INVALID_GROUP_MESSAGE_CONTEXT",
    "SESSION_NOT_AUTHORIZED", "COMMUNITY_NOT_ACCESSIBLE", "RATE_LIMITED", "SLOW_MODE",
    "CLIENT_PUBLISH_API_NOT_CONFIGURED", "CHANNEL_NOT_FOUND", "CHANNEL_USERNAME_INVALID",
    "CHANNEL_ADMIN_REQUIRED", "MESSAGE_TARGET_REQUIRED", "LATEST_MESSAGE_CHECK_FAILED",
    "LATEST_MESSAGE_UNKNOWN", "TARGET_NO_LONGER_LATEST", "TARGET_MESSAGE_CHANGED",
    "TARGET_IS_OWN_MESSAGE", "TARGET_MESSAGE_STALE",
}


@dataclass(frozen=True)
class GroupDeliveryStatus:
    last_sent_at: datetime | None = None
    blocked_reason: str | None = None
    retry_at: datetime | None = None


@dataclass(frozen=True)
class _Delivery:
    handle: str
    peer: int | None
    sent: datetime | None  # None represents a potentially delivered message.
    standalone: bool
    message_id: int | None
    prior_excerpt: str | None
    own_text: str


def _peer(meta):
    value = meta.get("telegram_target_entity_id") or meta.get("telegram_draft_entity_id")
    return value if type(value) is int and value > 0 else None


def _excerpt(text):
    return content_fingerprint(" ".join((text or "")[:220].casefold().split()))


def _pilot(project_id, product_id):
    from app import workspace_llm_cost_pilot as pilot

    # This additional *restriction* must survive a rotated or expired workspace login.
    return str(product_id) == pilot._PRODUCT_ID and str(project_id) == pilot._PROJECT_ID


def _actions(store, product_id, entries):
    if entries is not None:
        for action, experiment, _ in entries:
            if (action.platform == "TELEGRAM" and action.action_type in _GROUP_MODES
                    and str(experiment.product_id) == str(product_id)
                    and action.experiment_id == experiment.id
                    and experiment.action_id == action.id):
                yield action.model_dump(mode="json")
        return
    for exp in store.list_namespace("distribution_experiment", match={"product_id": str(product_id)}):
        action = store.get("distribution_action", str(exp.get("action_id"))) or {}
        if (action.get("id") and action["id"] == exp.get("action_id")
                and action.get("experiment_id") == exp.get("id") and action.get("platform") == "TELEGRAM"
                and action.get("action_type") in _GROUP_MODES):
            yield action


def _deliveries(store, project_id, product_id, entries):
    owners = {}
    for action in _actions(store, product_id, entries):
        handle = telegram_handle(action.get("target_url"))
        meta = action.get("operational_metadata") or {}
        if not handle or meta.get("customer_project_id") not in (None, str(project_id)):
            continue
        receipt = store.get(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, action["id"])
        detail = (receipt or {}).get("metadata") or {}
        if receipt is None:
            if action.get("status") != "EXECUTED":
                continue
            sent = timestamp(action.get("executed_at"))
        elif receipt.get("action_id") != action["id"]:
            sent = None
        elif receipt.get("outcome") == "EXECUTED":
            sent = timestamp(receipt.get("published_at"))
        elif (receipt.get("outcome") != "FAILED" or detail.get("provider_error_type")
              or detail.get("error_code") in AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS
              or detail.get("error_code") not in CLOSABLE_GROUP_FAILURES):
            sent = None
        else:
            continue
        identity = action.get("distribution_identity_id")
        if identity and not meta.get("customer_project_id"):
            if identity not in owners:
                row = store.get("distribution_identity", identity) or {}
                owners[identity] = (row.get("profile_config") or {}).get("customer_project_id")
            if owners[identity] not in (None, str(project_id)):
                continue
        peer = detail.get("source_community_id") or detail.get("remote_peer_id")
        if type(peer) is not int or peer <= 0:
            peer = _peer(meta)
        yield _Delivery(
            handle, peer, sent, action["action_type"] == "STANDALONE_POST",
            detail.get("remote_message_id"), meta.get("telegram_group_excerpt_hash"),
            _excerpt(action.get("content_text")),
        )


class GroupDeliveryHistory:
    """One product-scoped snapshot for the entire queue or portfolio. Never cache across requests."""

    def __init__(self, store, project_id, product_id, *, now=None, entries=None):
        self.store = store
        self.product_id = product_id
        self.now = now or datetime.now(UTC)
        self.pilot = _pilot(project_id, product_id)
        self._by_peer, self._by_handle = {}, {}
        project = store.get("customer_acquisition_projects", str(project_id)) or {}
        if (project.get("id") != str(project_id) or project.get("product_id") != str(product_id)
                or project.get("deleted_at")):
            return
        for delivery in _deliveries(store, project_id, product_id, entries):
            self._by_handle.setdefault(delivery.handle, []).append(delivery)
            if delivery.peer:
                self._by_peer.setdefault(delivery.peer, []).append(delivery)

    def status(self, action) -> GroupDeliveryStatus:
        if action.platform != "TELEGRAM" or action.action_type not in _GROUP_MODES:
            return GroupDeliveryStatus()
        return self._status(
            action.action_type, telegram_handle(action.target_url), _peer(action.operational_metadata),
            action=action,
        )

    def candidate(self, action_type, metadata):
        return self._status(
            action_type, telegram_handle(metadata.get("action_target_url")), telegram_target_peer(metadata),
            metadata=metadata,
        )

    def _status(self, kind, handle, peer, *, action=None, metadata=None):
        rows = self._by_handle.get(handle, ())
        if peer:
            rows = [*self._by_peer.get(peer, ()), *(row for row in rows if not row.peer)]
        latest = max((row.sent for row in rows if row.sent and row.sent <= self.now), default=None)
        if any(not row.sent or row.sent > self.now for row in rows):
            return GroupDeliveryStatus(latest, "GROUP_DELIVERY_UNKNOWN")
        if not latest or kind != "STANDALONE_POST":
            return GroupDeliveryStatus(latest)
        previous = max((row.sent for row in rows if row.standalone), default=None)
        if self.pilot and previous and self.now - previous < PILOT_GROUP_INTERVAL:
            return GroupDeliveryStatus(latest, "GROUP_INTERVAL", previous + PILOT_GROUP_INTERVAL)
        if not self._new_context(handle, peer, latest, rows, action, metadata):
            return GroupDeliveryStatus(latest, "GROUP_CONTEXT_REQUIRED")
        return GroupDeliveryStatus(latest)

    def _new_context(self, handle, peer, latest, rows, action, metadata):
        # A fresh access check alone (or our own recent publication) is not new activity.
        saved = verified_group_metadata(self.store, self.product_id, handle, peer)
        if not saved:
            return False
        group = f"https://t.me/{handle}"
        message = latest_group_message(saved, group)
        if (not message or not meaningful_group_message(message)
                or saved.get("source_post_category") == "PROMOTIONAL"
                or "PROMOTIONAL_POST" in (saved.get("conversation_signals") or ())):
            return False
        published, checked = timestamp(message.get("published_at")), timestamp(saved.get("source_checked_at"))
        if (not published or not checked or not latest < published <= checked <= self.now
                or self.now - published >= GROUP_REPLY_WINDOW):
            return False
        excerpt = _excerpt(message["text"])
        if any(
            excerpt in {row.prior_excerpt, row.own_text}
            or (type(row.message_id) is int and message["message_id"] <= row.message_id)
            for row in rows
        ):
            return False
        if metadata is not None:
            # The writer must actually see that same fresh, meaningful message.
            current = latest_group_message(metadata, group)
            return bool(
                current and meaningful_group_message(current)
                and current["message_id"] == message["message_id"]
                and timestamp(current.get("published_at")) == published and current["text"] == message["text"]
                and metadata.get("source_post_category") != "PROMOTIONAL"
                and "PROMOTIONAL_POST" not in (metadata.get("conversation_signals") or ())
            )
        # Don't allow a previously prepared message to piggyback on a later conversation.
        marker = action.operational_metadata
        prepared = timestamp(action.prepared_at)
        return bool(
            prepared and published <= prepared <= self.now
            and marker.get("telegram_group_message_id") == message["message_id"]
            and marker.get("telegram_group_excerpt_hash") == excerpt
        )


def group_delivery_status(store, project_id, product_id, action, *, now=None) -> GroupDeliveryStatus:
    if action.platform != "TELEGRAM" or action.action_type not in _GROUP_MODES:
        return GroupDeliveryStatus()
    return GroupDeliveryHistory(store, project_id, product_id, now=now).status(action)


def require_group_draft_cadence(store, project_id, product_id, action_type, metadata, *, account_id=None):
    """Cover both manual and automatic draft paths including private pool previews."""
    from app.telegram_client_publishing import TelegramPublishCadenceError

    if not project_id or action_type not in _GROUP_MODES:
        return
    if account_id is None:
        connection = store.get("customer_telegram_connection", str(project_id)) or {}
        account_id = connection.get("telegram_user_id")
    now = datetime.now(UTC)
    if type(account_id) is int and account_id > 0:
        sent, _, _ = telegram_message_history(store, account_id)
        if sent and now - sent < TELEGRAM_ACCOUNT_MESSAGE_INTERVAL:
            raise TelegramPublishCadenceError("Wait 90 minutes between messages from this Telegram account.")
    status = GroupDeliveryHistory(store, project_id, product_id, now=now).candidate(action_type, metadata)
    if status.blocked_reason:
        raise TelegramPublishCadenceError(status.blocked_reason)
