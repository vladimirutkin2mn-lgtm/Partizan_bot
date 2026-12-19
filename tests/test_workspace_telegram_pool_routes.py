"""End-to-end pilot permissions, using a real Partizan cookie and synthetic Telegram calls."""

import asyncio
import sys
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import workspace_llm_cost_pilot as pilot
from app import workspace_telegram_pool_grant as grant
from app import workspace_telegram_pool_routes as routes
from app.account_pool_store import ACCOUNT_NAMESPACE, INTAKE_NAMESPACE, SESSION_NAMESPACE
from app.account_pool_telegram import AuthorizedSession, LoginChallenge, PasswordRequired
from app.config import Settings, get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE,
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
)
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import CustomerPreviewRequest
from app.main import app
from app.project_profile_assignments import BINDINGS
from app.runtime_store import MemoryRuntimeStateStore, get_runtime_store

ORIGIN = "https://workspace.test"
RELEASE = "1" * 40
HEADERS = {"Origin": ORIGIN, "X-Partizan-Workspace-Pool": "1"}
PHONE = "+12025550137"
PASSWORD = "synthetic-2FA-test-only"
CODE = "281306975"
ADD = {"phone": PHONE, "idempotency_key": "synthetic-phone-request"}
LEGACY = "customer_telegram_connection"


class Provider:
    def __init__(self):
        self.calls = []

    async def begin_login(self, application, phone):
        self.calls.append("start")
        assert application.roles == {"PUBLISH"} and phone == PHONE
        return LoginChallenge("private-challenge", "private-digest")

    async def verify_code(self, application, session, phone, phone_code_hash, code):
        self.calls.append("code")
        assert session == "private-challenge" and phone_code_hash == "private-digest"
        assert code == CODE
        return PasswordRequired("private-second-stage")

    async def verify_password(self, application, session, password, *, phone=None):
        self.calls.append("password")
        assert password == PASSWORD and session == "private-second-stage"
        return AuthorizedSession("private-session", 908002, "synthetic_new")


def register(client):
    preview = asyncio.run(customer_funnel_service.create_smart_preview(CustomerPreviewRequest(
        brief="Scheduling meetings for freelancers and agencies.",
        market="United States", goal="Find paying customers", budget_usd=100,
    )))
    result = client.post("/customer/account/register", json={
        "email": f"{uuid4().hex}@example.com", "password": "test-password-only",
        "project_id": str(preview.project_id), "customer_token": preview.customer_token,
    })
    assert result.status_code == 200
    return str(preview.project_id), result.json()["account_id"]


@pytest.fixture
def env(monkeypatch):
    store = get_runtime_store()
    assert isinstance(store, MemoryRuntimeStateStore)
    monkeypatch.setattr(store, "_payloads", {})
    client = TestClient(app, base_url=ORIGIN, headers=HEADERS)
    project_id, owner = register(client)
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, project_id)
    monkeypatch.setattr(pilot, "_PROJECT_ID", project_id)
    monkeypatch.setattr(pilot, "_PRODUCT_ID", project["product_id"])
    settings = Settings(
        _env_file=None, app_env="production", runtime_storage="database", partizan_release_sha=RELEASE,
        partizan_public_base_url=ORIGIN, telegram_client_publish_provider="telethon",
        telegram_client_publish_api_id=321457, telegram_client_publish_api_hash="a" * 32,
        provider_secret_encryption_key=Fernet.generate_key().decode(),
    )
    provider = Provider()
    for module in (grant, routes):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
        monkeypatch.setattr(module, "get_runtime_store", lambda: store)
    monkeypatch.setattr(routes, "TelegramLoginProvider", lambda: provider)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    workspace = f"/customer/workspace/{project_id}"
    return SimpleNamespace(
        client=client, store=store, settings=settings, provider=provider, workspace=workspace,
        path=workspace + "/telegram-pool", owner=owner, project_id=project_id,
    )


def enable(env):
    assert grant._manage(env.store, env.settings, "enable-publish-only") == "enabled"


def test_registration_is_a_separate_revocable_server_grant(env):
    client, path = env.client, env.path
    assert client.get(env.workspace).json()["telegram_pool_available"] is False
    assert client.get(path).status_code == 404
    assert client.post(path + "/start", json=ADD).status_code == 404
    enable(env)
    assert client.get(env.workspace).json()["telegram_pool_available"] is True
    assert client.get(path).json() == {"accounts": []}
    assert env.settings.account_pool_enabled is env.settings.account_pool_live_login_enabled is False
    assert client.get("/v1/operator/pool").status_code != 200
    assert grant._manage(env.store, env.settings, "revoke") == "disabled"
    assert client.get(env.workspace).json()["telegram_pool_available"] is False
    assert client.post(path + "/start", json=ADD).status_code == 404
    assert not env.provider.calls


