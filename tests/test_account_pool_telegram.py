"""Offline auth-only provider tests. No real Telegram connection, sessions or credentials."""

import asyncio
import json
import pickle
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from telethon import errors, functions
from telethon.sessions import StringSession

from app import account_pool_telegram as tg

PHONE = "+12025550168"
API_HASH = "b123456789abcdef" * 2
CONFIG = {"api_id": 781234, "api_hash": API_HASH, "roles": ["PUBLISH", "SEARCH"]}
APP = tg.parse_telegram_applications(SecretStr(json.dumps({"Main-1": CONFIG})))["Main-1"]


def test_server_application_revision_is_canonical_and_secrets_are_not_exported():
    assert tg.parse_telegram_applications(None) == {}
    assert tg.parse_telegram_applications(SecretStr("{}")) == {}
    assert APP.roles == {"PUBLISH", "SEARCH"}
    assert len(APP.revision) == 64
    reordered = {"roles": ["SEARCH", "PUBLISH"], "api_hash": API_HASH, "api_id": 781234}
    assert tg.TelegramApplication(name=APP.name, **reordered).revision == APP.revision
    for change in ({"name": "other"}, {"roles": ["SEARCH"]}, {"api_id": 1000}, {"api_hash": "a" * 32}):
        updated = tg.TelegramApplication(**({"name": APP.name, **CONFIG} | change))
        assert APP.revision != updated.revision
    for view in (repr(APP), str(APP), str(dict(APP)), APP.model_dump_json()):
        for hidden in ("api_hash", "api_id", API_HASH, str(APP.api_id), APP.revision):
            assert hidden not in view
    with pytest.raises(TypeError):
        pickle.dumps(APP)


@pytest.mark.parametrize("raw", [
    "[]", "null", "{", '{"a":{},"a":{}}', '{"a":{"api_id":1,"api_id":2}}',
    json.dumps({"bad name": CONFIG}), json.dumps({"x": None}),
    *[json.dumps({"primary": {**CONFIG, **invalid}}) for invalid in (
        {"api_id": True}, {"api_id": "12"}, {"api_id": 0}, {"api_id": 2**31},
        {"roles": []}, {"roles": ["ALL"]}, {"api_hash": "wrong"},
        {"name": "wrong"}, {"session": "forbidden"},
    )],
])
def test_bad_server_settings_are_rejected_without_echoing_validation_input(raw):
    with pytest.raises(tg.TelegramLoginError) as caught:
        tg.parse_telegram_applications(SecretStr(raw))
    assert str(caught.value) == "APPLICATION_INVALID"
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


class FakeClient:
    """No methods for chat access, messages, signup, QR, interactive prompts or logout."""

    def __init__(self, saved="private-session", *, failure=None):
        self.session = SimpleNamespace(save=lambda: saved)
        self.sent = SimpleNamespace(phone_code_hash="challenge-secret")
        self.me = SimpleNamespace(id=456789, username="demo_name", phone=PHONE[1:])
        self.calls = []
        self.failure = failure

    async def connect(self):
        self.calls.append("connect")

    async def disconnect(self):
        self.calls.append("disconnect")

    async def send_code_request(self, phone):
        self.calls.append(("send", phone))
        return self.sent

    async def sign_in(self, **kwargs):
        self.calls.append(("sign_in", kwargs))
        if self.failure:
            raise self.failure

    async def get_me(self):
        self.calls.append("get_me")
        return self.me


def assert_private(result, secret):
    assert secret not in repr(result)
    with pytest.raises(TypeError):
        vars(result)
    with pytest.raises(TypeError):
        json.dumps(result)
    with pytest.raises(TypeError):
        pickle.dumps(result)


async def test_code_password_and_recheck_use_only_the_passed_session_and_get_me_identity():
    start = FakeClient("temporary-session")
    verify = FakeClient("updated-session", failure=errors.SessionPasswordNeededError(None))
    password = FakeClient("authorized-session")
    check = FakeClient()
    check.me = SimpleNamespace(id=456789, username=None)
    clients = iter([start, verify, password, check])
    sessions = []

    def factory(app, session):
        assert app is APP
        sessions.append(session)
        return next(clients)

    provider = tg.TelegramLoginProvider(factory)
    challenge = await provider.begin_login(APP, PHONE)
    assert isinstance(challenge, tg.LoginChallenge)
    assert_private(challenge, "challenge-secret")
    assert start.calls == ["connect", ("send", PHONE), "disconnect"]
    required = await provider.verify_code(APP, challenge.session, PHONE, challenge.phone_code_hash, "02345")
    assert isinstance(required, tg.PasswordRequired)
    assert_private(required, "updated-session")
    assert verify.calls == [
        "connect", ("sign_in", {"phone": PHONE, "phone_code_hash": "challenge-secret", "code": "02345"}),
        "disconnect",
    ]
    result = await provider.verify_password(APP, required.session, "test-password", phone=PHONE)
    assert isinstance(result, tg.AuthorizedSession)
    assert_private(result, "authorized-session")
    assert (result.native_account_id, result.username) == (456789, "demo_name")
    assert password.calls == ["connect", ("sign_in", {"password": "test-password"}), "get_me", "disconnect"]
    identity = await provider.recheck(APP, result.session, expected_native_account_id=456789)
    assert isinstance(identity, tg.VerifiedIdentity)
    assert (identity.native_account_id, identity.username) == (456789, None)
    assert check.calls == ["connect", "get_me", "disconnect"]
    assert sessions == ["", "temporary-session", "updated-session", "authorized-session"]


