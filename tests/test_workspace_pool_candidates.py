"""Check enrollment and legacy sender evidence with isolated stores and synthetic sessions."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet

from app import workspace_llm_cost_pilot as pilot
from app import workspace_telegram_pool_grant as grant
from app.account_pool_store import (
    ACCOUNT_NAMESPACE,
    INTAKE_NAMESPACE,
    NATIVE_INDEX_NAMESPACE,
    SESSION_NAMESPACE,
    VAULT_NAMESPACE,
    PoolStore,
)
from app.account_pool_telegram import (
    AuthorizedSession,
    LoginChallenge,
    TelegramLoginError,
    TelegramLoginProvider,
    VerifiedIdentity,
)
from app.community_targets import RESTRICTION_NAMESPACE
from app.config import Settings
from app.customer_account import CUSTOMER_ACCOUNT_NAMESPACE, CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.project_profile_assignments import BINDINGS, MAX_SESSION_AGE, SCOPES
from app.provider_secret_store import TELEGRAM_SESSION_SECRET_PREFIX, ProviderSecretStore
from app.runtime_store import MemoryRuntimeStateStore
from app.workspace_pool_candidates import recheck_stale_candidate, workspace_candidates
from app.workspace_telegram_pool import WorkspaceTelegramPool


@pytest.fixture
def env(monkeypatch):
    store = MemoryRuntimeStateStore()
    settings = Settings(
        _env_file=None, partizan_public_base_url="https://workspace.test",
        telegram_client_publish_provider="telethon", telegram_client_publish_api_id=42,
        telegram_client_publish_api_hash="a" * 32,
        provider_secret_encryption_key=Fernet.generate_key().decode(),
    )
    owner, project, product = (str(uuid4()) for _ in range(3))
    monkeypatch.setattr(pilot, "_PROJECT_ID", project)
    monkeypatch.setattr(pilot, "_PRODUCT_ID", product)
    store.put(CUSTOMER_ACCOUNT_NAMESPACE, owner, {"id": owner, "project_ids": [project]})
    store.put(CUSTOMER_PROJECT_NAMESPACE, project, {
        "id": project, "product_id": product, "customer_account_id": owner,
        "customer_token_hash": sha256(b"test-only").hexdigest(),
    })
    store.put(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{owner}:{project}", {
        "account_id": owner, "project_id": project, "customer_token": "test-only",
    })
    return SimpleNamespace(store=store, settings=settings, owner=owner, project_id=project)


async def seed_candidates(
    store, settings, owner, project, product, *, primary=1001, secondary=1002, now=None,
):
    """Use after registration of a synthetic workspace and pilot scope in the route fixture."""
    owner, project, product = (UUID(str(key)) for key in (owner, project, product))
    when = now or datetime.now(UTC)
    grant._manage(store, settings, "enable-publish-only")
    application = grant.granted_application(store, settings, owner, project)
    secret_store = ProviderSecretStore(store=store, settings=settings)
    secret = secret_store.create_reference(prefix=TELEGRAM_SESSION_SECRET_PREFIX)
    secret_store.put(secret, "old-synthetic-session")
    store.put("customer_telegram_connection", str(project), {
        "project_id": str(project), "status": "ACTIVE", "telegram_user_id": primary,
        "username": "sender_primary", "secret_reference": secret,
        "connected_at": when.isoformat(), "last_verified_at": when.isoformat(),
    })
    identity_id, slot_id = str(uuid4()), str(uuid4())
    store.put("distribution_identity", identity_id, {
        "id": identity_id, "platform": "TELEGRAM", "status": "ACTIVE",
        "profile_config": {
            "publisher_mode": "CLIENT_OWNED", "customer_project_id": str(project),
            "telegram_user_id": primary,
        },
        "eligibility": {"allowed_opportunity_kinds": ["CHANNEL"], "allowed_actions": ["COMMENT"]},
    })
    store.put("campaign_slot", slot_id, {
        "id": slot_id, "product_id": str(product), "platform": "TELEGRAM",
        "distribution_identity_id": identity_id, "status": "ACTIVE",
    })
    provider = AsyncMock(spec=TelegramLoginProvider)
    provider.begin_login.return_value = LoginChallenge("fake-login", "fake-code-digest")
    provider.verify_code.return_value = AuthorizedSession("new-synthetic-session", secondary, "sender_extra")
    provider.recheck.return_value = VerifiedIdentity(secondary, "sender_extra")
    service = WorkspaceTelegramPool(store, settings, owner, project, application, provider)
    service._login.clock = lambda: when
    code = await service.add("+12025550165", "extra-1")
    await service.verify_code(code["id"], code["attempt_id"], code["revision"], "000000")
    return SimpleNamespace(
        provider=provider, service=service, identity_id=identity_id, slot_id=slot_id, now=when,
        intake=store.get(INTAKE_NAMESPACE, code["id"]),
    )


@pytest.fixture
async def setup(env):
    product = env.store.get(CUSTOMER_PROJECT_NAMESPACE, env.project_id)["product_id"]
    s = await seed_candidates(env.store, env.settings, env.owner, env.project_id, product)
    s.args = env.store, env.settings, UUID(env.owner), UUID(env.project_id)
    s.read = lambda: workspace_candidates(*s.args, now=s.now)
    return s


def test_two_independent_senders_without_credentials_or_side_effects(env, setup, monkeypatch):
    before = deepcopy(env.store._payloads)
    monkeypatch.setattr(PoolStore, "read_secret", lambda *_: pytest.fail("must not decrypt"))
    monkeypatch.setattr(ProviderSecretStore, "get", lambda *_: pytest.fail("must not decrypt"))
    snapshot = setup.read()
    assert snapshot.reasons == ()
    assert snapshot.current.identity.native_account_id == 1001
    assert snapshot.current.formats == {"COMMENT"}
    assert snapshot.current.account_id == setup.identity_id
    extra, = snapshot.pool
    assert extra.identity.native_account_id == 1002 and extra.formats is None
    assert extra.account_id == setup.intake["account_id"]
    assert extra.valid_until == setup.now + MAX_SESSION_AGE
    assert env.store._payloads == before
    assert env.settings.account_pool_enabled is False
    assert all(s not in repr(snapshot) for s in ("ciphertext", "customer_token", "phone", "secret_ref"))
    setup.provider.recheck.assert_not_awaited()


def test_scope_is_explicit_and_revocation_invalidates_open_decision(env, setup):
    snapshot = setup.read()
    for owner, project in ((uuid4(), UUID(env.project_id)), (UUID(env.owner), uuid4())):
        result = workspace_candidates(env.store, env.settings, owner, project, now=setup.now)
        assert result.reasons == ("POOL_ACCESS_REQUIRED",) and result.current is None and not result.pool
    grant._manage(env.store, env.settings, "revoke")
    assert not env.store.replace_snapshots([*snapshot.guards, ("test", "draft", None, {"draft": 1})])
    assert not env.store.get("test", "draft")
    assert setup.read().reasons == ("POOL_ACCESS_REQUIRED",)


@pytest.mark.parametrize("case", [
    "stale", "future", "missing_secret", "revoked", "setup", "owner", "role", "busy", "banned",
    "wrong_app", "duplicate", "wrong_native", "wrong_session", "changed_index", "wrong_scope",
])
def test_invalid_pool_account_keeps_first_sender(env, setup, case):
    store = env.store
    intake = setup.intake
    session = store.get(SESSION_NAMESPACE, intake["session_id"])
    account = store.get(ACCOUNT_NAMESPACE, intake["account_id"])
    if case == "stale":
        session["last_checked_at"] = (setup.now - MAX_SESSION_AGE).isoformat()
    if case == "future":
        session["last_checked_at"] = (setup.now + timedelta(minutes=1)).isoformat()
    if case == "missing_secret":
        store.delete(VAULT_NAMESPACE, session["secret_ref"])
    if case == "revoked":
        session["status"] = "REVOKED"
    if case == "setup":
        account.update(username=None, status="NEEDS_SETUP")
    if case == "owner":
        account["ownership"] = "CLIENT"
    if case == "role":
        session["role"] = "SEARCH"
    if case == "busy":
        store.put(BINDINGS, "TELEGRAM:1002", {"project_id": str(uuid4()), "status": "RESERVED"})
    if case == "banned":
        store.put(RESTRICTION_NAMESPACE, "blocked", {
            "account_key": "TELEGRAM:1002", "reason_code": "ACCOUNT_BANNED", "status": "ACTIVE",
        })
    if case == "wrong_app":
        session["application_id"] = "another"
    if case == "duplicate":
        store.put("managed_telegram_connection", str(uuid4()), {"username": "@Sender_extra"})
    if case == "wrong_native":
        session["native_id"] = 1001
    if case == "wrong_session":
        account["session_ids"] = {"PUBLISH": str(uuid4())}
    if case == "changed_index":
        store.put(NATIVE_INDEX_NAMESPACE, "TELEGRAM:1002", {"account_id": str(uuid4())})
    if case == "wrong_scope":
        store.put(INTAKE_NAMESPACE, intake["id"], {**intake, "workspace_scope": str(uuid4())})
    store.put(SESSION_NAMESPACE, session["id"], session)
    store.put(ACCOUNT_NAMESPACE, account["id"], account)
    result = setup.read()
    assert result.current.identity.native_account_id == 1001 and not result.pool and result.reasons
    assert ("POOL_SESSION_RECHECK_REQUIRED" in result.reasons) == (case == "stale")


@pytest.mark.parametrize("case", ["missing", "ambiguous", "expired", "inactive", "paused", "switched"])
def test_missing_sender_never_authorizes_a_replacement(env, setup, case):
    store = env.store
    slot = store.get("campaign_slot", setup.slot_id)
    if case == "missing":
        store.delete("customer_telegram_connection", env.project_id)
    if case == "ambiguous":
        key = str(uuid4())
        store.put("campaign_slot", key, {**slot, "id": key})
    if case == "expired":
        store.put("campaign_slot", setup.slot_id, {**slot, "ends_at": setup.now.isoformat()})
    if case == "inactive":
        store.put("campaign_slot", setup.slot_id, {**slot, "status": "PAUSED"})
    if case == "paused":
        store.put(SCOPES, env.project_id, {"p6_lifecycle_gate": {"disabled": True}})
    if case == "switched":
        row = store.get("customer_telegram_connection", env.project_id)
        store.put("customer_telegram_connection", env.project_id, {**row, "telegram_user_id": 1002})
    result = setup.read()
    assert result.current is None and not result.pool and result.reasons


async def test_recheck_requires_staleness_and_current_permission(env, setup):
    async def refresh(now, consent):
        return await recheck_stale_candidate(
            *setup.args, now=now, still_allowed=consent, provider=setup.provider,
        )

    assert not await refresh(setup.now, lambda: True)
    session = env.store.get(SESSION_NAMESPACE, setup.intake["session_id"])
    session["last_checked_at"] = (setup.now - MAX_SESSION_AGE).isoformat()
    env.store.put(SESSION_NAMESPACE, session["id"], session)
    assert not await refresh(setup.now, lambda: False)
    checks = iter((True, False))
    assert not await refresh(setup.now, lambda: next(checks))
    setup.provider.recheck.assert_not_awaited()
    assert await refresh(setup.now, lambda: True)
    assert workspace_candidates(*setup.args, now=datetime.now(UTC)).pool
    assert not await refresh(datetime.now(UTC), lambda: True)
    setup.provider.recheck.assert_awaited_once()
    setup.provider.begin_login.assert_awaited_once()


async def test_recheck_honors_telegram_pause(env, setup):
    session = env.store.get(SESSION_NAMESPACE, setup.intake["session_id"])
    session["last_checked_at"] = (setup.now - MAX_SESSION_AGE).isoformat()
    env.store.put(SESSION_NAMESPACE, session["id"], session)
    setup.provider.recheck.side_effect = TelegramLoginError("FLOOD_WAIT", 600)
    for _ in range(2):
        assert not await recheck_stale_candidate(
            *setup.args, now=datetime.now(UTC), still_allowed=lambda: True, provider=setup.provider,
        )
    setup.provider.recheck.assert_awaited_once()
    assert not workspace_candidates(*setup.args, now=datetime.now(UTC)).pool


def test_workspace_grant_is_not_p5_inventory_even_if_operator_reuses_application(env, setup):
    from app.project_profile_assignments import ProfileAssignments

    app = grant.granted_application(*setup.args)
    service = ProfileAssignments(env.store, {app.name: app})
    assert service.ready_account(setup.intake["account_id"], "PUBLISH", now=setup.now) is None
    assert service.available_accounts(env.project_id, "PUBLISH", now=setup.now) == ()
    assert setup.read().pool


def test_new_session_revision_invalidates_decision_before_reservation(env, setup):
    snapshot = setup.read()
    key = setup.intake["session_id"]
    row = env.store.get(SESSION_NAMESPACE, key)
    env.store.put(SESSION_NAMESPACE, key, {**row, "revision": row["revision"] + 1})
    assert not env.store.replace_snapshots([*snapshot.guards, ("test", "reserve", None, {"draft": 1})])
    assert not env.store.get("test", "reserve")
    assert setup.read().pool[0].session_revision == row["revision"] + 1


async def test_recheck_declines_if_opt_in_removed_during_session_claim(env, setup):
    session = env.store.get(SESSION_NAMESPACE, setup.intake["session_id"])
    session["last_checked_at"] = (setup.now - MAX_SESSION_AGE).isoformat()
    env.store.put(SESSION_NAMESPACE, session["id"], session)
    checks = iter((True, True, False))
    assert not await recheck_stale_candidate(
        *setup.args, now=setup.now, still_allowed=lambda: next(checks), provider=setup.provider,
    )
    setup.provider.recheck.assert_not_awaited()
    assert env.store.get(SESSION_NAMESPACE, session["id"])["status"] == "CHECK_REQUIRED"


@pytest.mark.parametrize("wait", ["active", "malformed"])
async def test_recheck_respects_per_account_target_probe_wait(env, setup, wait):
    from app.workspace_pool_targets import SENDER_WAIT

    session = env.store.get(SESSION_NAMESPACE, setup.intake["session_id"])
    session["last_checked_at"] = (setup.now - MAX_SESSION_AGE).isoformat()
    env.store.put(SESSION_NAMESPACE, session["id"], session)
    until = (setup.now + timedelta(hours=1)).isoformat() if wait == "active" else "invalid"
    env.store.put(SENDER_WAIT, "TELEGRAM:1002", {"until": until})
    assert not await recheck_stale_candidate(
        *setup.args, now=setup.now, still_allowed=lambda: True, provider=setup.provider,
    )
    setup.provider.recheck.assert_not_awaited()
    assert env.store.get(SESSION_NAMESPACE, session["id"]) == session


def test_legacy_reconnect_invalidates_access_without_changing_the_native_account(env, setup):
    before = setup.read().current
    connection = env.store.get("customer_telegram_connection", env.project_id)
    secret_store = ProviderSecretStore(store=env.store, settings=env.settings)
    secret = secret_store.create_reference(prefix=TELEGRAM_SESSION_SECRET_PREFIX)
    secret_store.put(secret, "replacement-test-only")
    env.store.put("customer_telegram_connection", env.project_id, {**connection, "secret_reference": secret})
    after = setup.read().current
    assert before.identity == after.identity and before.account_id == after.account_id
    assert before.session_revision != after.session_revision
    assert secret not in repr(after)


def test_legacy_sender_allows_only_verified_formats_without_language_lock(env, setup):
    record = env.store.get("distribution_identity", setup.identity_id)
    env.store.put("distribution_identity", setup.identity_id, {
        **record, "eligibility": {"allowed_actions": ["REPLY", "COMMENT"]}, "language": "en",
    })
    assert setup.read().current.formats == {"COMMENT", "DISCUSSION"}
    env.store.put("distribution_identity", setup.identity_id, {
        **record, "eligibility": {}, "language": "ru",
        "profile_config": {**record["profile_config"], "rollout_scope": "CHANNEL_COMMENT_ONLY"},
    })
    assert setup.read().current.formats == {"COMMENT"}


def test_current_sender_double_booked_by_another_project_requires_reconciliation(env, setup):
    connection = env.store.get("customer_telegram_connection", env.project_id)
    other_project = str(uuid4())
    env.store.put("customer_telegram_connection", other_project, {**connection, "project_id": other_project})
    assert setup.read().reasons == ("CURRENT_SENDER_UNAVAILABLE",)
