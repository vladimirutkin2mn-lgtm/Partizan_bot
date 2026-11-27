"""Read-only activity projection; saved permissions never imply current activity."""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.runtime_store import RuntimeStateStore

# Presentation freshness only. This does not expire a worker lease or schedule work.
RUN_DISPLAY_WINDOW = timedelta(minutes=30)


def timestamp(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (TypeError, ValueError):
        return None


class CustomerTelegramActivityView(BaseModel):
    state: Literal[
        "SCHEDULED", "SEARCHING", "PAUSED", "ACTION_REQUIRED", "DELAYED",
        "RETRY_SCHEDULED", "NOT_SCHEDULED", "OFF", "RESEARCH_ONLY",
    ]
    last_success_at: datetime | None = None
    last_attempt_at: datetime | None = None
    attempt_state: Literal["COMPLETED", "FAILED", "SEARCHING", "UNCONFIRMED"] = "UNCONFIRMED"
    started_at: datetime | None = None
    next_at: datetime | None = None
    overdue_at: datetime | None = None
    last_publication_at: datetime | None = None
    channel_mode: Literal["AUTO", "OFF", "RESEARCH_ONLY"] = "RESEARCH_ONLY"
    connection_state: Literal["CONNECTED", "NOT_CONNECTED"] = "NOT_CONNECTED"
    publication_permission: Literal["ENABLED", "PAUSED", "REVOKED", "NOT_CONFIGURED"] = "NOT_CONFIGURED"
    as_of: datetime


class CustomerTelegramActivityService:
    def __init__(self, store: RuntimeStateStore):
        self._store = store

    def for_project(
        self, project_id: UUID, project: dict, product_id: UUID | None,
        refresh: dict, snapshot: dict | None, *, now: datetime,
    ) -> CustomerTelegramActivityView:
        current = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)

        def past(value):
            parsed = timestamp(value)
            return parsed if parsed is not None and parsed <= current else None

        preferences = project.get("channel_preferences") or {}
        mode = (
            preferences.get("TELEGRAM", "RESEARCH_ONLY")
            if isinstance(preferences, dict) else "RESEARCH_ONLY"
        )
        if mode not in {"AUTO", "OFF", "RESEARCH_ONLY"}:
            mode = "RESEARCH_ONLY"
        # Same saved namespaces and ACTIVE connection predicate as the publisher.
        # Do not decrypt credentials, contact Telegram or run readiness mutations.
        connection = self._store.get("customer_telegram_connection", str(project_id)) or {}
        authorization = self._store.get("customer_telegram_automation_authorization", str(project_id)) or {}
        permission = authorization.get("status", "NOT_CONFIGURED")
        if permission not in {"ENABLED", "PAUSED", "REVOKED"}:
            permission = "NOT_CONFIGURED"
        mandate = self._store.get("growth_mandate", str(product_id)) if product_id else None
        mandate = mandate or {}
        snapshot = snapshot or {}
        started = past(snapshot.get("started_at"))
        terminal = past(refresh.get("updated_at"))
        terminal_status = refresh.get("status") in {"REFRESHED", "FAILED"}
        unconfirmed_partial = bool(
            started and not snapshot.get("complete")
            and not (terminal_status and terminal and terminal >= started)
        )
        fresh_partial = bool(unconfirmed_partial and current - started <= RUN_DISPLAY_WINDOW)
        last_attempt = max(filter(None, [started, past(refresh.get("attempted_at"))]), default=None)
        attempt_state = "SEARCHING" if fresh_partial else (
            "FAILED" if refresh.get("status") == "FAILED" and terminal
            and (not started or terminal >= started) else
            "COMPLETED" if refresh.get("status") == "REFRESHED" and terminal
            and (not started or terminal >= started) else "UNCONFIRMED"
        )
        view = CustomerTelegramActivityView(
            state="NOT_SCHEDULED", last_success_at=past(refresh.get("last_success_at")),
            last_attempt_at=last_attempt, attempt_state=attempt_state,
            started_at=started if fresh_partial else None,
            last_publication_at=self._last_publication(product_id, current),
            channel_mode=mode,
            connection_state="CONNECTED" if connection.get("status") == "ACTIVE" else "NOT_CONNECTED",
            publication_permission=permission, as_of=current,
        )
        if mandate.get("status") == "PAUSED":
            view.state = "PAUSED"
        elif mode == "OFF":
            view.state = "OFF"
        elif mode == "RESEARCH_ONLY":
            view.state = "RESEARCH_ONLY"
        elif mandate.get("status") != "ACTIVE" or "TELEGRAM" not in (mandate.get("allowed_platforms") or []):
            view.state = "NOT_SCHEDULED"
        else:
            # Mirror the refresh worker's eligibility. Connection/permission can
            # block publishing while public-source research remains eligible.
            planned = timestamp(refresh.get("next_attempt_at"))
            if fresh_partial:
                view.state = "SEARCHING"
            elif unconfirmed_partial:
                view.state = "DELAYED"
                view.overdue_at = started
            elif planned and planned > current:
                view.next_at = planned
                view.state = "RETRY_SCHEDULED" if refresh.get("status") == "FAILED" else "SCHEDULED"
            elif planned or (started and not snapshot.get("complete") and attempt_state == "UNCONFIRMED"):
                view.state = "DELAYED"
                view.overdue_at = planned if planned and planned <= current else started
            publishers = project.get("channel_publisher_modes") or {}
            if (isinstance(publishers, dict) and publishers.get("TELEGRAM") == "CLIENT_OWNED"
                    and view.connection_state == "NOT_CONNECTED"):
                view.state = "ACTION_REQUIRED"
        return view

    def _last_publication(self, product_id: UUID | None, now: datetime) -> datetime | None:
        if product_id is None:
            return None
        # Old actions may lack product_id. Join them through saved experiments;
        # do not depend on a currently retained play or on a 24-hour guard cache.
        action_ids = {
            str(row.get("action_id"))
            for row in self._store.list_namespace("distribution_experiment")
            if str(row.get("product_id")) == str(product_id) and row.get("action_id")
        }
        action_ids.update(
            str(row.get("id")) for row in self._store.list_namespace("distribution_action")
            if str(row.get("product_id")) == str(product_id) and row.get("id")
        )
        confirmed = []
        for action_id in action_ids:
            receipt = self._store.get("customer_telegram_publish_receipt", action_id) or {}
            published = timestamp(receipt.get("published_at"))
            if receipt.get("outcome") == "EXECUTED" and published and published <= now:
                confirmed.append(published)
        return max(confirmed, default=None)