def test_cookie_owner_project_access_and_current_grant_all_required(env):
    enable(env)
    stranger = TestClient(app, base_url=ORIGIN, headers=HEADERS)
    assert stranger.get(env.path).status_code == 401
    another, _ = register(stranger)
    assert stranger.post(env.path + "/start", json=ADD).status_code == 404
    assert stranger.get(f"/customer/workspace/{another}/telegram-pool").status_code == 404
    assert stranger.get(f"/customer/workspace/{another}").json()["telegram_pool_available"] is False
    original = env.store.get(grant.GRANTS, env.project_id)
    env.store.put(grant.GRANTS, env.project_id, {**original, "owner_id": str(uuid4())})
    assert env.client.get(env.path).status_code == 404
    with pytest.raises(ValueError):
        enable(env)
    env.store.put(grant.GRANTS, env.project_id, original)
    env.store.delete(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{env.owner}:{env.project_id}")
    assert env.client.post(env.path + "/start", json=ADD).status_code == 404
    assert not env.provider.calls


def test_same_origin_json_only_and_no_reflected_request_fields(env, caplog):
    enable(env)
    client, path = env.client, env.path + "/start"
    for headers in (
        {"origin": "https://elsewhere.test"}, {"origin": "null"}, {"sec-fetch-site": "cross-site"},
        {"x-partizan-workspace-pool": "0"}, {"content-type": "text/plain"},
    ):
        assert client.post(path, headers=headers, json=ADD).status_code == 403
    other = TestClient(app, base_url=ORIGIN)
    other.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, client.cookies.get(CUSTOMER_ACCOUNT_SESSION_COOKIE))
    assert other.post(path, headers={"X-Partizan-Workspace-Pool": "1"}, json=ADD).status_code == 403
    assert client.post(path + "?mode=batch", json=ADD).status_code == 403
    assert client.post(path, json={"phone": "a" * 5000}).status_code == 413
    for payload in (
        {**ADD, "application": "demo"}, {**ADD, "role": "SEARCH"}, {**ADD, "password": PASSWORD},
        {**ADD, "phone": PHONE + "\n" + PHONE},
    ):
        response = client.post(path, json=payload)
        assert response.status_code == 422
        assert response.json() == {"detail": {"code": "INVALID_REQUEST"}}
        assert "no-store" in response.headers["Cache-Control"]
    assert PHONE not in caplog.text and PASSWORD not in caplog.text
    assert not env.provider.calls


def test_phone_code_password_resume_without_replacing_active_sender_or_granting_execution(env, caplog):
    enable(env)
    legacy = {"native_account_id": 908001, "username": "synthetic_first", "session_ref": "untouched"}
    env.store.put(LEGACY, env.project_id, legacy)
    before = env.store.get(CUSTOMER_PROJECT_NAMESPACE, env.project_id)
    client, path = env.client, env.path
    responses = []

    def post(action, payload):
        response = client.post(path + action, json=payload)
        assert response.status_code == 200, response.text
        responses.append(response)
        return response.json()

    row = post("/start", ADD)
    assert row["status"] == "CODE_REQUIRED"
    assert post("/start", ADD) == row
    assert client.get(path).json() == {"accounts": [row]}
    ref = "/" + row["id"]
    code = {"attempt_id": row["attempt_id"], "expected_revision": row["revision"], "code": CODE}
    assert client.post(path + f"/{uuid4()}/verify-code", json=code).status_code == 404
    row = post(ref + "/verify-code", code)
    assert row["status"] == "PASSWORD_REQUIRED"
    password = {"attempt_id": row["attempt_id"], "expected_revision": row["revision"], "password": PASSWORD}
    grant._manage(env.store, env.settings, "revoke")
    assert client.post(path + ref + "/verify-password", json=password).status_code == 404
    enable(env)
    assert client.get(path).json() == {"accounts": [row]}
    row = post(ref + "/verify-password", password)
    assert row["status"] == "AUTHORIZED" and row["session_status"] == "ACTIVE"
    assert row["username"] == "synthetic_new"
    assert row["attempt_id"] is None and row["phone_mask"].endswith(PHONE[-4:])
    responses.append(client.get(path))
    assert responses[-1].json() == {"accounts": [row]}
    assert env.provider.calls == ["start", "code", "password"]
    assert env.store.get(LEGACY, env.project_id) == legacy
    assert env.store.get(CUSTOMER_PROJECT_NAMESPACE, env.project_id) == before
    assert not env.store.list_namespace(BINDINGS)
    assert len(env.store.list_namespace(ACCOUNT_NAMESPACE)) == 1
    assert env.store.list_namespace(SESSION_NAMESPACE)[0]["role"] == "PUBLISH"
    assert all("no-store" in response.headers["Cache-Control"] for response in responses)
    output = caplog.text + "".join(response.text for response in responses)
    for value in (PHONE, PASSWORD, CODE, "private-", "session_ref", "native_id", "application_revision"):
        assert value not in output


def test_grant_cli_checks_release_does_not_disclose_configuration_and_can_revoke(env, monkeypatch, capsys):
    def run(action, expected_output, status=0, sha=RELEASE):
        monkeypatch.setattr(sys, "argv", ["grant", "--action", action, "--expected-release", sha])
        assert grant.main() == status
        captured = capsys.readouterr()
        assert captured.out == expected_output + "\n" and captured.err == ""

    run("enable-publish-only", "unavailable", 2, sha="a" * 40)
    run("status", "disabled")
    env.settings.telegram_client_publish_api_hash = None
    run("enable-publish-only", "unavailable", 2)
    env.settings.telegram_client_publish_api_hash = SecretStr("b" * 32)
    run("enable-publish-only", "enabled")
    run("status", "enabled")
    env.settings.telegram_client_publish_api_hash = SecretStr("c" * 32)
    assert not grant.pool_available(env.settings, UUID(env.owner), UUID(env.project_id))
    run("enable-publish-only", "unavailable", 2)
    env.settings.provider_secret_encryption_key = None
    run("revoke", "disabled")
    assert not env.store.list_namespace(INTAKE_NAMESPACE)
    assert not env.provider.calls