async def test_code_alone_accepts_missing_phone_and_username_but_requires_stable_native_id():
    client = FakeClient()
    client.me = SimpleNamespace(id=1234567890123)
    result = await tg.TelegramLoginProvider(lambda *_: client).verify_code(
        APP, "temporary-session", PHONE, "challenge-secret", "01234",
    )
    assert result.session == "private-session"
    assert result.native_account_id == 1234567890123
    assert result.username is None
    assert client.calls[-2:] == ["get_me", "disconnect"]


@pytest.mark.parametrize(("me", "code"), [
    (None, "SESSION_REVOKED"),
    (SimpleNamespace(id=456789, deleted=True), "SESSION_REVOKED"),
    (SimpleNamespace(id=456789, bot=True), "IDENTITY_MISMATCH"),
    (SimpleNamespace(id=1), "IDENTITY_MISMATCH"),
    *[(SimpleNamespace(id=value), "IDENTITY_MISMATCH") for value in (None, True, 0, -1, 2**63, "456789")],
])
async def test_recheck_fails_closed_and_never_sends_a_code(me, code):
    client = FakeClient()
    client.me = me
    provider = tg.TelegramLoginProvider(lambda *_: client)
    with pytest.raises(tg.TelegramLoginError, match=code):
        await provider.recheck(APP, "stored-session", expected_native_account_id=456789)
    assert client.calls == ["connect", "get_me", "disconnect"]


@pytest.mark.parametrize("stage", ["code", "password"])
async def test_phone_mismatch_after_authorization_blocks_binding(stage):
    client = FakeClient()
    client.me.phone = "12025550164"
    provider = tg.TelegramLoginProvider(lambda *_: client)
    with pytest.raises(tg.TelegramLoginError, match="PHONE_MISMATCH"):
        if stage == "code":
            await provider.verify_code(APP, "temporary-session", PHONE, "challenge-secret", "02345")
        else:
            await provider.verify_password(APP, "temporary-session", "test-password", phone=PHONE)
    assert client.calls[-2:] == ["get_me", "disconnect"]


@pytest.mark.parametrize(("failure", "code", "seconds"), [
    (errors.FloodWaitError(None, capture=391), "FLOOD_WAIT", 391),
    (errors.PhoneNumberFloodError(None), "FLOOD_WAIT", None),
    (errors.PhonePasswordFloodError(None), "FLOOD_WAIT", None),
    (errors.ApiIdPublishedFloodError(None), "APPLICATION_INVALID", None),
    (errors.ApiIdInvalidError(None), "APPLICATION_INVALID", None),
    (errors.PhoneCodeExpiredError(None), "CODE_EXPIRED", None),
    (errors.PhoneCodeHashEmptyError(None), "CODE_EXPIRED", None),
    (errors.PhoneCodeInvalidError(None), "CODE_INVALID", None),
    (errors.PhoneCodeEmptyError(None), "CODE_INVALID", None),
    (errors.PasswordHashInvalidError(None), "PASSWORD_INVALID", None),
    (errors.PhoneNumberInvalidError(None), "PHONE_INVALID", None),
    (errors.PhoneNumberUnoccupiedError(None), "PHONE_INVALID", None),
    (errors.PhoneNumberBannedError(None), "PHONE_BLOCKED", None),
    (errors.AuthKeyDuplicatedError(None), "SESSION_REVOKED", None),
    (errors.AuthKeyNotFound(), "SESSION_REVOKED", None),
    (errors.SessionRevokedError(None), "SESSION_REVOKED", None),
    (RuntimeError(f"{PHONE} {API_HASH} sensitive-value"), "PROVIDER_UNAVAILABLE", None),
])
async def test_provider_failures_are_sanitized_without_retry_or_credential_fallback(
    failure, code, seconds, caplog,
):
    client = FakeClient(failure=failure)
    provider = tg.TelegramLoginProvider(lambda *_: client)
    with pytest.raises(tg.TelegramLoginError) as caught:
        await provider.verify_code(APP, "temporary-session", PHONE, "challenge-secret", "02345")
    assert (caught.value.code, caught.value.retry_after) == (code, seconds)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    trace = "".join(traceback.format_exception(caught.value)) + caplog.text
    assert not any(secret in trace for secret in (PHONE, API_HASH, "sensitive-value"))
    assert [client.calls[0], client.calls[1][0], client.calls[2]] == ["connect", "sign_in", "disconnect"]
    assert len(client.calls) == 3


