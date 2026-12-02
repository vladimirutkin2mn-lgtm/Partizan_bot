"""Read-only activity projection; saved permissions never imply current activity."""

import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.autonomy_schemas import recorded_empty_portfolio_blockers
from app.runtime_store import RuntimeStateStore
from app.telegram_review_policy import telegram_review_policy

# Presentation freshness only. This does not expire a worker lease or schedule work.
RUN_DISPLAY_WINDOW = timedelta(minutes=30)
_DRAFT_BLOCKERS = {
    "A Partizan Distribution Identity is required": "Some planned actions had no eligible Telegram account.",
    "Telegram comment surface is not verified AVAILABLE": "Comments were unverified for some channel posts.",
}


def _telegram_draft_skip_message(row: dict, mandate: dict) -> str | None:
    if row.get("outcome") != "SKIPPED" or row.get("platform") not in {None, "TELEGRAM"}:
        return None
    # Older sweeps omitted platform on empty portfolios. Even the wording for
    # pending work mentioned Telegram on mandates that did not allow it.
    if row.get("platform") is None and not (
        mandate.get("id") and row.get("mandate_id") == mandate["id"]
        and mandate.get("version") and row.get("mandate_version") == mandate["version"]
        and row.get("product_id") == mandate.get("product_id")
        and mandate.get("allowed_platforms") == ["TELEGRAM"]
    ):
        return None
    summary = recorded_empty_portfolio_blockers(row.get("reasons"))
    if summary is None:
        return None
    message = "No Telegram opportunity qualified for a new draft in this check."
    # This summary counts plays across the whole portfolio. Only translate known
    # labels with the saved count format; never expose raw provider or operator text.
    for entry in summary.split("; "):
        match = re.fullmatch(r"(.+) \(([1-9][0-9]*)\)", entry)
        if match and match[1] in _DRAFT_BLOCKERS:
            message += " " + _DRAFT_BLOCKERS[match[1]]
    return message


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
                    and at
                    and at <= now
                    and (not last_search or at >= last_search)
                ):
                    skip_message = _telegram_draft_skip_message(row, mandate)
                    if row.get("platform") == "TELEGRAM" or skip_message:
                        candidates.append((at, str(row.get("id") or ""), row, skip_message))
        if not candidates:
            return CustomerTelegramExecutionView(
                state="NOT_RECORDED",
                reason_code="NO_EXECUTION_CHECK",
                message="No publishing check has been recorded since the last completed search."
                if last_search
                else "No publishing check is recorded yet.",
            )
        at, _, row, skip_message = max(candidates, key=lambda item: item[:2])
        outcome = row.get("outcome")
        reasons = row.get("reasons") or []
        state, code, message = "NOT_SENT", "NO_CONFIRMED_SEND", "No publication was confirmed by this check."
        if skip_message:
            code, message = "NO_ELIGIBLE_TELEGRAM_OPPORTUNITY", skip_message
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
