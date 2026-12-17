"""P3 HTTP boundary and two synthetic independent Telegram logins."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import app.account_pool_routes as routes
from app.account_pool_store import SESSION_NAMESPACE
from app.account_pool_telegram import AuthorizedSession, LoginChallenge, PasswordRequired, VerifiedIdentity
from app.config import Settings, get_settings
from app.main import app
from app.operator_auth import OPERATOR_KEY_HEADER
from app.runtime_store import MemoryRuntimeStateStore

BASE = "/v1/operator/pool"
KEY = "synthetic-operator-key"
APP_HASH = "a" * 32
FIRST_PHONE = "+12025550101"
SECOND_PHONE = "+12025550102"
CODE = "123456"
PASSWORD = "synthetic-password-not-a-real-credential"


class FakeProvider:
    def __init__(self):
        self.calls = []

    async def begin_login(self, application, phone):
        self.calls.append(("start", application.name, phone))
        n = 1 if phone == FIRST_PHONE else 2
        return LoginChallenge(f"synthetic-pending-session-{n}", f"synthetic-phone-hash-{n}")

    async def verify_code(self, application, session, phone, phone_code_hash, code):
        self.calls.append(("code", application.name, phone))
        assert code == CODE
        n = 1 if phone == FIRST_PHONE else 2
        assert session == f"synthetic-pending-session-{n}"
        assert phone_code_hash == f"synthetic-phone-hash-{n}"
        if n == 2:
            return PasswordRequired("synthetic-password-stage-2")
        return AuthorizedSession("synthetic-authorized-session-1", 810001, "synthetic_first")

    async def verify_password(self, application, session, password, *, phone=None):
        self.calls.append(("password", application.name, phone))
        assert password == PASSWORD
        assert session == "synthetic-password-stage-2"
        return AuthorizedSession("synthetic-authorized-session-2", 810002, None)

    async def recheck(self, application, session, *, expected_native_account_id=None):
        self.calls.append(("recheck", application.name, expected_native_account_id))
        assert session == "synthetic-authorized-session-1"
        return VerifiedIdentity(810001, "synthetic_first")


@pytest.fixture
def boundary(monkeypatch):
    store = MemoryRuntimeStateStore()
    provider = FakeProvider()
    settings = Settings(
        _env_file=None,
        app_env="local",
        operator_auth_required=False,
        operator_api_key=KEY,
        provider_secret_encryption_key=Fernet.generate_key().decode(),
        account_pool_enabled=True,
        account_pool_live_login_enabled=True,
        account_pool_telegram_applications=json.dumps(
            {
                "demo": {"api_id": 12345, "api_hash": APP_HASH, "roles": ["SEARCH", "PUBLISH"]},
                "search_only": {"api_id": 12346, "api_hash": "b" * 32, "roles": ["SEARCH"]},
            }
        ),
        telegram_research_session="synthetic-legacy-research-session",
    )
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "get_runtime_store", lambda: store)
    monkeypatch.setattr(routes, "TelegramLoginProvider", lambda: provider)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    return TestClient(app), store, provider, settings


def _post(client, path, payload, *, key=KEY):
    result = client.post(BASE + path, json=payload, headers={OPERATOR_KEY_HEADER: key})
    assert "no-store" in result.headers.get("Cache-Control", "")
    return result


def _get(client, *, key=KEY):
    result = client.get(BASE, headers={OPERATOR_KEY_HEADER: key})
    assert "no-store" in result.headers.get("Cache-Control", "")
    return result


def _preview(client, text=f"{FIRST_PHONE},First\n{SECOND_PHONE},Second", *, app_name="demo", role="PUBLISH"):
    body = {"text": text, "application": app_name, "role": role}
    response = _post(client, "/import/preview", body)
    assert response.status_code == 200, response.text
    return body, response.json()


def _confirm(client, body, preview, *, key="import-key"):
    result = _post(
        client, "/import", {**body, "preview_hash": preview["preview_hash"], "idempotency_key": key}
    )
    assert result.status_code == 200, result.text
    return result.json()


def _assert_sanitized(value):
    rendered = json.dumps(value, ensure_ascii=False)
    for forbidden in (
        FIRST_PHONE,
        SECOND_PHONE,
        APP_HASH,
        KEY,
        PASSWORD,
        "synthetic-pending-session",
        "synthetic-phone-hash",
        "synthetic-authorized-session",
        "synthetic-password-stage",
        "synthetic-legacy-research-session",
    ):
        assert forbidden not in rendered
    for key in (
        "api_id",
        "api_hash",
        "phone_ref",
        "secret_ref",
        "challenge_ref",
        "native_id",
        "application_revision",
        "ciphertext",
    ):
        assert f'"{key}"' not in rendered


def test_always_requires_strong_operator_key_before_parsing_or_storage(boundary):
    client, store, provider, settings = boundary
    before = deepcopy(store._payloads)
    assert _get(client, key="").status_code == 401
    assert _get(client, key="wrong-key").status_code == 401
    denied = client.post(
        BASE + "/import", content=f'{{"text":"{FIRST_PHONE}', headers={"Content-Type": "application/json"}
    )
    assert denied.status_code == 401
    assert "no-store" in denied.headers["Cache-Control"]
    assert FIRST_PHONE not in denied.text
    assert store._payloads == before and provider.calls == []
    settings.operator_api_key = None
    assert _get(client).status_code == 503
    assert store._payloads == before


def test_flags_fail_closed_and_no_live_provider_instantiated(boundary, monkeypatch):
    client, store, provider, settings = boundary
    before = deepcopy(store._payloads)
    settings.account_pool_enabled = False
    assert _get(client).status_code == 503
    assert (
        _post(
            client, "/import/preview", {"text": FIRST_PHONE, "application": "demo", "role": "PUBLISH"}
        ).status_code
        == 503
    )  # noqa: E501
    assert store._payloads == before
    settings.account_pool_enabled = True
    settings.account_pool_live_login_enabled = False
    body, preview = _preview(client)
    result = _confirm(client, body, preview)
    intake_id = result["imported_intake_ids"][0]
    monkeypatch.setattr(routes, "TelegramLoginProvider", lambda: pytest.fail("provider constructed"))
    blocked = _post(
        client, f"/intakes/{intake_id}/start", {"expected_revision": 0, "idempotency_key": "start"}
    )
    assert blocked.status_code == 503 and blocked.json()["detail"]["code"] == "LIVE_LOGIN_DISABLED"
    assert provider.calls == []


def test_validation_never_echoes_raw_credentials_and_bounds_json(boundary):
    client, store, provider, _ = boundary
    response = _post(
        client,
        f"/intakes/{uuid4()}/verify-password",
        {
            "expected_revision": PASSWORD,
            "attempt_id": "invalid",
            "password": PASSWORD,
            "extra": FIRST_PHONE,
        },
    )
    assert response.status_code == 422
    assert response.json() == {"detail": {"code": "INVALID_REQUEST"}}
    _assert_sanitized(response.json())
    oversized = client.post(
        BASE + "/import/preview",
        content=b"x" * (routes._MAX_BODY + 1),
        headers={OPERATOR_KEY_HEADER: KEY, "Content-Type": "application/json"},
    )
    assert oversized.status_code == 413
    assert "no-store" in oversized.headers["Cache-Control"]
    assert provider.calls == [] and not store._payloads


def test_import_preview_is_pure_and_only_configured_roles_accepted(boundary):
    client, store, provider, _ = boundary
    body, preview = _preview(client)
    assert preview["new_count"] == 2
    assert not store._payloads and provider.calls == []
    _assert_sanitized(preview)
    assert _post(client, "/import/preview", {**body, "application": "search_only"}).status_code == 409
    result = _confirm(client, body, preview)
    assert result["imported_count"] == 2
    assert _confirm(client, body, preview) == result
    _, current = _preview(client)
    assert current["new_count"] == 0 and current["duplicate_count"] == 2
    _assert_sanitized(_get(client).json())
    assert provider.calls == []


def test_legacy_and_two_independent_logins_with_optional_2fa_and_no_public_username(boundary):
    client, store, provider, settings = boundary
    legacy = {
        "project_id": "legacy-test-only",
        "telegram_user_id": 800001,
        "session_secret_ref": "legacy-test-only-session-ref",
        "status": "ACTIVE",
    }
    store.put("customer_telegram_connection", "legacy-project", legacy)
    body, preview = _preview(client)
    _confirm(client, body, preview)
    intakes = {item["label"]: item for item in _get(client).json()["intakes"]}

    def start(label, key):
        intake = intakes[label]
        response = _post(
            client,
            f"/intakes/{intake['id']}/start",
            {
                "expected_revision": intake["revision"],
                "idempotency_key": key,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "CODE_REQUIRED"
        return response.json()

    first = start("First", "start-first")
    second = start("Second", "start-second")
    # Replay and two concurrent-looking requests cannot send another code.
    replay = start("First", "start-first")
    assert replay["attempt_id"] == first["attempt_id"]
    stale = _post(
        client, f"/intakes/{first['id']}/start", {"expected_revision": 0, "idempotency_key": "another"}
    )
    assert stale.status_code == 409
    assert len(provider.calls) == 2

    def verify(row):
        response = _post(
            client,
            f"/intakes/{row['id']}/verify-code",
            {
                "expected_revision": row["revision"],
                "attempt_id": row["attempt_id"],
                "code": CODE,
            },
        )
        assert response.status_code == 200, response.text
        return response.json()

    first = verify(first)
    assert first["status"] == "AUTHORIZED"
    second = verify(second)
    assert second["status"] == "PASSWORD_REQUIRED"
    password = _post(
        client,
        f"/intakes/{second['id']}/verify-password",
        {
            "expected_revision": second["revision"],
            "attempt_id": second["attempt_id"],
            "password": PASSWORD,
        },
    )
    assert password.status_code == 200, password.text
    second = password.json()
    assert second["status"] == "AUTHORIZED"
    pool = _get(client).json()
    assert len(pool["accounts"]) == 2 and len(pool["intakes"]) == 2
    sessions = {item["account_id"]: item for item in pool["accounts"]}
    assert sessions[first["account_id"]]["username"] == "synthetic_first"
    assert sessions[second["account_id"]]["account_status"] == "NEEDS_SETUP"
    assert sessions[second["account_id"]]["username"] is None
    _assert_sanitized(pool)
    _assert_sanitized(first)
    _assert_sanitized(second)
    assert store.get("customer_telegram_connection", "legacy-project") == legacy
    assert settings.telegram_research_session.get_secret_value() == "synthetic-legacy-research-session"

    # Allow an explicit recheck without a new login code; no other row changes.
    session_id = first["session_id"]
    old = store.get(SESSION_NAMESPACE, session_id)
    store.put(
        SESSION_NAMESPACE,
        session_id,
        {**old, "last_checked_at": (datetime.now(UTC) - timedelta(minutes=2)).isoformat()},
    )  # noqa: E501
    second_before = store.get(SESSION_NAMESPACE, second["session_id"])
    check = _post(client, f"/sessions/{session_id}/recheck", {"expected_revision": old["revision"]})
    assert check.status_code == 200, check.text
    assert check.json()["status"] == "ACTIVE"
    assert store.get(SESSION_NAMESPACE, second["session_id"]) == second_before
    assert len([call for call in provider.calls if call[0] == "start"]) == 2
    _assert_sanitized(check.json())
    serialized = repr(store._payloads)
    for secret in (
        FIRST_PHONE,
        SECOND_PHONE,
        PASSWORD,
        "synthetic-password-stage",
        "synthetic-phone-hash",
        "synthetic-authorized-session",
        APP_HASH,
    ):
        assert secret not in serialized


def test_pool_setting_does_not_appear_in_serialized_settings(boundary):
    _, _, _, settings = boundary
    assert "account_pool_telegram_applications" not in settings.model_dump()
    assert APP_HASH not in repr(settings)


def test_application_change_exposes_stale_configuration_and_blocks_login(boundary):
    from pydantic import SecretStr

    client, _, provider, settings = boundary
    body, preview = _preview(client)
    _confirm(client, body, preview)
    assert all(item["application_current"] for item in _get(client).json()["intakes"])
    settings.account_pool_telegram_applications = SecretStr(
        json.dumps(
            {
                "demo": {"api_id": 22222, "api_hash": "c" * 32, "roles": ["PUBLISH"]},
            }
        )
    )
    current = _get(client).json()["intakes"]
    assert all(not item["application_current"] for item in current)
    response = _post(
        client,
        f"/intakes/{current[0]['id']}/start",
        {
            "expected_revision": current[0]["revision"],
            "idempotency_key": "changed-config",
        },
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "APPLICATION_CHANGED"
    assert provider.calls == []
