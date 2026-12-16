"""Operator-mediated, isolated account-pool login.

Only one explicit provider login/check step is performed per successful
reservation. Existing customer/managed identity metadata is consulted only
to reject legacy collisions; their credentials and assignments are not used
or changed. Codes and passwords live only in the call.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from app.account_pool_store import PoolError, PoolStore
from app.account_pool_telegram import (
    AuthorizedSession,
    LoginChallenge,
    PasswordRequired,
    TelegramApplication,
    TelegramLoginError,
    TelegramLoginProvider,
    VerifiedIdentity,
)

ATTEMPT_TTL = timedelta(minutes=10)
RESEND_COOLDOWN = timedelta(minutes=1)
START_WINDOW = timedelta(hours=1)
MAX_STARTS_PER_WINDOW = 3
MAX_CODE_TRIES = 3
MAX_PASSWORD_TRIES = 3
CHECK_COOLDOWN = timedelta(minutes=1)
PROVIDER_TIMEOUT_SECONDS = 30
_CHECK_LEASE = timedelta(minutes=2)

_ACTIVE_ATTEMPTS = frozenset({"STARTING", "CODE_REQUIRED", "VERIFYING_CODE",
                              "PASSWORD_REQUIRED", "VERIFYING_PASSWORD"})
_STARTABLE = frozenset({"PENDING", "RETRY_REQUIRED", "EXPIRED"})
_PROVIDER_CODES = frozenset({
    "FLOOD_WAIT", "CODE_INVALID", "CODE_EXPIRED", "PASSWORD_INVALID",
    "APPLICATION_INVALID", "PHONE_INVALID", "PHONE_BLOCKED", "SESSION_REVOKED",
    "IDENTITY_MISMATCH", "PHONE_MISMATCH", "PROVIDER_UNAVAILABLE",
})
_STORE_CODES = frozenset({
    "identity_conflict", "legacy_identity", "role_conflict", "stale_revision",
    "not_found", "configuration_required", "secret_unavailable",
    "configuration_error", "invalid_secret", "encryption_required", "encryption_invalid",
    "invalid_id", "application_conflict", "pool_inconsistent", "phone_login_in_progress",
    "phone_login_blocked",
})
_IDENTITY_CODES = frozenset({"identity_conflict", "legacy_identity", "role_conflict"})
_IDEMPOTENCY = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


class PoolLoginError(RuntimeError):
    """An intentionally sanitized workflow error; never includes provider payloads."""

    def __init__(self, code: str, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class _Failure:
    code: str
    retry_after: int | None = None


def _at(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _when(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _seconds(until: datetime, now: datetime) -> int:
    return max(1, int((until - now).total_seconds()) + 1)


def _provider_failure(exc: Exception) -> _Failure:
    # Provider exception strings may include a phone or even credentials.
    if isinstance(exc, TelegramLoginError) and exc.code in _PROVIDER_CODES:
        delay = exc.retry_after
        if type(delay) is not int or delay < 1:
            delay = None
        # Never shorten a provider flood-wait; guard datetime arithmetic below.
        if delay is not None:
            delay = min(delay, 2_147_483_647)
        return _Failure(exc.code, delay)
    return _Failure("PROVIDER_UNAVAILABLE")


def _store_failure(exc: PoolError) -> PoolLoginError:
    code = getattr(exc, "code", "")
    return PoolLoginError(code.upper() if code in _STORE_CODES else "STATE_UNAVAILABLE")


def _revision(row: dict, expected: int) -> None:
    if type(expected) is not int or expected < 0:
        raise PoolLoginError("INVALID_REVISION")
    if row.get("revision") != expected:
        raise PoolLoginError("STALE_REVISION")


def _counter(row: dict, name: str) -> int:
    value = row.get(name, 0)
    if type(value) is not int or value < 0:
        raise PoolLoginError("STATE_UNAVAILABLE")
    return value


def _text(value: Any, *, max_length: int = 131072) -> bool:
    return isinstance(value, str) and bool(value) and len(value) <= max_length


def _identity_valid(result: AuthorizedSession | VerifiedIdentity) -> bool:
    return (
        type(result.native_account_id) is int
        and 0 < result.native_account_id < 2**63
        and (
            result.username is None
            or isinstance(result.username, str) and len(result.username) <= 64
            and re.fullmatch(r"[A-Za-z0-9_]+", result.username) is not None
        )
    )


class PoolLoginService:
    def __init__(
        self,
        store: PoolStore,
        provider: TelegramLoginProvider,
        applications: Mapping[str, TelegramApplication],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        provider_timeout: float = PROVIDER_TIMEOUT_SECONDS,
    ) -> None:
        self.store = store
        self.provider = provider
        self.applications = dict(applications)
        self.clock = clock
        if not 0 < provider_timeout <= PROVIDER_TIMEOUT_SECONDS:
            raise ValueError("Login provider timeout out of range")
        self.provider_timeout = provider_timeout

    def _now(self) -> datetime:
        return self.clock().astimezone(UTC)

    def _intake(self, account_id: UUID | str) -> dict:
        result = self.store.get_intake(str(account_id))
        if result is None:
            raise PoolLoginError("NOT_FOUND")
        return result

    def _session(self, session_id: UUID | str) -> dict:
        result = self.store.get_session(str(session_id))
        if result is None:
            raise PoolLoginError("NOT_FOUND")
        return result

    def _application(self, row: dict) -> TelegramApplication:
        name = row.get("application_id")
        app = self.applications.get(name) if isinstance(name, str) else None
        if app is None or app.name != name or row.get("role") not in app.roles:
            raise PoolLoginError("APPLICATION_INVALID")
        if row.get("application_revision") != app.revision:
            raise PoolLoginError("APPLICATION_CHANGED")
        return app

    def _secret(self, reference: object) -> str:
        if not isinstance(reference, str) or not reference:
            raise PoolLoginError("SECRET_UNAVAILABLE")
        try:
            value = self.store.read_secret(reference)
        except PoolError as exc:
            raise _store_failure(exc) from None
        if not _text(value):
            raise PoolLoginError("SECRET_UNAVAILABLE")
        return value

    def _change(self, row: dict, updates: dict, **secrets) -> dict:
        try:
            return self.store.transition_intake(
                row, {**updates, "updated_at": _when(self._now())}, **secrets,
            )
        except PoolError as exc:
            raise _store_failure(exc) from None

    def _session_change(self, row: dict, updates: dict, **secrets) -> dict:
        try:
            return self.store.transition_session(row, updates, **secrets)
        except PoolError as exc:
            raise _store_failure(exc) from None

    def _view(self, row: dict) -> dict:
        return self.store.intake_view(row)

    def _expiry(self, row: dict, now: datetime) -> None:
        if row.get("status") not in _ACTIVE_ATTEMPTS:
            return
        expires = _at(row.get("expires_at"))
        if expires is None or expires <= now:
            # A timed-out sign-in may have created a server-side session.
            # Never restart it until an operator investigates active sessions
            # outside this service. Remove the expired local challenge.
            uncertain = row.get("status") in {"VERIFYING_CODE", "VERIFYING_PASSWORD"}
            failure = "RECONCILIATION_REQUIRED" if uncertain else "CODE_EXPIRED"
            self._change(row, {
                "status": "RECONCILIATION_REQUIRED" if uncertain else "EXPIRED",
                "error_code": failure,
            }, clear_challenge=True)
            raise PoolLoginError(failure)

    def _delay(self, row: dict, now: datetime) -> None:
        retry = _at(row.get("retry_after"))
        if retry is not None and retry > now:
            raise PoolLoginError("COOLDOWN", _seconds(retry, now))

    def _challenge(self, row: dict, *, stage: str) -> dict:
        try:
            result = json.loads(self._secret(row.get("challenge_ref")))
        except (PoolLoginError, ValueError, TypeError):
            raise PoolLoginError("SECRET_UNAVAILABLE") from None
        if not isinstance(result, dict) or not _text(result.get("session")):
            raise PoolLoginError("SECRET_UNAVAILABLE")
        if stage == "CODE" and not _text(result.get("phone_code_hash"), max_length=4096):
            raise PoolLoginError("SECRET_UNAVAILABLE")
        return result

    async def start(
        self, account_id: UUID | str, expected_revision: int, idempotency_key: str,
    ) -> dict:
        if not isinstance(idempotency_key, str) or not _IDEMPOTENCY.fullmatch(idempotency_key):
            raise PoolLoginError("INVALID_IDEMPOTENCY_KEY")
        row = self._intake(account_id)
        now = self._now()
        key = hashlib.sha256(idempotency_key.encode("ascii")).hexdigest()
        if row.get("start_key_hash") == key:
            if row.get("start_base_revision") != expected_revision or type(expected_revision) is not int:
                raise PoolLoginError("IDEMPOTENCY_CONFLICT")
            # Exact retry never asks Telegram for a new code—even after success.
            self._expiry(row, now)
            return self._view(row)
        _revision(row, expected_revision)
        self._expiry(row, now)
        if row.get("status") not in _STARTABLE:
            raise PoolLoginError("ATTEMPT_NOT_STARTABLE")

        self._delay(row, now)
        last_started = _at(row.get("last_started_at"))
        if last_started is not None and last_started + RESEND_COOLDOWN > now:
            raise PoolLoginError("COOLDOWN", _seconds(last_started + RESEND_COOLDOWN, now))
        start_window = _at(row.get("start_window_at"))
        starts = _counter(row, "starts_in_window")
        if start_window is None or start_window + START_WINDOW <= now:
            start_window, starts = now, 0
        elif starts >= MAX_STARTS_PER_WINDOW:
            raise PoolLoginError("RATE_LIMITED", _seconds(start_window + START_WINDOW, now))

        application = self._application(row)
        phone = self._secret(row.get("phone_ref"))
        # This full conditional transaction is committed before the network call.
        reserved = self._change(row, {
            "status": "STARTING",
            "attempt_id": str(uuid4()),
            "started_at": _when(now),
            "expires_at": _when(now + ATTEMPT_TTL),
            "last_started_at": _when(now),
            "retry_after": None,
            "start_key_hash": key,
            "start_base_revision": expected_revision,
            "start_window_at": _when(start_window),
            "starts_in_window": starts + 1,
            "attempts": _counter(row, "attempts") + 1,
            "code_attempts": 0,
            "password_attempts": 0,
            "error_code": None,
        }, clear_challenge=True)

        try:
            result = await asyncio.wait_for(
                self.provider.begin_login(application, phone), timeout=self.provider_timeout,
            )
        except asyncio.CancelledError:
            self._intake_failure(reserved, _Failure("PROVIDER_UNAVAILABLE"), stage="START")
            raise
        except Exception as exc:
            return self._intake_failure(reserved, _provider_failure(exc), stage="START")
        if (
            not isinstance(result, LoginChallenge)
            or not _text(result.session)
            or not _text(result.phone_code_hash, max_length=4096)
        ):
            return self._intake_failure(reserved, _Failure("PROVIDER_UNAVAILABLE"), stage="START")
        self._expiry(reserved, self._now())
        return self._view(self._change(
            reserved, {"status": "CODE_REQUIRED"},
            challenge_secret=json.dumps({
                "session": result.session, "phone_code_hash": result.phone_code_hash,
            }, ensure_ascii=False),
        ))

    async def verify_code(
        self, account_id: UUID | str, attempt_id: UUID | str, expected_revision: int, code: str,
    ) -> dict:
        if not isinstance(code, str) or re.fullmatch(r"[0-9]{3,10}", code) is None:
            raise PoolLoginError("INVALID_CODE")
        return await self._verify(account_id, attempt_id, expected_revision, code, stage="CODE")

    async def verify_password(
        self, account_id: UUID | str, attempt_id: UUID | str, expected_revision: int, password: str,
    ) -> dict:
        if not _text(password, max_length=1024):
            raise PoolLoginError("INVALID_PASSWORD")
        return await self._verify(account_id, attempt_id, expected_revision, password, stage="PASSWORD")

    async def _verify(
        self, account_id: UUID | str, attempt_id: UUID | str, expected_revision: int,
        credential: str, *, stage: str,
    ) -> dict:
        row = self._intake(account_id)
        _revision(row, expected_revision)
        if not row.get("attempt_id") or row["attempt_id"] != str(attempt_id):
            raise PoolLoginError("ATTEMPT_MISMATCH")
        now = self._now()
        self._expiry(row, now)
        self._delay(row, now)
        if row.get("status") != f"{stage}_REQUIRED":
            raise PoolLoginError("VERIFICATION_NOT_AVAILABLE")
        attempts_field = f"{stage.lower()}_attempts"
        maximum = MAX_CODE_TRIES if stage == "CODE" else MAX_PASSWORD_TRIES
        attempts = _counter(row, attempts_field)
        if attempts >= maximum:
            raise PoolLoginError("RATE_LIMITED")
        application = self._application(row)
        phone = self._secret(row.get("phone_ref"))
        challenge = self._challenge(row, stage=stage)
        reserved = self._change(row, {
            "status": f"VERIFYING_{stage}", attempts_field: attempts + 1,
            "verification_started_at": _when(now), "error_code": None,
        })
        try:
            if stage == "CODE":
                pending = self.provider.verify_code(
                    application, challenge["session"], phone,
                    challenge["phone_code_hash"], credential,
                )
            else:
                pending = self.provider.verify_password(
                    application, challenge["session"], credential, phone=phone,
                )
            result = await asyncio.wait_for(pending, timeout=self.provider_timeout)
        except asyncio.CancelledError:
            self._intake_failure(reserved, _Failure("PROVIDER_UNAVAILABLE"), stage=stage)
            raise
        except Exception as exc:
            return self._intake_failure(reserved, _provider_failure(exc), stage=stage)

        self._expiry(reserved, self._now())
        if stage == "CODE" and isinstance(result, PasswordRequired) and _text(result.session):
            return self._view(self._change(
                reserved, {"status": "PASSWORD_REQUIRED", "password_attempts": 0},
                challenge_secret=json.dumps({"session": result.session}, ensure_ascii=False),
            ))
        if (
            not isinstance(result, AuthorizedSession)
            or not _text(result.session)
            or not _identity_valid(result)
        ):
            return self._intake_failure(reserved, _Failure("IDENTITY_MISMATCH"), stage=stage)
        try:
            promoted = self.store.promote(
                reserved, native_id=result.native_account_id, username=result.username,
                application_id=application.name, session_secret=result.session, now=self._now(),
            )
        except PoolError as exc:
            if exc.code in _IDENTITY_CODES:
                return self._intake_failure(reserved, _Failure(exc.code.upper()), stage=stage)
            raise _store_failure(exc) from None
        return self._view(promoted)

    def _intake_failure(self, reserved: dict, failure: _Failure, *, stage: str) -> dict:
        now = self._now()
        code, retry = failure.code, failure.retry_after
        keep_challenge = False
        status = "RETRY_REQUIRED"
        if (
            code == "CODE_INVALID" and stage == "CODE"
            and _counter(reserved, "code_attempts") < MAX_CODE_TRIES
        ):
            status, keep_challenge = "CODE_REQUIRED", True
        elif (
            code == "PASSWORD_INVALID" and stage == "PASSWORD"
            and _counter(reserved, "password_attempts") < MAX_PASSWORD_TRIES
        ):
            status, keep_challenge = "PASSWORD_REQUIRED", True
        elif stage != "START" and code == "PROVIDER_UNAVAILABLE":
            # Sign-in might already have succeeded; no automatic restart,
            # verification retry, or provider revocation is safe.
            status = "RECONCILIATION_REQUIRED"
        elif code == "CODE_EXPIRED":
            status = "EXPIRED"
        elif code in {"PHONE_INVALID", "PHONE_BLOCKED", "APPLICATION_INVALID"}:
            status = "BLOCKED"
        elif code in {
            "PHONE_MISMATCH", "IDENTITY_MISMATCH", "IDENTITY_CONFLICT", "ROLE_CONFLICT", "LEGACY_IDENTITY",
        }:
            status = "IDENTITY_CONFLICT"
        expires = _at(reserved.get("expires_at"))
        if keep_challenge and (expires is None or expires <= now):
            status, keep_challenge, code = "EXPIRED", False, "CODE_EXPIRED"
        if not keep_challenge and status in {"RETRY_REQUIRED", "EXPIRED"}:
            retry = max(int(RESEND_COOLDOWN.total_seconds()), retry or 0)
        until = now + timedelta(seconds=retry) if retry else None
        return self._view(self._change(reserved, {
            "status": status,
            "retry_after": _when(until) if until else None,
            "error_code": code,
        }, clear_challenge=not keep_challenge))

    async def recheck(self, session_id: UUID | str, expected_revision: int) -> dict:
        row = self._session(session_id)
        _revision(row, expected_revision)
        now = self._now()
        if row.get("status") == "CHECKING":
            started = _at(row.get("check_started_at"))
            if started is None or started + _CHECK_LEASE <= now:
                self._session_change(row, {
                    "status": "CHECK_REQUIRED", "error_code": "PROVIDER_UNAVAILABLE",
                })
                raise PoolLoginError("STALE_REVISION")
            raise PoolLoginError("CHECK_IN_PROGRESS")
        if row.get("status") not in {"ACTIVE", "CHECK_REQUIRED"}:
            raise PoolLoginError("SESSION_NOT_CHECKABLE")
        self._delay(row, now)
        last_check = _at(row.get("check_started_at"))
        if last_check is not None and last_check + CHECK_COOLDOWN > now:
            raise PoolLoginError("COOLDOWN", _seconds(last_check + CHECK_COOLDOWN, now))

        native_id = row.get("native_id")
        account = self.store.get_account(row["account_id"])
        if (
            type(native_id) is not int or native_id <= 0 or account is None
            or account.get("native_id") != native_id
            or account.get("ownership") != "PARTIZAN"
            or account.get("session_ids", {}).get(row.get("role")) != row.get("id")
        ):
            return self._recheck_failure(row, _Failure("IDENTITY_MISMATCH"))
        # Known collisions do not warrant even an identity read on the provider.
        # The completion transaction checks again if a collision appeared meanwhile.
        try:
            self.store.assert_no_legacy_identity(native_id, account.get("username"))
        except PoolError as exc:
            if exc.code == "legacy_identity":
                return self._recheck_failure(row, _Failure("LEGACY_IDENTITY"))
            raise _store_failure(exc) from None
        application = self._application(row)
        session = self._secret(row.get("secret_ref"))
        reserved = self._session_change(row, {
            "status": "CHECKING", "check_started_at": _when(now), "error_code": None,
        })
        try:
            identity = await asyncio.wait_for(
                self.provider.recheck(application, session, expected_native_account_id=native_id),
                timeout=self.provider_timeout,
            )
        except asyncio.CancelledError:
            self._recheck_failure(reserved, _Failure("PROVIDER_UNAVAILABLE"))
            raise
        except Exception as exc:
            return self._recheck_failure(reserved, _provider_failure(exc))
        if (
            not isinstance(identity, VerifiedIdentity)
            or not _identity_valid(identity)
            or identity.native_account_id != native_id
        ):
            return self._recheck_failure(reserved, _Failure("IDENTITY_MISMATCH"))
        try:
            checked = self.store.complete_recheck(
                reserved, username=identity.username, now=self._now(),
            )
        except PoolError as exc:
            if exc.code in _IDENTITY_CODES:
                return self._recheck_failure(reserved, _Failure(exc.code.upper()))
            raise _store_failure(exc) from None
        return self.store.session_view(checked)

    def _recheck_failure(self, reserved: dict, failure: _Failure) -> dict:
        status = "CHECK_REQUIRED"
        if failure.code in {"IDENTITY_MISMATCH", "PHONE_MISMATCH", "LEGACY_IDENTITY", "IDENTITY_CONFLICT"}:
            status = "QUARANTINED"
        elif failure.code in {"SESSION_REVOKED", "PHONE_BLOCKED"}:
            status = "REVOKED"
        now = self._now()
        retry = max(failure.retry_after or 0, int(CHECK_COOLDOWN.total_seconds()))
        return self.store.session_view(self._session_change(reserved, {
            "status": status,
            "last_checked_at": _when(now),
            "retry_after": _when(now + timedelta(seconds=retry)) if status == "CHECK_REQUIRED" else None,
            "error_code": failure.code,
        }, clear_secret=status in {"REVOKED", "QUARANTINED"}))


AccountPoolLoginService = PoolLoginService
