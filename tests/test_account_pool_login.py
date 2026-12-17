"""Offline workflow integration: real state/crypto, synthetic provider only."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.account_pool_login import (
    ATTEMPT_TTL,
    CHECK_COOLDOWN,
    RESEND_COOLDOWN,
    PoolLoginError,
    PoolLoginService,
)
from app.account_pool_store import PoolStore
from app.account_pool_telegram import (
    AuthorizedSession,
    LoginChallenge,
    PasswordRequired,
    TelegramApplication,
    TelegramLoginError,
    VerifiedIdentity,
)
from app.config import Settings
from app.runtime_store import MemoryRuntimeStateStore

SYNTHETIC_PHONE_1 = "+12025550101"
SYNTHETIC_PHONE_2 = "+12025550102"
SYNTHETIC_CODE = "123456"
SYNTHETIC_PASSWORD = "fictional-second-factor-only"
TEMP_SESSION = "synthetic-pending-string-session"
CODE_HASH = "synthetic-telegram-code-hash"
PASSWORD_SESSION = "synthetic-password-stage-session"
READY_SESSION = "synthetic-authorized-string-session"
API_HASH = "1234567890abcdef1234567890abcdef"


class FakeProvider:
    """Deliberately never imports or initializes a real Telegram client."""

    def __init__(self):
        self.calls = Counter()
        self.fail_start = None
        self.fail_code = None
        self.fail_password = None
        self.fail_check = None
        self.code_result = AuthorizedSession(READY_SESSION, 101, None)
        self.password_result = AuthorizedSession(READY_SESSION, 101, None)
        self.check_result = VerifiedIdentity(101)
        self.started = None
        self.release = None

    async def begin_login(self, app, phone):
        self.calls["start"] += 1
        assert phone in (SYNTHETIC_PHONE_1, SYNTHETIC_PHONE_2)
        assert app.roles
        if self.started is not None:
            self.started.set()
            await self.release.wait()
        if self.fail_start:
            raise self.fail_start
        return LoginChallenge(TEMP_SESSION, CODE_HASH)

    async def verify_code(self, app, session, phone, phone_code_hash, code):
        self.calls["code"] += 1
        assert session == TEMP_SESSION
        assert phone_code_hash == CODE_HASH
        assert code == SYNTHETIC_CODE
        if self.fail_code:
            raise self.fail_code
        return self.code_result

    async def verify_password(self, app, session, password, *, phone=None):
        self.calls["password"] += 1
        assert session == PASSWORD_SESSION
        assert password == SYNTHETIC_PASSWORD
        assert phone in (SYNTHETIC_PHONE_1, SYNTHETIC_PHONE_2)
        if self.fail_password:
            raise self.fail_password
        return self.password_result

    async def recheck(self, app, session, *, expected_native_account_id=None):
        self.calls["check"] += 1
        assert session == READY_SESSION
        assert type(expected_native_account_id) is int
        if self.fail_check:
            raise self.fail_check
        return self.check_result


@dataclass
class Clock:
    now: datetime = datetime(2026, 12, 17, 12, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, duration):
        self.now += duration


@dataclass
class Fixture:
    runtime: MemoryRuntimeStateStore
    store: PoolStore
    provider: FakeProvider
    service: PoolLoginService
    clock: Clock
    applications: dict

    def intake(self, phone=SYNTHETIC_PHONE_1, role="PUBLISH"):
        app = self.applications["primary"]
        preview = self.store.import_preview(
            phone, app.name, role, application_revision=app.revision,
        )
        confirmed = self.store.import_confirm(
            phone, app.name, role, preview["preview_hash"], uuid4().hex,
            application_revision=app.revision,
        )
        record = self.store.get_intake(confirmed["imported_intake_ids"][0])
        return self.store.intake_view(record)

    async def begin(self, intake, *, key="first-attempt"):
        return await self.service.start(intake["id"], intake["revision"], key)

    async def code(self, intake):
        return await self.service.verify_code(
            intake["id"], intake["attempt_id"], intake["revision"], SYNTHETIC_CODE,
        )

    async def password(self, intake):
        return await self.service.verify_password(
            intake["id"], intake["attempt_id"], intake["revision"], SYNTHETIC_PASSWORD,
        )

    async def connect(self, phone=SYNTHETIC_PHONE_1, role="PUBLISH"):
        return await self.code(await self.begin(self.intake(phone, role)))


@pytest.fixture
def pool():
    runtime = MemoryRuntimeStateStore()
    settings = Settings(_env_file=None, provider_secret_encryption_key=Fernet.generate_key().decode("ascii"))
    store = PoolStore(runtime, settings=settings)
    provider = FakeProvider()
    clock = Clock()
    applications = {
        "primary": TelegramApplication(
            name="primary", api_id=12345, api_hash=SecretStr(API_HASH),
            roles=frozenset({"PUBLISH", "SEARCH"}),
        ),
        "alternate": TelegramApplication(
            name="alternate", api_id=4242, api_hash=SecretStr(API_HASH),
            roles=frozenset({"SEARCH"}),
        ),
    }
    service = PoolLoginService(store, provider, applications, clock=clock)
    return Fixture(runtime, store, provider, service, clock, applications)


def expect_error(code):
    return pytest.raises(PoolLoginError, match=f"^{code}$")


def assert_secretless(pool, *views):
    """The runtime store contains ciphertext, never supplied credentials."""
    forbidden = (
        SYNTHETIC_PHONE_1, SYNTHETIC_PHONE_2, TEMP_SESSION, CODE_HASH,
        PASSWORD_SESSION, READY_SESSION, SYNTHETIC_PASSWORD, API_HASH,
    )
    for secret in forbidden:
        assert secret not in repr(pool.runtime._payloads)
        assert all(secret not in repr(view) for view in views)
    # Generic six-digit code may coincide with a random encryption substring or
    # an ID; inspect parsed records for exact plaintext values, not ciphertext.
    for row in pool.runtime._payloads.values():
        assert SYNTHETIC_CODE not in row.values()
        assert SYNTHETIC_PASSWORD not in row.values()
    for view in views:
        assert not {"phone_ref", "secret_ref", "challenge_ref", "start_key_hash"} & view.keys()


async def test_two_individually_connected_accounts_and_username_not_required(pool):
    first_intake = pool.intake()
    first = await pool.begin(first_intake)
    assert first["status"] == "CODE_REQUIRED"
    assert first["attempt_id"]
    assert first["revision"] > first_intake["revision"]
    # Same explicit intent is replayed without a second send.
    assert await pool.begin(first_intake) == first
    assert pool.provider.calls["start"] == 1

    connected = await pool.code(first)
    assert connected["status"] == "AUTHORIZED"
    first_session = pool.store.get_session(connected["session_id"])
    assert first_session["native_id"] == 101
    assert first_session["role"] == "PUBLISH"
    assert pool.store.get_intake(first_intake["id"])["challenge_ref"] is None
    assert await pool.begin(first_intake) == connected
    with expect_error("STALE_REVISION"):
        await pool.code(first)
    assert pool.provider.calls["code"] == 1

    pool.provider.code_result = AuthorizedSession(READY_SESSION, 102, "fictional_handle")
    second = await pool.connect(SYNTHETIC_PHONE_2, "SEARCH")
    assert second["status"] == "AUTHORIZED"
    assert second["account_id"] != connected["account_id"]
    assert pool.store.get_session(second["session_id"])["native_id"] == 102
    assert pool.provider.calls == Counter(start=2, code=2)
    assert_secretless(pool, first, connected, second)


async def test_separate_password_step_replaces_encrypted_challenge_and_never_persists_input(pool):
    first = await pool.begin(pool.intake())
    old_ref = pool.store.get_intake(first["id"])["challenge_ref"]
    pool.provider.code_result = PasswordRequired(PASSWORD_SESSION)
    challenge = await pool.code(first)
    assert challenge["status"] == "PASSWORD_REQUIRED"
    new_ref = pool.store.get_intake(first["id"])["challenge_ref"]
    assert new_ref != old_ref
    assert not any(old_ref == key[1] for key in pool.runtime._payloads)
    assert pool.provider.calls["password"] == 0

    pool.provider.fail_password = TelegramLoginError("PASSWORD_INVALID")
    wrong = await pool.password(challenge)
    assert wrong["status"] == "PASSWORD_REQUIRED"
    assert wrong["error_code"] == "PASSWORD_INVALID"
    pool.provider.fail_password = None
    completed = await pool.password(wrong)
    assert completed["status"] == "AUTHORIZED"
    final = pool.store.get_intake(first["id"])
    session = pool.store.get_session(completed["session_id"])
    assert final["challenge_ref"] is None
    assert session["secret_ref"] != new_ref
    assert not any(new_ref == key[1] for key in pool.runtime._payloads)
    assert_secretless(pool, challenge, wrong, completed)


async def test_concurrent_start_reserves_before_provider_and_cannot_send_twice(pool):
    intake = pool.intake()
    pool.provider.started, pool.provider.release = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(pool.begin(intake))
    await asyncio.wait_for(pool.provider.started.wait(), timeout=1)
    persisted = pool.store.get_intake(intake["id"])
    assert persisted["status"] == "STARTING"
    replay = await pool.begin(intake)
    assert replay["status"] == "STARTING"
    with expect_error("STALE_REVISION"):
        await pool.begin(intake, key="different-key")
    with expect_error("ATTEMPT_NOT_STARTABLE"):
        await pool.service.start(intake["id"], persisted["revision"], "different-key")
    pool.provider.release.set()
    result = await task
    assert result["status"] == "CODE_REQUIRED"
    assert pool.provider.calls["start"] == 1


async def test_wrong_attempt_expiry_and_resend_respect_revision_and_TTL(pool):
    pending = await pool.begin(pool.intake())
    with expect_error("ATTEMPT_MISMATCH"):
        await pool.service.verify_code(
            pending["id"], "incorrect-attempt", pending["revision"], SYNTHETIC_CODE,
        )
    pool.clock.advance(ATTEMPT_TTL + timedelta(seconds=1))
    with expect_error("CODE_EXPIRED"):
        await pool.code(pending)
    expired = pool.store.get_intake(pending["id"])
    assert expired["status"] == "EXPIRED"
    assert expired["challenge_ref"] is None
    assert pool.provider.calls["code"] == 0
    replacement = await pool.service.start(expired["id"], expired["revision"], "fresh-attempt")
    assert replacement["attempt_id"] != pending["attempt_id"]
    assert pool.provider.calls["start"] == 2


async def test_code_retry_cap_and_send_rate_limit(pool):
    intake = pool.intake()
    pending = await pool.begin(intake)
    pool.provider.fail_code = TelegramLoginError("CODE_INVALID")
    for _ in range(3):
        pending = await pool.code(pending)
    assert pending["status"] == "RETRY_REQUIRED"
    assert pending["error_code"] == "CODE_INVALID"
    assert pool.store.get_intake(pending["id"])["challenge_ref"] is None
    with expect_error("COOLDOWN"):
        await pool.begin(pending, key="second")
    pool.clock.advance(RESEND_COOLDOWN + timedelta(seconds=1))
    pool.provider.fail_start = TelegramLoginError("PROVIDER_UNAVAILABLE")
    second = await pool.begin(pending, key="second")
    pool.clock.advance(RESEND_COOLDOWN + timedelta(seconds=1))
    third = await pool.begin(second, key="third")
    pool.clock.advance(RESEND_COOLDOWN + timedelta(seconds=1))
    with expect_error("RATE_LIMITED"):
        await pool.begin(third, key="fourth")
    assert pool.provider.calls == Counter(start=3, code=3)


async def test_flood_wait_not_shortened_and_no_alternate_application(pool):
    intake = pool.intake()
    pool.provider.fail_start = TelegramLoginError("FLOOD_WAIT", retry_after=3600)
    failed = await pool.begin(intake)
    assert failed["status"] == "RETRY_REQUIRED"
    assert failed["error_code"] == "FLOOD_WAIT"
    assert pool.provider.calls["start"] == 1
    pool.clock.advance(timedelta(minutes=10))
    with expect_error("COOLDOWN") as err:
        await pool.begin(failed, key="second")
    assert err.value.retry_after >= 3000
    assert pool.provider.calls["start"] == 1


async def test_provider_failure_timeout_and_malformed_identity_are_sanitized(pool):
    intake = pool.intake()
    pool.provider.fail_start = RuntimeError(f"provider payload: {SYNTHETIC_PHONE_1} {TEMP_SESSION}")
    failed = await pool.begin(intake)
    assert failed["status"] == "RETRY_REQUIRED"
    assert failed["error_code"] == "PROVIDER_UNAVAILABLE"
    assert_secretless(pool, failed)

    pool.clock.advance(RESEND_COOLDOWN + timedelta(seconds=1))
    pool.provider.fail_start = None
    pool.provider.started, pool.provider.release = asyncio.Event(), asyncio.Event()
    pool.service.provider_timeout = 0.005
    timed_out = await pool.begin(failed, key="second")
    assert timed_out["status"] == "RETRY_REQUIRED"
    assert timed_out["error_code"] == "PROVIDER_UNAVAILABLE"
    pool.clock.advance(RESEND_COOLDOWN + timedelta(seconds=1))
    pool.provider.started = pool.provider.release = None
    pending = await pool.begin(timed_out, key="third")
    pool.provider.code_result = AuthorizedSession(READY_SESSION, -1, None)
    malformed = await pool.code(pending)
    assert malformed["status"] == "IDENTITY_CONFLICT"
    assert "session_id" not in malformed or not malformed["session_id"]
    assert_secretless(pool, timed_out, malformed)


async def test_native_collision_does_not_overwrite_first_account_or_session(pool):
    first = await pool.connect()
    first_session = pool.store.get_session(first["session_id"])
    # A second submitted phone cannot claim the first account's native identity.
    second = await pool.connect(SYNTHETIC_PHONE_2)
    assert second["status"] == "IDENTITY_CONFLICT"
    assert second["error_code"] == "IDENTITY_CONFLICT"
    assert pool.store.get_session(first["session_id"]) == first_session
    assert pool.store.get_intake(second["id"])["challenge_ref"] is None
    assert_secretless(pool, first, second)


async def test_rechecks_are_role_specific_and_detect_identity_drift(pool):
    publisher = await pool.connect()
    pool.clock.advance(RESEND_COOLDOWN + timedelta(seconds=1))
    searcher = await pool.connect(SYNTHETIC_PHONE_1, "SEARCH")
    assert searcher["account_id"] == publisher["account_id"]
    assert searcher["session_id"] != publisher["session_id"]
    pub_session = pool.store.get_session(publisher["session_id"])
    search_session = pool.store.get_session(searcher["session_id"])
    pool.provider.fail_check = TelegramLoginError("SESSION_REVOKED")
    revoked = await pool.service.recheck(pub_session["id"], pub_session["revision"])
    assert revoked["status"] == "REVOKED"
    assert pool.store.get_session(searcher["session_id"]) == search_session
    assert pool.store.get_session(publisher["session_id"])["secret_ref"] is None

    pool.provider.fail_check = None
    ok = await pool.service.recheck(search_session["id"], search_session["revision"])
    assert ok["status"] == "ACTIVE"
    pool.clock.advance(CHECK_COOLDOWN + timedelta(seconds=1))
    pool.provider.check_result = VerifiedIdentity(999)
    wrong = await pool.service.recheck(ok["session_id"], ok["revision"])
    assert wrong["status"] == "QUARANTINED"
    assert pool.store.get_session(search_session["id"])["secret_ref"] is None
    assert pool.provider.calls["start"] == 2
    assert pool.provider.calls["check"] == 3
    assert_secretless(pool, revoked, ok, wrong)


async def test_application_changes_refuse_previously_bound_login_and_recheck(pool):
    intake = pool.intake()
    pool.service.applications["primary"] = TelegramApplication(
        name="primary", api_id=54321, api_hash=SecretStr(API_HASH),
        roles=frozenset({"PUBLISH", "SEARCH"}),
    )
    with expect_error("APPLICATION_CHANGED"):
        await pool.begin(intake)
    assert not pool.provider.calls
    pool.service.applications["primary"] = pool.applications["primary"]
    connected = await pool.code(await pool.begin(intake))
    session = pool.store.get_session(connected["session_id"])
    del pool.service.applications["primary"]
    with expect_error("APPLICATION_INVALID"):
        await pool.service.recheck(session["id"], session["revision"])
    assert pool.provider.calls == Counter(start=1, code=1)
    assert pool.store.get_session(session["id"]) == session


async def test_uncertain_signin_failure_requires_external_reconciliation(pool):
    first = await pool.begin(pool.intake())
    pool.provider.fail_code = RuntimeError(f"uncertain authentication: {SYNTHETIC_CODE}")
    unresolved = await pool.code(first)
    assert unresolved["status"] == "RECONCILIATION_REQUIRED"
    assert unresolved["error_code"] == "PROVIDER_UNAVAILABLE"
    assert pool.store.get_intake(first["id"])["challenge_ref"] is None
    pool.clock.advance(ATTEMPT_TTL + timedelta(hours=1))
    with expect_error("ATTEMPT_NOT_STARTABLE"):
        await pool.begin(unresolved, key="new-intent")
    assert pool.provider.calls == Counter(start=1, code=1)
    assert_secretless(pool, unresolved)


async def test_recheck_refreshes_username_keeps_native_binding_and_handles_legacy_collision(pool):
    connected = await pool.connect()
    session = pool.store.get_session(connected["session_id"])
    assert pool.store.get_account(connected["account_id"])["status"] == "NEEDS_SETUP"
    pool.provider.check_result = VerifiedIdentity(101, "fictional_handle")
    checked = await pool.service.recheck(session["id"], session["revision"])
    assert checked["username"] == "fictional_handle"
    assert checked["account_status"] == "AUTHORIZED"
    pool.clock.advance(CHECK_COOLDOWN + timedelta(seconds=1))
    pool.provider.check_result = VerifiedIdentity(101, None)
    unset = await pool.service.recheck(checked["session_id"], checked["revision"])
    assert unset["account_status"] == "NEEDS_SETUP"
    assert unset["username"] is None

    pool.clock.advance(CHECK_COOLDOWN + timedelta(seconds=1))
    pool.runtime.put("customer_telegram_connection", "legacy-owned", {
        "telegram_user_id": 101, "status": "ACTIVE",
    })
    legacy_before = pool.runtime.get("customer_telegram_connection", "legacy-owned")
    provider_before = pool.provider.calls.copy()
    rejected = await pool.service.recheck(unset["session_id"], unset["revision"])
    assert pool.provider.calls == provider_before
    assert rejected["status"] == "QUARANTINED"
    assert rejected["error_code"] == "LEGACY_IDENTITY"
    assert pool.runtime.get("customer_telegram_connection", "legacy-owned") == legacy_before
    assert_secretless(pool, checked, unset, rejected)


async def test_concurrent_code_verification_reserves_before_provider_and_replays_never_repeat(pool):
    first = await pool.begin(pool.intake())
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_verifier(*args, **kwargs):
        pool.provider.calls["code"] += 1
        entered.set()
        await release.wait()
        return AuthorizedSession(READY_SESSION, 101, None)

    pool.provider.verify_code = slow_verifier
    task = asyncio.create_task(pool.code(first))
    await asyncio.wait_for(entered.wait(), timeout=1)
    current = pool.store.get_intake(first["id"])
    assert current["status"] == "VERIFYING_CODE"
    with expect_error("STALE_REVISION"):
        await pool.code(first)
    with expect_error("VERIFICATION_NOT_AVAILABLE"):
        await pool.code(pool.store.intake_view(current))
    release.set()
    assert (await task)["status"] == "AUTHORIZED"
    assert pool.provider.calls["code"] == 1


async def test_password_retry_ceiling_and_non_password_stage_cannot_use_password(pool):
    pending = await pool.begin(pool.intake())
    with expect_error("VERIFICATION_NOT_AVAILABLE"):
        await pool.password(pending)
    pool.provider.code_result = PasswordRequired(PASSWORD_SESSION)
    challenge = await pool.code(pending)
    pool.provider.fail_password = TelegramLoginError("PASSWORD_INVALID")
    for _ in range(3):
        challenge = await pool.password(challenge)
    assert challenge["status"] == "RETRY_REQUIRED"
    assert challenge["error_code"] == "PASSWORD_INVALID"
    with expect_error("COOLDOWN"):
        await pool.begin(challenge, key="password-retry")
    assert pool.provider.calls["password"] == 3
    assert_secretless(pool, challenge)


async def test_transient_recheck_keeps_credential_and_requires_explicit_retry(pool):
    connected = await pool.connect()
    session = pool.store.get_session(connected["session_id"])
    secret_ref = session["secret_ref"]
    pool.provider.fail_check = RuntimeError(f"network payload contained {READY_SESSION}")
    failed = await pool.service.recheck(session["id"], session["revision"])
    assert failed["status"] == "CHECK_REQUIRED"
    assert failed["error_code"] == "PROVIDER_UNAVAILABLE"
    assert pool.store.get_session(session["id"])["secret_ref"] == secret_ref
    with expect_error("COOLDOWN"):
        await pool.service.recheck(failed["session_id"], failed["revision"])
    pool.clock.advance(CHECK_COOLDOWN + timedelta(seconds=1))
    pool.provider.fail_check = None
    checked = await pool.service.recheck(failed["session_id"], failed["revision"])
    assert checked["status"] == "ACTIVE"
    assert pool.store.get_session(session["id"])["secret_ref"] == secret_ref
    assert pool.provider.calls == Counter(start=1, code=1, check=2)
    assert_secretless(pool, failed, checked)


async def test_existing_legacy_identity_cannot_be_claimed_in_pool(pool):
    pool.runtime.put("managed_telegram_connection", "existing", {
        "telegram_user_id": 101, "status": "ACTIVE", "session_ref": "legacy-credential-ref",
    })
    legacy_before = pool.runtime.get("managed_telegram_connection", "existing")
    result = await pool.connect()
    assert result["status"] == "IDENTITY_CONFLICT"
    assert result["error_code"] == "LEGACY_IDENTITY"
    assert not pool.store.list_accounts()
    assert pool.runtime.get("managed_telegram_connection", "existing") == legacy_before
    assert_secretless(pool, result)


async def test_same_phone_other_role_cannot_start_while_login_in_flight(pool):
    publisher = pool.intake(SYNTHETIC_PHONE_1, "PUBLISH")
    searcher = pool.intake(SYNTHETIC_PHONE_1, "SEARCH")
    first = await pool.begin(publisher)
    with expect_error("PHONE_LOGIN_IN_PROGRESS"):
        await pool.begin(searcher)
    assert pool.provider.calls["start"] == 1
    completed = await pool.code(first)
    # Once login is resolved and the shared phone cooldown passes, another
    # explicitly selected role can be connected with an independent session.
    pool.clock.advance(RESEND_COOLDOWN + timedelta(seconds=1))
    second = await pool.begin(searcher)
    connected = await pool.code(second)
    assert connected["account_id"] == completed["account_id"]
    assert connected["session_id"] != completed["session_id"]