async def test_empty_credentials_or_missing_sessions_cannot_trigger_another_code():
    provider = tg.TelegramLoginProvider(lambda *_: pytest.fail("No connection expected"))
    with pytest.raises(tg.TelegramLoginError, match="CODE_INVALID"):
        await provider.verify_code(APP, "session", PHONE, "hash", " ")
    with pytest.raises(tg.TelegramLoginError, match="CODE_EXPIRED"):
        await provider.verify_code(APP, "session", PHONE, " ", "12345")
    with pytest.raises(tg.TelegramLoginError, match="PASSWORD_INVALID"):
        await provider.verify_password(APP, "session", "")
    for session in ("", " ", None):
        with pytest.raises(tg.TelegramLoginError, match="SESSION_REVOKED"):
            await provider.recheck(APP, session)


async def test_missing_challenge_or_session_disconnects_and_fails_closed():
    client = FakeClient(saved="")
    provider = tg.TelegramLoginProvider(lambda *_: client)
    with pytest.raises(tg.TelegramLoginError, match="SESSION_REVOKED"):
        await provider.begin_login(APP, PHONE)
    client.sent = None
    with pytest.raises(tg.TelegramLoginError, match="PROVIDER_UNAVAILABLE"):
        await provider.begin_login(APP, PHONE)
    assert client.calls.count("disconnect") == 2


async def test_disconnect_even_on_cancelled_or_failed_connection():
    client = FakeClient()
    provider = tg.TelegramLoginProvider(lambda *_: client)
    client.connect = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await provider.recheck(APP, "saved")
    assert client.calls == ["disconnect"]
    client.connect = AsyncMock(side_effect=TimeoutError("private-error"))
    client.disconnect = AsyncMock(side_effect=RuntimeError("private-cleanup-error"))
    with pytest.raises(tg.TelegramLoginError, match="PROVIDER_UNAVAILABLE") as caught:
        await provider.recheck(APP, "saved")
    assert caught.value.__context__ is None
    client.disconnect.assert_awaited_once()


async def test_production_client_uses_only_in_memory_sessions_and_no_automatic_update_fetches():
    # Construct without connecting. No Telegram server is contacted here.
    client = tg._new_client(APP, "")
    assert isinstance(client.session, StringSession)
    assert client.api_id == APP.api_id and client.api_hash == API_HASH
    assert client._no_updates is True and client._catch_up is False
    assert client.flood_sleep_threshold == 0
    assert client._request_retries == client._connection_retries == 0
    assert client._raise_last_call_error
    assert not tg._transport_log.propagate
    me = object()
    assert not await client.is_user_authorized()
    assert await client._on_login(me) is me
    assert await client.is_user_authorized()
    with pytest.raises(tg.TelegramLoginError, match="SESSION_REVOKED") as caught:
        tg._new_client(APP, "malformed-session")
    assert caught.value.__context__ is None


async def test_no_implicit_resend_if_telegram_requests_auth_restart():
    client = AsyncMock(side_effect=errors.AuthRestartError(None))
    client.api_id, client.api_hash = APP.api_id, API_HASH
    with pytest.raises(errors.AuthRestartError):
        await tg._LoginClient.send_code_request(client, PHONE)
    client.assert_awaited_once()
    (request,) = client.await_args.args
    assert isinstance(request, functions.auth.SendCodeRequest)
    assert request.phone_number == PHONE[1:]
    assert request.api_id == APP.api_id and request.api_hash == API_HASH


async def test_only_follow_an_explicit_dc_redirect_once():
    migration = errors.PhoneMigrateError(None, capture=3)
    client = AsyncMock(side_effect=[migration, migration])
    client.api_id, client.api_hash = APP.api_id, API_HASH
    client.session.dc_id = 3
    client._authorized = False
    with pytest.raises(errors.PhoneMigrateError):
        await tg._LoginClient.send_code_request(client, PHONE)
    assert client.await_count == 2
    assert client.await_args_list[0] == client.await_args_list[1]
    client.reset_mock()
    client.side_effect = migration
    client.session.dc_id = 2
    with pytest.raises(errors.PhoneMigrateError):
        await tg._LoginClient.send_code_request(client, PHONE)
    client.assert_awaited_once()
