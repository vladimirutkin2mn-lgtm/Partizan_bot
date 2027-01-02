"""Read-only activity projection; saved permissions never imply current activity."""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.runtime_store import RuntimeStateStore
from app.telegram_message_precheck import NO_TELEGRAM_CONTEXT
from app.telegram_review_policy import telegram_review_policy

# Presentation freshness only. This does not expire a worker lease or schedule work.
RUN_DISPLAY_WINDOW = timedelta(minutes=30)

# A sweep with no available play has no platform on the decision. Only this
# exact Telegram-specific outcome can be attributed to the Telegram panel.
_PENDING_NO_OTHER_TARGET = (
    "An existing DRAFT/APPROVED experiment requires resolution for the "
    "available opportunities; no other eligible Telegram opportunity is available"
)
_GROUP_REVIEW_CHANGED = "The group or its pending review changed before preparation finished"


def _telegram_skip(row: dict) -> str | None:
    if row.get("outcome") != "SKIPPED":
        return None
    if row.get("platform") in (None, "TELEGRAM") and row.get("reasons") == [_PENDING_NO_OTHER_TARGET]:
        return "NO_OTHER_ELIGIBLE_TARGET"
    if row.get("platform") == "TELEGRAM" and row.get("reasons") == [_GROUP_REVIEW_CHANGED]:
        return "GROUP_REVIEW_CHANGED"
    if row.get("platform") == "TELEGRAM" and row.get("reasons") == [NO_TELEGRAM_CONTEXT]:
        return "NO_READABLE_CONTEXT"
    if row.get("platform") == "TELEGRAM" and (row.get("reasons") or [])[:1] == ["TELEGRAM_DRAFT_CAPACITY"]:
        return "TELEGRAM_DRAFT_CAPACITY"
    return None


