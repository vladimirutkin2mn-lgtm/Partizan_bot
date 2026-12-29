"""Read-only delivery state for the workspace and explicit closure of unsent approvals."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.customer_execution_boundary import require_customer_bound_mutation_scope
from app.customer_telegram_communities import telegram_handle, timestamp
from app.database_advisory_lock import runtime_advisory_lock
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_cadence import CLOSABLE_GROUP_FAILURES
from app.telegram_message_cadence import (
    AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS,
    CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
    TELEGRAM_ACCOUNT_MESSAGE_INTERVAL,
    telegram_message_history,
)
from app.telegram_paid_messages import PRICE_FAILURES, star_amount
from app.telegram_review_policy import telegram_review_policy

GROUP_LOCK = "telegram_group_delivery_v1"
_DECLINED = "telegram_group_review_block_v1"
_DENIALS = {"WRITE_FORBIDDEN", "ACCOUNT_BANNED_IN_COMMUNITY"}


@dataclass(frozen=True)
class Delivery:
    status: str | None = None
    checked_at: datetime | None = None
    retry_at: datetime | None = None
    stars: int | None = None

    @property
    def blocker(self):
        if self.status == "COOLDOWN":
            return f"Telegram sending interval. Try after {self.retry_at:%d %b %H:%M:%S} UTC."
        return {
            "DELIVERY_UNKNOWN": "Delivery is unconfirmed. Please reconcile before retrying.",
            "WRITE_FORBIDDEN": "The Telegram account cannot write in this group.",
            "MESSAGE_PRICE_UNKNOWN": "A free message could not be verified. No payment authorized.",
            "PAID_MESSAGE_REQUIRED": (
                f"This group requires {self.stars} Stars per message. Payment is disabled."
                if self.stars else "This group charges Stars per message. Payment is disabled."
            ),
            "FRESH_CONTEXT_REQUIRED": "Wait for a new conversation and review a fresh draft.",
        }.get(self.status)


def group_action(action):
    return action.platform == "TELEGRAM" and action.action_type in {"REPLY", "STANDALONE_POST"}


def account_retry_at(store, connection, now):
    account = connection.get("telegram_user_id")
    if type(account) is int and account > 0 and connection.get("status") == "ACTIVE":
        sent, _, _ = telegram_message_history(store, account)
        if sent and sent + TELEGRAM_ACCOUNT_MESSAGE_INTERVAL > now:
            return sent + TELEGRAM_ACCOUNT_MESSAGE_INTERVAL
    return None


def receipt_delivery(receipt):
    if not receipt or receipt.outcome == "EXECUTED":
        return Delivery()
    meta = receipt.metadata
    code = meta.get("error_code")
    if (receipt.outcome != "FAILED" or meta.get("provider_error_type")
            or code in AMBIGUOUS_TELEGRAM_PUBLISH_ERRORS or code not in CLOSABLE_GROUP_FAILURES):
        return Delivery("DELIVERY_UNKNOWN", receipt.created_at)
    if code in PRICE_FAILURES:
        return Delivery(code, receipt.created_at, stars=star_amount(meta.get("required_stars")))
    return Delivery("WRITE_FORBIDDEN" if code in _DENIALS else "NOT_SENT", receipt.created_at)


def record_block(store, project_id, action, status, *, retry_at=None, stars=None):
    """Last local refusal, distinct from a transport receipt. Never persist free-form exceptions."""
    if not group_action(action) or status not in {
        "COOLDOWN", "WRITE_FORBIDDEN", "NOT_SENT", "FRESH_CONTEXT_REQUIRED", *PRICE_FAILURES,
    }:
        return
    store.put(_DECLINED, str(action.id), {
        "project": str(project_id), "status": status, "at": datetime.now(UTC).isoformat(),
        "retry_at": retry_at.isoformat() if retry_at else None, "stars": star_amount(stars),
    })


def _saved_block(store, project_id, action):
    row = store.get(_DECLINED, str(action.id))
    if not row or row.get("project") != str(project_id):
        return Delivery()
    return Delivery(row["status"], timestamp(row["at"]), timestamp(row.get("retry_at")),
                    star_amount(row.get("stars")))


def price_or_write_block(store, project_id, action, connection, now):
    handle = telegram_handle(action.target_url)
    if not handle:
        return None
    memory = TelegramCommunityRestrictionMemory(store)
    if restricted := memory.get(project_id, handle):
        return Delivery("WRITE_FORBIDDEN", timestamp(restricted.get("last_observed_at")))
    row = memory.latest_access(project_id, handle) or {}
    checked = timestamp(row.get("checked_at"))
    since = timestamp(connection.get("connected_at"))
    if (row.get("project_id") != str(project_id) or row.get("community_handle") != handle
            or row.get("publisher_account_key") != memory.account_key_from_user_id(
                connection.get("telegram_user_id"))
            or not checked or not since or not since <= checked <= now
            or now - checked > timedelta(hours=6)):
        return None
    if row.get("status") == "NO_WRITE_ACCESS":
        return Delivery("WRITE_FORBIDDEN", checked)
    if row.get("reason") in PRICE_FAILURES:
        meta = action.operational_metadata
        peer = meta.get("telegram_target_entity_id") or meta.get("telegram_draft_entity_id")
        if not peer or row.get("peer_id") != peer:
            return Delivery("MESSAGE_PRICE_UNKNOWN", checked)
        return Delivery(row["reason"], checked, stars=star_amount(row.get("required_stars")))
    return None


def review_delivery(store, project_id, action, receipt, *, connection, now, group, retry_at, current):
    if receipt is not None:
        return receipt_delivery(receipt)
    saved = _saved_block(store, project_id, action)
    if not current:
        if saved.status and saved.status != "NOT_SENT":
            return saved
        return Delivery("NOT_SENT" if action.status == "APPROVED" else None, saved.checked_at)
    if group.blocked_reason == "GROUP_DELIVERY_UNKNOWN":
        return Delivery("DELIVERY_UNKNOWN")
    if denied := price_or_write_block(store, project_id, action, connection, now):
        return denied
    if group.blocked_reason == "GROUP_CONTEXT_REQUIRED":
        return Delivery("FRESH_CONTEXT_REQUIRED", saved.checked_at)
    retry = max((d for d in (retry_at, group.retry_at) if d), default=None)
    if retry:
        return Delivery("COOLDOWN", saved.checked_at, retry)
    if action.status == "APPROVED":
        return Delivery("NOT_SENT", saved.checked_at)
    return Delivery()


def may_close(action, experiment, project, project_id, receipt):
    meta = action.operational_metadata
    return bool(
        group_action(action) and action.status == "APPROVED" and experiment.status == "APPROVED"
        and action.id == experiment.action_id and action.experiment_id == experiment.id
        and action.opportunity_id == experiment.opportunity_id
        and not project.get("deleted_at")
        and project.get("id") == str(project_id) and project.get("product_id") == str(experiment.product_id)
        and (project.get("channel_publisher_modes") or {}).get("TELEGRAM") == "CLIENT_OWNED"
        and telegram_review_policy(project) == "REQUIRE_APPROVAL"
        and meta.get("customer_project_id") in (None, str(project_id))
        and not action.scheduled_at and not action.executed_at
        and not any(meta.get(k) for k in (
            "customer_execution_request_id", "customer_exact_content_locked",
            "customer_publish_confirmation_required", "telegram_group_review_only",
        ))
        and (not receipt or (
            receipt.action_id == action.id and receipt.outcome == "FAILED"
            and receipt_delivery(receipt).status != "DELIVERY_UNKNOWN"
        ))
    )


def close_approval(store, project_id, action_id, payload, *, sender_check):
    """The same lock spans dispatch, including durable reservation and confirmation."""
    from app.distribution_execution_service import distribution_execution_service as service
    from app.telegram_client_publishing import customer_telegram_client_publish_service as publisher

    key = str(action_id)
    with runtime_advisory_lock(store, GROUP_LOCK, str(project_id)) as acquired:
        if not acquired:
            raise ValueError("A delivery is being checked. Refresh its status.")
        project = store.get("customer_acquisition_projects", str(project_id)) or {}
        action = service.get_action(action_id)
        experiment = service.get_experiment(action.experiment_id)
        receipt = publisher.get_receipt(action_id)
        require_customer_bound_mutation_scope(action, "close without sending")
        if (payload.edited_text is not None or not may_close(action, experiment, project, project_id, receipt)
                or str(action.target_url) != payload.expected_target_url
                or action.content_text != payload.expected_content_text):
            raise ValueError("This approval can no longer be closed. Refresh its status.")
        connection = store.get("customer_telegram_connection", str(project_id)) or {}
        identity_key = str(action.distribution_identity_id)
        identity = store.get("distribution_identity", identity_key)
        if not connection or not identity or sender_check(store, project_id, action, connection)[0]:
            raise ValueError("The Telegram sender changed. Refresh its status.")
        original = store.get("distribution_action", key)
        exp = store.get("distribution_experiment", str(experiment.id))
        if (not original or not exp or type(action).model_validate(original) != action
                or type(experiment).model_validate(exp) != experiment):
            raise ValueError("The group approval changed.")
        changes = [
            ("customer_acquisition_projects", str(project_id), project, project),
            ("customer_telegram_connection", str(project_id), connection, connection),
            ("distribution_identity", identity_key, identity, identity),
            ("distribution_action", key, original, {
                **original, "status": "SKIPPED", "operational_metadata": {
                    **action.operational_metadata, "customer_skipped_target": True,
                    "closed_unsent_at": datetime.now(UTC).isoformat(),
                },
            }),
            ("distribution_experiment", str(experiment.id), exp, {**exp, "status": "CANCELLED"}),
        ]
        if receipt:
            snapshot = store.get(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, key)
            if not snapshot or type(receipt).model_validate(snapshot) != receipt:
                raise ValueError("The delivery receipt changed.")
            changes.append((CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, key, snapshot, snapshot))
        if not store.replace_snapshots(changes):
            raise ValueError("The approval changed. Refresh its status.")
