"""Offline tests of private workspace enrollment on the actual encrypted P3 store."""

import asyncio
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet

from app.account_pool_login import PoolLoginError
from app.account_pool_store import (
    ACCOUNT_NAMESPACE,
    INTAKE_NAMESPACE,
    PHONE_INDEX_NAMESPACE,
    SESSION_NAMESPACE,
    VAULT_NAMESPACE,
    PoolConfigurationError,
    PoolStore,
)
from app.account_pool_telegram import (
    AuthorizedSession,
    LoginChallenge,
    PasswordRequired,
    TelegramApplication,
    TelegramLoginError,
    TelegramLoginProvider,
)
from app.config import Settings
from app.runtime_store import MemoryRuntimeStateStore
from app.workspace_telegram_pool import WORKSPACE_IMPORT_NAMESPACE, WorkspaceTelegramPool

PHONE = "+12025550100"
APP = TelegramApplication(name="synthetic", api_id=42, api_hash="a" * 32, roles={"PUBLISH"})
PUBLIC = {
    "id", "revision", "attempt_id", "phone_mask", "status", "account_status", "session_status",
    "username", "retry_after", "expires_at", "error_code",
}


@pytest.fixture
def env():
    runtime = MemoryRuntimeStateStore()
    settings = Settings(_env_file=None, provider_secret_encryption_key=Fernet.generate_key().decode())
    provider = AsyncMock(spec=TelegramLoginProvider)
    provider.begin_login.return_value = LoginChallenge("synthetic-login", "synthetic-code-hash")
    provider.verify_code.return_value = AuthorizedSession("synthetic-session", 101, "example_101")
    provider.verify_password.return_value = AuthorizedSession("synthetic-session", 101, None)

    principal, workspace = uuid4(), uuid4()

    def service(owner=principal, project=workspace, app=APP):
        return WorkspaceTelegramPool(runtime, settings, owner, project, app, provider)

    return SimpleNamespace(
        store=runtime, pool=PoolStore(runtime, settings), provider=provider,
        service=service, client=service(),
    )


def _args(row):
    return UUID(row["id"]), UUID(row["attempt_id"]), row["revision"]


async def test_publish_only_independent_enrollment_and_2fa(env):
    legacy = {"username": "Nikolay", "telegram_user_id": 999, "session_secret_ref": "original"}
    env.store.put("customer_telegram_connection", "pilot", legacy)
    env.provider.verify_code.return_value = PasswordRequired("synthetic-2fa")
    code = await env.client.add(PHONE, "first-request")
    assert code["status"] == "CODE_REQUIRED" and code["phone_mask"] == "+*******0100"
    assert env.service().list_accounts() == [code]
    password = await env.client.verify_code(*_args(code), "123456")
    assert password["status"] == "PASSWORD_REQUIRED"
    verified = await env.service().verify_password(*_args(password), "synthetic-password")
    assert verified["status"] == "AUTHORIZED" and verified["session_status"] == "ACTIVE"
    assert verified["account_status"] == "NEEDS_SETUP" and verified["username"] is None
    assert verified["attempt_id"] is None
    assert await env.client.add(PHONE, "first-request") == verified
    assert env.service().list_accounts() == [verified]
    assert all(set(view) == PUBLIC for view in (code, password, verified))
    assert env.provider.begin_login.await_count == 1
    assert env.store.get("customer_telegram_connection", "pilot") == legacy
    account, = env.store.list_namespace(ACCOUNT_NAMESPACE)
    assert set(account["session_ids"]) == {"PUBLISH"}
    session, = env.store.list_namespace(SESSION_NAMESPACE)
    assert session["role"] == "PUBLISH" and session["intake_id"] == verified["id"]
    assert env.pool.read_secret(session["secret_ref"]) == "synthetic-session"
    for secret in (
        PHONE, "synthetic-login", "synthetic-code-hash", "synthetic-2fa",
        "synthetic-password", "synthetic-session", "first-request", "'123456'",
    ):
        assert secret not in repr(env.store._payloads)


