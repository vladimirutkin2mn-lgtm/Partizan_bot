"""P5 HTTP authentication, feature gate, sanitization, and no-write boundary."""
from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import project_profile_allocation_routes as routes
from app.config import Settings, get_settings
from app.main import app
from app.operator_auth import OPERATOR_KEY_HEADER
from app.runtime_store import MemoryRuntimeStateStore

HEADERS = {OPERATOR_KEY_HEADER: "test-operator"}


@pytest.fixture
def api(monkeypatch):
    settings = Settings(profile_allocation_preview_enabled=True, operator_api_key="test-operator",
                        operator_auth_required=False)
    store = MemoryRuntimeStateStore()
    project, segment = uuid4(), uuid4()
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(routes, "get_runtime_store", lambda: store)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    url = f"/v1/operator/profile-allocation/{project}/preview"
    payload = {
        "expected_plan_revision": 1, "segment_id": str(segment),
        "language": "en", "market": "US", "formats": ["COMMENT"],
        "candidates": [{"peer_id": 1234567, "kind": "CHANNEL", "peer_type": "CHANNEL",
                        "format": "COMMENT", "post_id": 123456}],
    }
    with TestClient(app) as client:
        yield client, settings, store, url, payload


def test_disabled_and_missing_key_never_read_store(api, monkeypatch):
    client, settings, _, url, payload = api
    monkeypatch.setattr(routes, "get_runtime_store", lambda: pytest.fail("unauthorized read"))
    assert client.post(url, json=payload).status_code == 401
    assert client.post(url, json=payload, headers={OPERATOR_KEY_HEADER: "bad"}).status_code == 401
    settings.profile_allocation_preview_enabled = False
    denied = client.post(url, json=payload, headers=HEADERS)
    assert denied.status_code == 503
    assert denied.json()["detail"]["code"] == "ALLOCATION_PREVIEW_DISABLED"
    settings.operator_api_key = None
    assert client.post(url, json=payload, headers=HEADERS).status_code == 503


def test_validation_does_not_echo_input_and_is_bounded(api, monkeypatch):
    client, _, _, url, payload = api
    monkeypatch.setattr(routes, "get_runtime_store", lambda: pytest.fail("invalid input read"))
    data = {**payload, "native_account_ids": ["must-not-be-reflected"]}
    response = client.post(url, json=data, headers=HEADERS)
    assert response.status_code == 422
    assert "must-not-be-reflected" not in response.text
    assert response.headers["Cache-Control"].startswith("no-store")
    assert client.post(url, content=b"x" * (96 * 1024 + 1), headers=HEADERS).status_code == 413
    # Caller cannot provide permission, strategy revision, budget, capacity,
    # author ID, or an approved standalone theme.
    for key in ("capacity", "permission", "approved_theme", "strategy_revision", "profile_ids"):
        assert client.post(url, json={**payload, key: 1}, headers=HEADERS).status_code == 422


def test_preview_passes_typed_scope_and_uses_no_writes(api, monkeypatch):
    client, _, store, url, payload = api
    before = deepcopy(store._payloads)
    calls = []

    def preview(current_store, settings, **kwargs):
        assert current_store is store
        assert settings.profile_allocation_preview_enabled
        calls.append(kwargs)
        return {"status": "STRATEGY_REVIEW_REQUIRED", "execution_authorized": False,
                "allocation_authorized": False, "plan_revision": 1, "ready_profiles": 0,
                "compatible_profiles": 0, "options": [], "evaluated": 0, "paid_searches": 0}

    monkeypatch.setattr(routes, "preview_profile_allocation", preview)
    response = client.post(url, json=payload, headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["execution_authorized"] is False
    assert len(calls) == 1
    assert str(calls[0]["project_id"]) in url
    assert str(calls[0]["segment_id"]) == payload["segment_id"]
    assert calls[0]["candidates"][0].community.peer_id == 1234567
    assert response.headers["Cache-Control"].startswith("no-store")
    assert store._payloads == before
    for private in ("1234567", payload["segment_id"], str(calls[0]["project_id"]), "test-operator"):
        assert private not in response.text
    # No mutation route is wired.
    assert client.post(url.replace("/preview", "/assign"), json=payload, headers=HEADERS).status_code == 404


def test_backend_exception_is_not_exposed(api, monkeypatch):
    client, _, _, url, payload = api

    def unavailable(*args, **kwargs):
        raise RuntimeError("private session credentials cannot be reflected")

    monkeypatch.setattr(routes, "preview_profile_allocation", unavailable)
    response = client.post(url, json=payload, headers=HEADERS)
    assert response.status_code < 600
    assert response.status_code == 503
    assert "session credentials" not in response.text


def test_stale_snapshot_and_response_allowlist(api, monkeypatch):
    client, _, _, url, payload = api

    def stale(*args, **kwargs):
        raise ValueError("ALLOCATION_SNAPSHOT_CHANGED")

    monkeypatch.setattr(routes, "preview_profile_allocation", stale)
    assert client.post(url, json=payload, headers=HEADERS).status_code == 409

    def unsafe(*args, **kwargs):
        return {"status": "PREVIEW", "native_id": 123456, "execution_authorized": True}

    monkeypatch.setattr(routes, "preview_profile_allocation", unsafe)
    failed = client.post(url, json=payload, headers=HEADERS)
    assert failed.status_code == 503
    assert "123456" not in failed.text
