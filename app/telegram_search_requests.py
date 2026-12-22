"""One owner-requested discovery per product, consumed by the recurring worker only."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.autonomy_schemas import GrowthMandateView
from app.customer_live_opportunities import CUSTOMER_PROJECT_NAMESPACE
from app.customer_telegram_activity import timestamp
from app.database_advisory_lock import runtime_advisory_lock
from app.runtime_store import RuntimeStateStore
from app.telegram_native_flood_wait import research_flood_wait_until

REFRESH_NAMESPACE = "autonomous_opportunity_refresh"
REQUEST_NAMESPACE = "telegram_search_request"
RECEIPT_NAMESPACE = "telegram_search_request_receipt"
SEARCH_LOCK = "telegram_search_lock"
REQUEST_LIFETIME = timedelta(minutes=30)
REQUEST_INTERVAL = timedelta(minutes=15)

Reason = Literal[
    "PAUSED", "INACTIVE", "SETUP_REQUIRED", "SEARCH_IN_PROGRESS", "RETRY", "FLOOD_WAIT", "COOLDOWN",
]


class ManualSearchView(BaseModel):
    state: Literal["IDLE", "QUEUED", "RUNNING", "COMPLETED", "FAILED", "CANCELLED", "EXPIRED"] = "IDLE"
    request_id: UUID | None = None
    requested_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    can_request: bool = False
    reason: Reason | None = None
    retry_at: datetime | None = None
    joins_allowed: bool = False


@dataclass(frozen=True)
class _Scope:
    product: str
    binding: dict
    joins_allowed: bool
    blocked: Reason | None = None


class TelegramSearchRequests:
    def __init__(self, store: RuntimeStateStore):
        self.store = store

    def discovery_allowed(self, project_id: UUID, product_id: UUID, *, now: datetime) -> bool:
        """Recheck search permissions without consuming or scheduling a manual request."""
        scope = self._scope(project_id, now)
        return not scope.blocked and scope.product == str(product_id)

    def _scope(self, project_id: UUID, now: datetime) -> _Scope:
        project = self.store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) or {}
        try:
            key = str(UUID(str(project.get("product_id"))))
        except ValueError:
            return _Scope("", {}, False, "SETUP_REQUIRED")
        if (
            project.get("deleted_at") or project.get("archived_at")
            or project.get("status") in {"ARCHIVED", "DELETED"}
            or (project.get("channel_preferences") or {}).get("TELEGRAM") != "AUTO"
        ):
            return _Scope(key, {}, False, "INACTIVE")
        if any(
            not other.get("deleted_at") and str(other.get("id")) != str(project_id)
            for other in self.store.list_namespace(CUSTOMER_PROJECT_NAMESPACE, match={"product_id": key})
        ):
            return _Scope(key, {}, False, "SETUP_REQUIRED")
        mandate = self.store.get("growth_mandate", key) or {}
        grant = self.store.get("customer_telegram_automation_authorization", str(project_id)) or {}
        if (
            project.get("autopilot_pause_reason") or project.get("status") == "PAUSED"
            or mandate.get("status") == "PAUSED" or grant.get("status") == "PAUSED" or grant.get("paused_at")
        ):
            return _Scope(key, {}, False, "PAUSED")
        try:
            active = GrowthMandateView.model_validate(mandate)
        except ValueError:
            return _Scope(key, {}, False, "SETUP_REQUIRED")
        start, end = timestamp(active.effective_from), timestamp(active.effective_until)
        if (
            str(active.product_id) != key or active.status != "ACTIVE"
            or "TELEGRAM" not in active.allowed_platforms
            or (start and now < start) or (end and now >= end)
            or grant.get("status") == "REVOKED" or grant.get("revoked_at")
        ):
            return _Scope(key, {}, False, "INACTIVE")
        client = (project.get("channel_publisher_modes") or {}).get("TELEGRAM") == "CLIENT_OWNED"
        connection = self.store.get("customer_telegram_connection", str(project_id)) or {}
        if client and connection.get("status") != "ACTIVE":
            return _Scope(key, {}, False, "SETUP_REQUIRED")
        joins = (
            client and grant.get("status") == "ENABLED" and grant.get("allow_community_joins") is True
            and active.autonomous_prepare
            and bool({"COMMENT", "STANDALONE_POST"}.intersection(active.allowed_actions))
        )
        # Bind the short-lived intent to the same project, mandate and permissions.
        # Keep credentials and account identifiers out of the public response.
        binding = {
            "project_id": str(project_id), "owner": project.get("customer_account_id"),
            "access_recovered_at": project.get("access_recovered_at"),
            "mandate": str(active.id), "version": active.version, "joins": joins,
            "connected_at": connection.get("connected_at"), "authorized_at": grant.get("authorized_at"),
        }
        return _Scope(key, binding, joins)

    def _view(self, scope: _Scope, row: dict | None, now: datetime) -> ManualSearchView:
        if scope.blocked:
            return ManualSearchView(reason=scope.blocked)
        row = row or {}
        # An owner or permission change hides the old request. Product-level
        # limits still apply after a pause, reconnection or mandate revision.
        visible = row if row.get("binding") == scope.binding else {}
        result = ManualSearchView.model_validate({**visible, "joins_allowed": scope.joins_allowed})
        if result.state in {"QUEUED", "RUNNING"}:
            since = result.started_at or result.requested_at
            if since and now < since + REQUEST_LIFETIME:
                result.reason = "SEARCH_IN_PROGRESS"
                return result
            result.state = "EXPIRED"
        last = self.store.get(REFRESH_NAMESPACE, scope.product) or {}
        due = timestamp(last.get("next_attempt_at"))
        waits = []
        retry = timestamp(row.get("retry_at"))
        if retry and retry > now:
            waits.append((retry, "RETRY" if row.get("retry_source") else "COOLDOWN"))
        if due and due > now and (
            last.get("status") != "REFRESHED"
            or last.get("next_attempt_reason") not in (None, "NORMAL_DISCOVERY_INTERVAL")
        ):
            waits.append((due, "RETRY"))
        if wait := research_flood_wait_until(self.store, now=now, clear_expired=False):
            waits.append((wait, "FLOOD_WAIT"))
        if waits:
            result.retry_at, result.reason = max(waits, key=lambda item: item[0])
        else:
            result.can_request, result.retry_at = True, None
        return result

    def view(self, project_id: UUID, *, now: datetime | None = None) -> ManualSearchView:
        now = now or datetime.now(UTC)
        scope = self._scope(project_id, now)
        return self._view(scope, self.store.get(REQUEST_NAMESPACE, scope.product), now)

    def enqueue(self, project_id: UUID, request_id: UUID) -> ManualSearchView:
        """Record intent only. A retry or a second tab must not create a second run."""
        now = datetime.now(UTC)
        scope = self._scope(project_id, now)
        if scope.blocked:
            return ManualSearchView(reason=scope.blocked)
        key = scope.product
        with runtime_advisory_lock(self.store, SEARCH_LOCK, key) as acquired:
            row = self.store.get(REQUEST_NAMESPACE, key)
            view = self._view(scope, row, now)
            if not view.can_request:
                return view
            if not acquired:
                return view.model_copy(update={"can_request": False, "reason": "SEARCH_IN_PROGRESS"})
            new = {
                "binding": scope.binding, "state": "QUEUED",
                "request_id": str(request_id), "requested_at": now.isoformat(),
            }
            if not self.store.replace_snapshots([
                (REQUEST_NAMESPACE, key, row, new),
                (RECEIPT_NAMESPACE, f"{project_id}:{request_id}", None, {"requested_at": now.isoformat()}),
            ]):
                return self.view(project_id)
            return self._view(scope, new, now)

    def _still_owned(self, binding: dict) -> bool:
        # The worker must not retain a session or token from the original POST.
        from app.customer_account import CUSTOMER_ACCOUNT_NAMESPACE, CustomerAccountService
        from app.customer_funnel import CustomerProjectAccessError, CustomerProjectNotFoundError

        try:
            owner, project = UUID(binding["owner"]), UUID(binding["project_id"])
            account = self.store.get(CUSTOMER_ACCOUNT_NAMESPACE, str(owner))
            if (
                not account or account.get("deleted_at")
                or str(project) not in (account.get("project_ids") or [])
            ):
                return False
            CustomerAccountService(self.store).read_owned_project(account_id=owner, project_id=project)
        except (ValueError, TypeError, CustomerProjectNotFoundError, CustomerProjectAccessError):
            return False
        return True

    def claim(self, candidate: GrowthMandateView, now: datetime) -> dict | None:
        """Only under SEARCH_LOCK. A worker restart never replays an interrupted search."""
        key = str(candidate.product_id)
        row = self.store.get(REQUEST_NAMESPACE, key)
        if not row or row.get("state") not in {"QUEUED", "RUNNING"}:
            return None
        binding = row["binding"]
        scope = self._scope(UUID(binding["project_id"]), now)
        state = "CANCELLED"
        if row["state"] == "RUNNING":
            state = "FAILED"
        elif scope.product == key and scope.binding == binding and (
            str(candidate.id), candidate.version
        ) == (binding["mandate"], binding["version"]):
            view = self._view(scope, row, now)
            if view.state == "EXPIRED":
                state = "EXPIRED"
            elif self._still_owned(binding) and self._view(scope, {}, now).can_request:
                started = {**row, "state": "RUNNING", "started_at": now.isoformat()}
                return started if self.store.compare_and_swap(REQUEST_NAMESPACE, key, row, started) else None
        self.finish(key, row, state, now)
        return None

    def finish(self, key, request, state, now, *, refresh=None, previous=None, source_retry_at=None):
        final = {**request, "state": state, "completed_at": now.isoformat()}
        if state in {"COMPLETED", "FAILED"}:
            final["retry_at"] = max(now + REQUEST_INTERVAL, source_retry_at or now).isoformat()
            final["retry_source"] = state == "FAILED" or bool(
                source_retry_at and source_retry_at > now + REQUEST_INTERVAL
            )
        changes = [(REQUEST_NAMESPACE, key, request, final)]
        if refresh is not None:
            changes.append((REFRESH_NAMESPACE, key, previous, refresh))
        if not self.store.replace_snapshots(changes):
            raise RuntimeError("Search state changed during refresh")