async def test_owners_projects_apps_and_operator_are_isolated(env):
    for n, role in enumerate(("SEARCH", "PUBLISH")):
        phone = f"+1202555011{n}"
        preview = env.pool.import_preview(phone, APP.name, role, application_revision=APP.revision)
        imported = env.pool.import_confirm(
            phone, APP.name, role, preview["preview_hash"], "operator-" + role,
            application_revision=APP.revision,
        )
        with pytest.raises(PoolLoginError, match="NOT_FOUND"):
            await env.client.start(imported["imported_intake_ids"][0], 0, "attempt")
        with pytest.raises(PoolLoginError, match="PHONE_UNAVAILABLE"):
            await env.client.add(phone, "attempt")
    assert env.client.list_accounts() == []
    assert env.provider.begin_login.await_count == 0

    code = await env.client.add(PHONE, "same-key")
    args = _args(code)
    for other in (
        env.service(project=uuid4()), env.service(owner=uuid4()),
        env.service(app=APP.model_copy(update={"api_id": 43})),
    ):
        assert other.list_accounts() == []
        with pytest.raises(PoolLoginError, match="NOT_FOUND"):
            await other.start(args[0], args[2], "retry")
        with pytest.raises(PoolLoginError, match="NOT_FOUND"):
            await other.verify_code(*args, "123456")
        with pytest.raises(PoolLoginError, match="NOT_FOUND"):
            await other.verify_password(*args, "password")
        with pytest.raises(PoolLoginError, match="PHONE_UNAVAILABLE|IDEMPOTENCY_CONFLICT"):
            await other.add(PHONE, "same-key")
    assert env.provider.begin_login.await_count == 1
    assert env.provider.verify_code.await_count == env.provider.verify_password.await_count == 0
    assert env.client.list_accounts() == [code]
    with pytest.raises(PoolConfigurationError):
        env.service(app=APP.model_copy(update={"roles": frozenset({"SEARCH", "PUBLISH"})}))


@pytest.mark.parametrize("phone", [
    "12025550100", "+000100100100", PHONE + ",label", PHONE + "\n" + PHONE,
    " " + PHONE, PHONE + "\n", "+" + "1" * 16, "+١٢٣٤٥٦٧٨٩",
])
async def test_strict_single_international_number(env, phone):
    with pytest.raises(PoolLoginError, match="INVALID_PHONE"):
        await env.client.add(phone, "attempt")
    assert env.provider.begin_login.await_count == 0
    assert not env.store.list_namespace(VAULT_NAMESPACE)


async def test_idempotency_stale_replay_and_no_legacy_replacement(env):
    env.store.put("managed_telegram_connection", "legacy", {"native_id": 101, "username": "Nikolay"})
    code = await env.client.add(PHONE, "attempt")
    assert await env.client.add(PHONE, "attempt") == code
    with pytest.raises(PoolLoginError, match="IDEMPOTENCY_CONFLICT"):
        await env.client.add("+12025550101", "attempt")
    with pytest.raises(PoolLoginError, match="PHONE_UNAVAILABLE"):
        await env.client.add(PHONE, "different")
    with pytest.raises(PoolLoginError, match="ATTEMPT_MISMATCH"):
        await env.client.verify_code(code["id"], uuid4(), code["revision"], "123456")
    rejected = await env.client.verify_code(*_args(code), "123456")
    assert rejected["status"] == "IDENTITY_CONFLICT"
    assert env.store.get("managed_telegram_connection", "legacy")["username"] == "Nikolay"
    assert env.store.list_namespace(SESSION_NAMESPACE) == []
    with pytest.raises(PoolLoginError, match="STALE_REVISION"):
        await env.client.verify_code(*_args(code), "123456")
    assert env.provider.begin_login.await_count == env.provider.verify_code.await_count == 1