def timestamp(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (TypeError, ValueError):
        return None


class CustomerTelegramExecutionView(BaseModel):
    state: Literal["PUBLISHED", "BLOCKED", "FAILED", "WAITING_APPROVAL", "NOT_SENT", "NOT_RECORDED"]
    reason_code: str
    message: str
    recorded_at: datetime | None = None


class CustomerTelegramPublishingView(BaseModel):
    state: Literal[
        "WAITING_LIMIT", "READY_FOR_CHECK", "REVIEW_REQUIRED", "PAUSED", "OFF", "SETUP_REQUIRED", "UNKNOWN",
    ]
    message: str
    max_publishes_per_day: int | None = None
    confirmed_publishes_in_window: int | None = None
    next_allowed_at: datetime | None = None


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
    execution: CustomerTelegramExecutionView | None = None
    publishing: CustomerTelegramPublishingView | None = None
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
        view.execution = self._execution(product_id, current, view.last_success_at, mandate)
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
        view.publishing = self._publishing(project_id, project, authorization, mandate, view, current)
        return view

    def _publishing(self, project_id, project, authorization, mandate, view, now):
        def status(state, message, **fields):
            return CustomerTelegramPublishingView(state=state, message=message, **fields)

        if view.channel_mode in {"OFF", "RESEARCH_ONLY"}:
            return status("OFF", "Automatic publication is not enabled for this channel.")
        if mandate.get("status") == "PAUSED" or view.publication_permission == "PAUSED":
            return status("PAUSED", "Automatic publication is paused.")
        publishers = project.get("channel_publisher_modes") or {}
        publishers = publishers if isinstance(publishers, dict) else {}
        if (view.publication_permission != "ENABLED" or view.connection_state != "CONNECTED"
                or publishers.get("TELEGRAM") != "CLIENT_OWNED"
                or mandate.get("status") != "ACTIVE"
                or "TELEGRAM" not in (mandate.get("allowed_platforms") or [])):
            return status(
                "SETUP_REQUIRED", "Review the Telegram connection and publishing settings in Channels.")
        maximum = authorization.get("max_publishes_per_day", 1)
        if telegram_review_policy(project) == "REQUIRE_APPROVAL":
            return status(
                "REVIEW_REQUIRED",
                "Each Telegram message requires your approval. "
                "Open Review queue for drafts that need a decision.",
            )
        if not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 1:
            return status("UNKNOWN", "The saved publishing limit could not be read. Check Telegram settings.")
        guard = self._store.get("customer_telegram_publish_guard", str(project_id)) or {}
        history = guard.get("history")
        if not isinstance(history, list):
            return status("UNKNOWN",
                          "Publishing-limit history is unavailable. A new execution check is needed.",
                          max_publishes_per_day=maximum)
        if any(timestamp(row.get("published_at")) and timestamp(row.get("published_at")) > now
               for row in history if isinstance(row, dict)):
            return status("UNKNOWN", "Publishing-limit history needs a new check.",
                          max_publishes_per_day=maximum)
        recent = sorted(at for row in history if isinstance(row, dict)
                        and (at := timestamp(row.get("published_at")))
                        and now - timedelta(hours=24) <= at <= now)
        if len(recent) >= maximum:
            # Same rolling window as the governance gate. This is saved-limit
            # evidence, not a new worker check, reservation or promised send time.
            return status("WAITING_LIMIT", "Waiting for the rolling 24-hour publication limit.",
                          max_publishes_per_day=maximum, confirmed_publishes_in_window=len(recent),
                          next_allowed_at=recent[len(recent) - maximum] + timedelta(hours=24, microseconds=1))
        return status("READY_FOR_CHECK",
                      "The saved limit allows another check. Normal execution checks still apply.",
                      max_publishes_per_day=maximum, confirmed_publishes_in_window=len(recent))

    def _execution(self, product_id, now, last_search, mandate) -> CustomerTelegramExecutionView:
        # This is the latest recorded worker check after discovery, not proof that
        # discovery itself published, and not a fresh publishing permission check.
        candidates = []
        if product_id:
            for row in self._store.list_namespace("autonomous_growth_decision"):
                at = timestamp(row.get("recorded_at"))
                if (
                    str(row.get("product_id")) == str(product_id)
                    and (
                        row.get("platform") == "TELEGRAM"
                        or (
                            _telegram_skip(row)
                            and "TELEGRAM" in (mandate.get("allowed_platforms") or [])
                            and mandate.get("id") and mandate.get("version")
                            and str(row.get("mandate_id")) == str(mandate.get("id"))
                            and row.get("mandate_version") == mandate.get("version")
                        )
                    )
                    and at
                    and at <= now
                    and (not last_search or at >= last_search)
                ):
                    candidates.append((at, str(row.get("id") or ""), row))
        if not candidates:
            return CustomerTelegramExecutionView(
                state="NOT_RECORDED",
                reason_code="NO_EXECUTION_CHECK",
                message="No publishing check has been recorded since the last completed search."
                if last_search
                else "No publishing check is recorded yet.",
            )
        at, _, row = max(candidates, key=lambda item: item[:2])
        outcome = row.get("outcome")
        reasons = row.get("reasons") or []
        state, code, message = "NOT_SENT", "NO_CONFIRMED_SEND", "No publication was confirmed by this check."
        if skip := _telegram_skip(row):
            code = skip
            message = {
                "NO_OTHER_ELIGIBLE_TARGET": (
                    "An earlier action was still pending. No other Telegram target qualified for a new draft."
                ),
                "GROUP_REVIEW_CHANGED": (
                    "The group or its review changed during preparation. No new draft was saved."
                ),
                "NO_READABLE_CONTEXT": (
                    "The latest message had no usable text or photo. No draft was created for it."
                ),
                "TELEGRAM_DRAFT_CAPACITY": (
                    "No free publication slot was confirmed. No new Telegram draft was generated."
                ),
            }[skip]
        elif outcome == "BLOCKED":
            state, code, message = (
                "BLOCKED",
                "EXECUTION_BLOCKED",
                "Automatic publication was blocked by an execution check.",
            )
            if any(str(r).startswith("Maximum concurrent RUNNING") for r in reasons):
                code = "CONCURRENT_EXECUTION_LIMIT"
                message = (
                    "Automatic publication is waiting: the limit for simultaneous executions is reached."
                )
            elif any("Mandate changed" in str(r) for r in reasons):
                code, message = (
                    "POLICY_CHANGED",
                    "Publishing settings changed during the check; a new check is needed.",
                )
        elif outcome in {"FAILED", "ERROR"}:
            state, code, message = (
                "FAILED",
                "EXECUTION_FAILED",
                "The last publishing check failed. No successful publication is inferred.",
            )
        elif outcome == "WAITING_APPROVAL":
            state, code, message = (
                "WAITING_APPROVAL",
                "REVIEW_REQUIRED",
                "This check recorded that a prepared action needed approval. "
                "See Review queue for current drafts.",
            )
        elif outcome == "EXECUTED" and self._confirmed_execution(row, product_id, now):
            state, code, message = (
                "PUBLISHED",
                "CONFIRMED_PUBLICATION",
                "A Telegram publication was confirmed. Open Results for the saved message.",
            )
        return CustomerTelegramExecutionView(state=state, reason_code=code, message=message, recorded_at=at)

    def _confirmed_execution(self, row, product_id, now):
        experiment = self._store.get("distribution_experiment", str(row.get("experiment_id"))) or {}
        action_id = str(row.get("action_id"))
        action = self._store.get("distribution_action", action_id) or {}
        receipt = self._store.get("customer_telegram_publish_receipt", action_id) or {}
        at = timestamp(receipt.get("published_at"))
        return (
            str(experiment.get("product_id")) == str(product_id)
            and str(experiment.get("id")) == str(row.get("experiment_id"))
            and str(experiment.get("action_id")) == action_id
            and str(action.get("experiment_id")) == str(experiment.get("id"))
            and str(action.get("id")) == action_id
            and action.get("status") == "EXECUTED"
            and action.get("platform") == "TELEGRAM"
            and str(receipt.get("action_id")) == action_id
            and receipt.get("outcome") == "EXECUTED"
            and at is not None
            and at <= now
        )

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
