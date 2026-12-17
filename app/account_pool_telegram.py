"""Telegram authentication for the operator pool, independent of project and research sessions.

The operator supplies a code and, when Telegram requires it, a password. QR login
is optional and is not used here. Only the encrypted store may persist session data.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from telethon import TelegramClient, errors, functions, types
from telethon.sessions import StringSession

# Do not route low-level diagnostics (including request representations) to application logs.
_transport_log = logging.getLogger(__name__ + ".transport")
_transport_log.propagate = False
_transport_log.addHandler(logging.NullHandler())


class TelegramLoginError(Exception):
    """Only stable error codes and Telegram's wait duration may leave the provider."""

    def __init__(self, code: str, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class TelegramApplication(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    name: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,63}$")
    roles: frozenset[Literal["SEARCH", "PUBLISH"]] = Field(min_length=1)
    api_id: int = Field(strict=True, gt=0, lt=2**31, repr=False, exclude=True)
    api_hash: SecretStr = Field(repr=False, exclude=True)

    @property
    def revision(self) -> str:
        """Internal binding for the intake, login attempt and session. Never a response field."""
        canonical = json.dumps(
            [self.name, self.api_id, self.api_hash.get_secret_value(), sorted(self.roles)],
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def __reduce__(self):
        raise TypeError("Private Telegram application credentials")

    def __iter__(self):
        # BaseModel.__iter__ includes even fields marked exclude=True in dict(model).
        yield from self.model_dump().items()

    @field_validator("api_hash")
    @classmethod
    def _check_hash(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch("[0-9a-fA-F]{32}", value.get_secret_value()):
            raise ValueError("Invalid application configuration")
        return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate application configuration key")
    return data


def parse_telegram_applications(raw: SecretStr | None) -> dict[str, TelegramApplication]:
    """Read the server setting, never falling back to legacy API credentials."""
    if raw is None:
        return {}
    try:
        configs = json.loads(raw.get_secret_value(), object_pairs_hook=_unique_object)
        if not isinstance(configs, dict):
            raise ValueError
        return {name: TelegramApplication(name=name, **spec) for name, spec in configs.items()}
    except (ValueError, TypeError, AttributeError, RecursionError):
        # JSON/validation errors can contain the original input. Drop their context too.
        pass
    raise TelegramLoginError("APPLICATION_INVALID")


class _PrivateResult:
    """No automatic dataclass, dict, JSON or pickle export of login secrets."""

    __slots__ = ()

    def __reduce__(self):
        raise TypeError("Private Telegram login result")


class LoginChallenge(_PrivateResult):
    __slots__ = ("phone_code_hash", "session")

    def __init__(self, session: str, phone_code_hash: str) -> None:
        self.session = session
        self.phone_code_hash = phone_code_hash


class PasswordRequired(_PrivateResult):
    __slots__ = ("session",)

    def __init__(self, session: str) -> None:
        self.session = session


class VerifiedIdentity(_PrivateResult):
    __slots__ = ("native_account_id", "username")

    def __init__(self, native_account_id: int, username: str | None = None) -> None:
        self.native_account_id = native_account_id
        self.username = username


class AuthorizedSession(VerifiedIdentity):
    __slots__ = ("session",)

    def __init__(self, session: str, native_account_id: int, username: str | None = None) -> None:
        super().__init__(native_account_id, username)
        self.session = session


class _LoginClient(TelegramClient):
    async def send_code_request(self, phone: str):
        # Telethon's convenience wrapper can resend recursively on AuthRestart.
        # The pool owns retries and requires an explicit operator action.
        request = functions.auth.SendCodeRequest(
            phone.removeprefix("+"), self.api_id, self.api_hash, types.CodeSettings(),
        )
        try:
            return await self(request)
        except (errors.PhoneMigrateError, errors.NetworkMigrateError) as exc:
            # With retries disabled Telethon switches DC and then re-raises the
            # routing rejection. Only follow that explicit redirect, once.
            if self.session.dc_id != exc.new_dc or self._authorized:
                raise
        return await self(request)

    async def is_user_authorized(self) -> bool:
        # Used by Telethon's DC migration path. connect() has already checked
        # get_me(). Avoid the extra updates.GetState request.
        return self._authorized is True

    async def _on_login(self, user):
        # Telethon 1.x also calls this on connect() for an existing StringSession.
        # Its default hook fetches update differences even with receive_updates=False.
        # These short-lived clients only need auth and get_me(), never chat updates.
        self._authorized = True
        return user


def _new_client(application: TelegramApplication, session: str) -> TelegramClient:
    try:
        memory = StringSession(session)
        if session and not memory.auth_key:
            raise ValueError
    except Exception:
        memory = None
    if memory is None:
        raise TelegramLoginError("SESSION_REVOKED")
    return _LoginClient(
        memory, application.api_id, application.api_hash.get_secret_value(),
        receive_updates=False, catch_up=False, auto_reconnect=False, flood_sleep_threshold=0,
        request_retries=0, connection_retries=0, raise_last_call_error=True,
        base_logger=_transport_log,
    )


def _safe_error(exc: Exception) -> TelegramLoginError:
    if isinstance(exc, (errors.ApiIdInvalidError, errors.ApiIdPublishedFloodError)):
        return TelegramLoginError("APPLICATION_INVALID")
    if isinstance(exc, (errors.FloodError, errors.PhoneNumberFloodError, errors.PhonePasswordFloodError)):
        seconds = getattr(exc, "seconds", None)
        return TelegramLoginError("FLOOD_WAIT", seconds if type(seconds) is int and seconds > 0 else None)
    if isinstance(exc, (errors.PhoneCodeExpiredError, errors.PhoneCodeHashEmptyError)):
        return TelegramLoginError("CODE_EXPIRED")
    if isinstance(exc, (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError)):
        return TelegramLoginError("CODE_INVALID")
    if isinstance(exc, errors.PasswordHashInvalidError):
        return TelegramLoginError("PASSWORD_INVALID")
    if isinstance(exc, (errors.PhoneNumberInvalidError, errors.PhoneNumberUnoccupiedError)):
        return TelegramLoginError("PHONE_INVALID")
    if isinstance(exc, errors.PhoneNumberBannedError):
        return TelegramLoginError("PHONE_BLOCKED")
    if isinstance(exc, (errors.UnauthorizedError, errors.AuthKeyDuplicatedError, errors.AuthKeyNotFound)):
        return TelegramLoginError("SESSION_REVOKED")
    return TelegramLoginError("PROVIDER_UNAVAILABLE")


def _saved(client: TelegramClient) -> str:
    session = client.session.save()
    if not isinstance(session, str) or not session.strip():
        raise TelegramLoginError("SESSION_REVOKED")
    return session


async def _identity(client: TelegramClient, phone: str | None = None) -> VerifiedIdentity:
    me = await client.get_me()
    if me is None or getattr(me, "deleted", False):
        raise TelegramLoginError("SESSION_REVOKED")
    native_id = getattr(me, "id", None)
    if type(native_id) is not int or not 0 < native_id < 2**63 or getattr(me, "bot", False):
        raise TelegramLoginError("IDENTITY_MISMATCH")
    actual = getattr(me, "phone", None)
    if phone and actual and str(actual).removeprefix("+") != phone.removeprefix("+"):
        raise TelegramLoginError("PHONE_MISMATCH")
    username = getattr(me, "username", None)
    username = username.strip() if isinstance(username, str) else None
    return VerifiedIdentity(native_id, username or None)


class TelegramLoginProvider:
    def __init__(
        self, client_factory: Callable[[TelegramApplication, str], TelegramClient] = _new_client,
    ) -> None:
        self._client_factory = client_factory

    async def _run[T](
        self, application: TelegramApplication, session: str,
        operation: Callable[[TelegramClient], Awaitable[T]], *, fresh: bool = False,
    ) -> T:
        if not fresh and (not isinstance(session, str) or not session.strip()):
            raise TelegramLoginError("SESSION_REVOKED")
        try:
            client = self._client_factory(application, session)
            try:
                async with asyncio.timeout(30):
                    await client.connect()
                    return await operation(client)
            finally:
                # Do not replace a confirmed login or a typed failure with a cleanup exception.
                with suppress(Exception):
                    async with asyncio.timeout(5):
                        await client.disconnect()
        except TelegramLoginError as exc:
            safe = TelegramLoginError(exc.code, exc.retry_after)
        except Exception as exc:
            safe = _safe_error(exc)
        # Raise outside the exception handler so no provider exception is chained.
        raise safe

    async def begin_login(self, application: TelegramApplication, phone: str) -> LoginChallenge:
        async def begin(client: TelegramClient) -> LoginChallenge:
            sent = await client.send_code_request(phone)
            phone_hash = getattr(sent, "phone_code_hash", None)
            if not isinstance(phone_hash, str) or not phone_hash.strip():
                raise TelegramLoginError("PROVIDER_UNAVAILABLE")
            return LoginChallenge(_saved(client), phone_hash)

        return await self._run(application, "", begin, fresh=True)

    async def verify_code(
        self, application: TelegramApplication, session: str, phone: str, phone_code_hash: str, code: str,
    ) -> AuthorizedSession | PasswordRequired:
        # Telethon treats an empty sign-in code as a request to send a new code.
        if not isinstance(code, str) or not code.strip():
            raise TelegramLoginError("CODE_INVALID")
        if not isinstance(phone_code_hash, str) or not phone_code_hash.strip():
            raise TelegramLoginError("CODE_EXPIRED")

        async def verify(client: TelegramClient) -> AuthorizedSession | PasswordRequired:
            try:
                await client.sign_in(phone=phone, phone_code_hash=phone_code_hash, code=code)
            except errors.SessionPasswordNeededError:
                return PasswordRequired(_saved(client))
            identity = await _identity(client, phone)
            return AuthorizedSession(_saved(client), identity.native_account_id, identity.username)

        return await self._run(application, session, verify)

    async def verify_password(
        self, application: TelegramApplication, session: str, password: str, *, phone: str | None = None,
    ) -> AuthorizedSession:
        if not isinstance(password, str) or not password:
            raise TelegramLoginError("PASSWORD_INVALID")

        async def verify(client: TelegramClient) -> AuthorizedSession:
            await client.sign_in(password=password)
            identity = await _identity(client, phone)
            return AuthorizedSession(_saved(client), identity.native_account_id, identity.username)

        return await self._run(application, session, verify)

    async def recheck(
        self, application: TelegramApplication, session: str, *,
        expected_native_account_id: int | None = None,
    ) -> VerifiedIdentity:
        async def check(client: TelegramClient) -> VerifiedIdentity:
            identity = await _identity(client)
            if expected_native_account_id is not None and (
                type(expected_native_account_id) is not int
                or identity.native_account_id != expected_native_account_id
            ):
                raise TelegramLoginError("IDENTITY_MISMATCH")
            return identity

        return await self._run(application, session, check)
