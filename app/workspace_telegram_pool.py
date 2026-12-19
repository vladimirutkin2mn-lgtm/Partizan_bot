"""Individual Telegram intake for an explicitly granted workspace principal."""

from __future__ import annotations

import hmac
from datetime import datetime, timedelta
from math import ceil
from uuid import UUID

from app.account_pool_login import PoolLoginError, PoolLoginService
from app.account_pool_store import PoolConfigurationError, PoolError, PoolStore
from app.account_pool_telegram import TelegramApplication, TelegramLoginProvider
from app.config import Settings
from app.runtime_store import RuntimeStateStore

WORKSPACE_IMPORT_NAMESPACE = "workspace_telegram_pool_imports"
_MAX_ACCOUNTS = 5
_MAX_DAILY_IMPORTS = 3


def _check_quota(entries: list[dict], now: datetime) -> None:
    if len(entries) >= _MAX_ACCOUNTS:
        raise PoolLoginError("POOL_LIMIT_REACHED")
    renewals = [datetime.fromisoformat(item["created_at"]) + timedelta(days=1) for item in entries]
    waiting = [time for time in renewals if time > now]
    if len(waiting) >= _MAX_DAILY_IMPORTS:
        raise PoolLoginError("RATE_LIMITED", ceil((min(waiting) - now).total_seconds()))


class WorkspaceTelegramPool:
    """The routes check the grant. Every lookup here also checks intake ownership."""

    def __init__(
        self, store: RuntimeStateStore, settings: Settings, owner_id: UUID, project_id: UUID,
        application: TelegramApplication, provider: TelegramLoginProvider,
    ) -> None:
        if application.roles != {"PUBLISH"}:
            raise PoolConfigurationError("application_invalid")
        self._runtime = store
        self._scope = f"{owner_id}:{project_id}"
        self._app = application
        self._pool = PoolStore(store, settings)
        self._pool.validate_configuration()
        self._login = PoolLoginService(self._pool, provider, {application.name: application})

    def _claim(self, phone: str, idempotency_key: str) -> str:
        # A concurrent first import can establish the encryption sentinel or
        # change the owner's quota. Recalculate once before reporting conflict.
        for _ in range(2):
            try:
                receipt, changes = self._pool.prepare_workspace_publish(
                    phone, self._app.name, self._app.revision, self._scope, idempotency_key,
                )
            except PoolError as exc:
                if exc.code in {"invalid_phone", "invalid_idempotency_key"}:
                    raise PoolLoginError(exc.code.upper()) from None
                raise
            old = self._runtime.get(WORKSPACE_IMPORT_NAMESPACE, self._scope)
            entries = old["entries"] if old else []
            for entry in entries:
                if hmac.compare_digest(entry["key"], receipt["key"]):
                    if not hmac.compare_digest(entry["intent"], receipt["intent"]):
                        raise PoolLoginError("IDEMPOTENCY_CONFLICT")
                    return entry["id"]
            _check_quota(entries, datetime.fromisoformat(receipt["created_at"]))
            # A single CAS creates the private index, intake, fresh phone index
            # and encrypted phone. No write survives a conflict on any of them.
            new = {"entries": [*entries, receipt]}
            changes.append((WORKSPACE_IMPORT_NAMESPACE, self._scope, old, new))
            if self._runtime.replace_snapshots(changes):
                return receipt["id"]
        raise PoolLoginError("PHONE_UNAVAILABLE")

    def _entries(self) -> list[dict]:
        record = self._runtime.get(WORKSPACE_IMPORT_NAMESPACE, self._scope)
        return record["entries"] if record else []

    def _matches_application(self, row: dict) -> bool:
        return (
            row.get("role") == "PUBLISH"
            and row.get("application") == row.get("application_id") == self._app.name
            and row.get("application_revision") == self._app.revision
        )

    def _bound_intake(self, key: str) -> dict | None:
        row = self._pool.get_intake(key)
        if (
            not row or row.get("id") != key or row.get("workspace_scope") != self._scope
            or row.get("platform") != "TELEGRAM" or not self._matches_application(row)
        ):
            return None
        return row

    def _owned(self, intake_id: UUID | str) -> dict:
        key = str(intake_id)
        if any(item["id"] == key for item in self._entries()):
            row = self._bound_intake(key)
            if row is not None:
                return row
        raise PoolLoginError("NOT_FOUND")

    def _view(self, row: dict) -> dict:
        view = {name: row.get(name) for name in (
            "id", "revision", "status", "phone_mask", "expires_at", "retry_after", "error_code",
        )}
        view.update(attempt_id=None, account_status=None, session_status=None, username=None)
        if row["status"] in {"CODE_REQUIRED", "PASSWORD_REQUIRED"}:
            view["attempt_id"] = row.get("attempt_id")
        if row["status"] == "AUTHORIZED":
            account = self._pool.get_account(row["account_id"])
            session = self._pool.get_session(row["session_id"])
            if (
                not account or not session or not self._matches_application(session)
                or session["intake_id"] != row["id"]
                or session["account_id"] != row["account_id"] or account["id"] != row["account_id"]
                or account["phone_ref"] != row["phone_ref"] or account["ownership"] != "PARTIZAN"
                or account["session_ids"].get("PUBLISH") != session["id"]
                or session["id"] != row["session_id"]
                or account["native_id"] != row["native_id"] or session["native_id"] != row["native_id"]
            ):
                raise PoolLoginError("STATE_UNAVAILABLE")
            view.update(
                username=account["username"], account_status=account["status"],
                session_status=session["status"],
            )
        return view

    def list_accounts(self) -> list[dict]:
        result = []
        for item in reversed(self._entries()):
            # Rotating a Telegram application does not transfer its logins.
            row = self._bound_intake(item["id"])
            if row is not None:
                result.append(self._view(row))
        return result

    async def add(self, phone: str, idempotency_key: str) -> dict:
        intake_id = self._claim(phone, idempotency_key)
        row = self._owned(intake_id)
        if row["revision"] == 0:
            # Resuming an interrupted import can start only the very first
            # attempt. A replay after any login step never resends a code.
            await self._login.start(intake_id, 0, idempotency_key)
            row = self._owned(intake_id)
        return self._view(row)

    async def start(self, intake_id: UUID, expected_revision: int, idempotency_key: str) -> dict:
        row = self._owned(intake_id)
        try:
            await self._login.start(row["id"], expected_revision, idempotency_key)
        except PoolLoginError as exc:
            # P3 first expires the old challenge locally, before any network call.
            # Only this explicit retry can continue past that one exact transition.
            if exc.code != "CODE_EXPIRED":
                raise
            expired = self._owned(intake_id)
            if expired["status"] != "EXPIRED" or expired["revision"] != expected_revision + 1:
                raise
            await self._login.start(row["id"], expired["revision"], idempotency_key)
        return self._view(self._owned(intake_id))

    async def verify_code(
        self, intake_id: UUID, attempt_id: UUID, expected_revision: int, code: str,
    ) -> dict:
        row = self._owned(intake_id)
        await self._login.verify_code(row["id"], attempt_id, expected_revision, code)
        return self._view(self._owned(intake_id))

    async def verify_password(
        self, intake_id: UUID, attempt_id: UUID, expected_revision: int, password: str,
    ) -> dict:
        row = self._owned(intake_id)
        await self._login.verify_password(row["id"], attempt_id, expected_revision, password)
        return self._view(self._owned(intake_id))