async def test_concurrent_same_request_cannot_send_a_second_code(env):
    started, complete = asyncio.Event(), asyncio.Event()

    async def begin(*_):
        started.set()
        await complete.wait()
        return LoginChallenge("synthetic-login", "synthetic-code-hash")

    env.provider.begin_login.side_effect = begin
    first = asyncio.create_task(env.client.add(PHONE, "initial"))
    await asyncio.wait_for(started.wait(), timeout=2)
    try:
        waiting = await env.service().add(PHONE, "initial")
        assert waiting["status"] == "STARTING"
        assert waiting["attempt_id"] is None
    finally:
        complete.set()
    code = await first
    assert waiting["id"] == code["id"] and code["status"] == "CODE_REQUIRED"
    verified = await env.client.verify_code(*_args(code), "123456")
    assert verified["username"] == "example_101" and verified["session_status"] == "ACTIVE"
    assert await env.client.add(PHONE, "initial") == verified
    assert len(env.client.list_accounts()) == env.provider.begin_login.await_count == 1


async def test_retry_keeps_p3_cooldown_and_one_provider_call_per_reservation(env):
    env.provider.begin_login.side_effect = TelegramLoginError("FLOOD_WAIT", 300)
    row = await env.client.add(PHONE, "first")
    assert row["status"] == "RETRY_REQUIRED" and row["retry_after"]
    assert row["error_code"] == "FLOOD_WAIT"
    with pytest.raises(PoolLoginError, match="COOLDOWN") as caught:
        await env.client.start(row["id"], row["revision"], "second")
    assert 290 <= caught.value.retry_after <= 301
    assert await env.client.add(PHONE, "first") == row
    assert env.provider.begin_login.await_count == 1


async def test_atomic_ownership_and_quota_under_concurrent_imports(env, monkeypatch):
    await env.client.add(PHONE, "first")
    await env.client.add("+12025550101", "second")
    gate = Barrier(2)
    replace = env.store.replace_snapshots

    def simultaneous(changes):
        if any(ns == WORKSPACE_IMPORT_NAMESPACE for ns, *_ in changes):
            gate.wait(timeout=4)
        return replace(changes)

    monkeypatch.setattr(env.store, "replace_snapshots", simultaneous)
    results = await asyncio.gather(*(
        asyncio.to_thread(asyncio.run, env.service().add(f"+1202555010{i}", str(i))) for i in (2, 3)
    ), return_exceptions=True)
    assert sum(isinstance(result, dict) for result in results) == 1
    error, = [result for result in results if isinstance(result, PoolLoginError)]
    assert error.code == "RATE_LIMITED" and 0 < error.retry_after <= 86400
    assert len(env.client.list_accounts()) == env.provider.begin_login.await_count == 3
    assert len(env.store.list_namespace(PHONE_INDEX_NAMESPACE)) == 3
    assert len(env.store.list_namespace(INTAKE_NAMESPACE)) == 3
    assert len(env.store.list_namespace(VAULT_NAMESPACE)) == 6

    monkeypatch.setattr(env.store, "replace_snapshots", replace)
    tomorrow = (datetime.now(UTC) + timedelta(hours=25)).isoformat()
    monkeypatch.setattr("app.account_pool_store._now", lambda: tomorrow)
    await env.client.add("+12025550104", "fourth")
    await env.client.add("+12025550105", "fifth")
    with pytest.raises(PoolLoginError, match="POOL_LIMIT_REACHED"):
        await env.client.add("+12025550106", "sixth")
    assert len(env.client.list_accounts()) == env.provider.begin_login.await_count == 5


async def test_expired_code_needs_only_one_explicit_request_and_never_resends_on_read(env):
    row = await env.client.add(PHONE, "first")
    later = datetime.fromisoformat(row["expires_at"]) + timedelta(seconds=1)
    env.client._login.clock = lambda: later
    assert env.client.list_accounts() == [row]
    assert env.provider.begin_login.await_count == 1
    fresh = await env.client.start(UUID(row["id"]), row["revision"], "retry")
    assert fresh["status"] == "CODE_REQUIRED" and fresh["attempt_id"] != row["attempt_id"]
    with pytest.raises(PoolLoginError, match="STALE_REVISION"):
        await env.client.start(UUID(row["id"]), row["revision"], "stale-retry")
    assert env.provider.begin_login.await_count == 2
