"""An owner's request queues work. Reads and rejected requests cannot create it."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_autonomous_opportunity_refresh import _mandate
from test_customer_telegram_discovery_routes import _register

from app import customer_live_opportunity_routes as routes
from app.autonomous_opportunity_refresh import AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE as REFRESH
from app.autonomy_schemas import GrowthMandateView
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE as PROJECT
from app.main import app
from app.runtime_store import MemoryRuntimeStateStore, get_runtime_store
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_native_flood_wait import record_research_flood_wait
from app.telegram_search_requests import TelegramSearchRequests

ORIGIN = "https://workspace.test"
HEADERS = {"Origin": ORIGIN, "X-Partizan-Manual-Search": "1"}


@pytest.fixture
def workspace(monkeypatch):
    store = get_runtime_store()
    assert isinstance(store, MemoryRuntimeStateStore)
    monkeypatch.setattr(store, "_payloads", {})
    monkeypatch.setattr(routes.get_settings(), "partizan_public_base_url", ORIGIN)
    client = TestClient(app, base_url=ORIGIN)
    project_id = str(_register(client, "search-owner@example.com").project_id)
    project = store.get(PROJECT, project_id)
    mandate = _mandate()
    product_id = str(mandate.product_id)
    store.put(PROJECT, project_id, {
        **project, "product_id": product_id, "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"}, "telegram_review_policy": "REQUIRE_APPROVAL",
    })
    store.put("growth_mandate", product_id, mandate.model_dump(mode="json"))
    store.put("customer_telegram_connection", project_id, {"status": "ACTIVE", "telegram_user_id": 42})
    now = datetime.now(UTC)
    store.put(REFRESH, product_id, {
        "product_id": product_id, "status": "REFRESHED", "telegram_preflight_project_id": project_id,
        "attempted_at": (now - timedelta(hours=3)).isoformat(),
        "last_success_at": (now - timedelta(hours=2)).isoformat(),
        "next_attempt_at": (now + timedelta(hours=4)).isoformat(),
        "next_attempt_reason": "NORMAL_DISCOVERY_INTERVAL",
    })
    path = f"/customer/workspace/{project_id}/telegram-discovery"
    return SimpleNamespace(
        client=client, store=store, project_id=project_id, product_id=product_id, get=path,
        post=path + "/requests", payload={"request_id": str(uuid4())},
    )


def test_enqueue_is_idempotent_and_progress_is_read_only(workspace):
    w = workspace
    record_research_flood_wait(w.store, 10, now=datetime.now(UTC) - timedelta(hours=1))
    before = deepcopy(w.store._payloads)
    first = w.client.get(w.get)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    assert first.json()["manual_search"]["can_request"]
    assert not first.json()["latest_search"]["manual"]
    assert w.store._payloads == before
    response = w.client.post(w.post, json=w.payload, headers=HEADERS)
    queued = response.json()
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert queued["state"] == "QUEUED" and queued["request_id"] == w.payload["request_id"]
    assert not queued["can_request"]
    assert not {"binding", "owner", "product_id", "mandate"} & queued.keys()
    assert all(w.store._payloads[key] == value for key, value in before.items())
    assert TelegramDiscoveryStageQueue.latest(w.store, w.product_id) is None
    assert w.client.post(w.post, json=w.payload, headers=HEADERS).json() == queued
    before_read = deepcopy(w.store._payloads)
    after = w.client.get(w.get).json()
    assert after["manual_search"] == queued
    assert after["latest_search"] == first.json()["latest_search"]
    assert after["next_refresh_at"] == first.json()["next_refresh_at"]
    assert w.store._payloads == before_read


def test_blocked_search_returns_current_state_without_work(workspace):
    w = workspace
    project = w.store.get(PROJECT, w.project_id)
    w.store.put(PROJECT, w.project_id, {**project, "channel_preferences": {"TELEGRAM": "OFF"}})
    before = deepcopy(w.store._payloads)
    response = w.client.post(w.post, headers=HEADERS, json=w.payload)
    assert response.status_code == 200
    assert not response.json()["can_request"] and response.json()["reason"]
    assert response.json()["state"] != "QUEUED"
    assert w.store._payloads == before


@pytest.mark.parametrize("revoked", [True, False])
def test_worker_rechecks_the_original_grant_without_keeping_a_browser_session(workspace, revoked):
    w = workspace
    assert w.client.post(w.post, json=w.payload, headers=HEADERS).json()["state"] == "QUEUED"
    w.client.cookies.clear()
    if revoked:
        p = w.store.get(PROJECT, w.project_id)
        w.store.put(PROJECT, w.project_id, {**p, "customer_token_hash": "rotated"})
    mandate = GrowthMandateView.model_validate(w.store.get("growth_mandate", w.product_id))
    claimed = TelegramSearchRequests(w.store).claim(mandate, datetime.now(UTC))
    if revoked:
        assert claimed is None
    else:
        assert claimed["state"] == "RUNNING" and claimed["request_id"] == w.payload["request_id"]


def test_only_current_owner_can_read_or_queue(workspace, monkeypatch):
    w = workspace
    forbidden = Mock(side_effect=AssertionError("unauthorized request reached search"))
    monkeypatch.setattr(routes.customer_telegram_discovery_service, "search_requests", forbidden)
    stranger = TestClient(app, base_url=ORIGIN)
    assert stranger.post(w.post, headers=HEADERS, json=w.payload).status_code == 401
    _register(stranger, "search-neighbour@example.com")
    assert stranger.get(w.get).status_code == 403
    assert stranger.post(w.post, headers=HEADERS, json=w.payload).status_code == 403
    project = w.store.get(PROJECT, w.project_id)
    for change, code in (({"customer_token_hash": "revoked"}, 403), ({"deleted_at": "deleted"}, 404)):
        w.store.put(PROJECT, w.project_id, {**project, **change})
        assert w.client.get(w.get).status_code == code
        assert w.client.post(w.post, headers=HEADERS, json=w.payload).status_code == code
    assert not forbidden.mock_calls


def test_request_requires_same_origin_json_and_known_parameters(workspace, monkeypatch):
    w = workspace
    rejected = Mock(side_effect=AssertionError("invalid input reached search"))
    monkeypatch.setattr(routes.customer_telegram_discovery_service.search_requests, "enqueue", rejected)
    before = deepcopy(w.store._payloads)
    for headers in (
        {"Origin": ORIGIN}, {"X-Partizan-Manual-Search": "1"}, {**HEADERS, "Origin": "null"},
        {**HEADERS, "Origin": "https://elsewhere.test"}, {**HEADERS, "Sec-Fetch-Site": "cross-site"},
        {**HEADERS, "Content-Type": "text/plain"}, {**HEADERS, "X-Partizan-Manual-Search": "0"},
    ):
        assert w.client.post(w.post, headers=headers, json=w.payload).status_code == 403
    assert w.client.post(w.post + "?force=1", headers=HEADERS, json=w.payload).status_code == 403
    for payload in ({}, {"request_id": "invalid"}, {**w.payload, "product_id": str(uuid4())},
                    {**w.payload, "joins_allowed": True}, {**w.payload, "force": True},
                    {**w.payload, "source": None}, {**w.payload, "source": ["ALL"]},
                    {**w.payload, "source": "PAID"},
                    {**w.payload, "source": "SEARXNG", "query": "arbitrary"}):
        assert w.client.post(w.post, headers=HEADERS, json=payload).status_code == 422
    rejected.assert_not_called()
    assert w.store._payloads == before


@pytest.mark.parametrize("mode", ["POSTS", "LINKS", "NATIVE", "SIMILAR", "TGSTAT", "SEARXNG", "ALL"])
def test_request_accepts_only_explicit_checks_and_forwards_mode(workspace, mode, monkeypatch):
    w = workspace
    enqueue = Mock(return_value={"state": "QUEUED", "source": mode, "request_id": w.payload["request_id"]})
    monkeypatch.setattr(routes.customer_telegram_discovery_service.search_requests, "enqueue", enqueue)
    response = w.client.post(w.post, headers=HEADERS, json={**w.payload, "source": mode})
    assert response.status_code == 200 and response.json()["source"] == mode
    assert enqueue.call_args.kwargs == {"source": mode}


def test_manual_marker_is_scoped_to_the_completed_search_and_its_owner(workspace):
    w = workspace
    run = {**w.store.get(REFRESH, w.product_id), "manual_search": True}

    def manual(record):
        w.store.put(REFRESH, w.product_id, record)
        return w.client.get(w.get).json()["latest_search"]["manual"]

    assert manual(run)
    assert not manual({**run, "manual_search": "true"})
    assert not manual({**run, "telegram_preflight_project_id": str(uuid4())})
    assert not manual({**run, "product_id": str(uuid4())})
    failed = {**run, "status": "FAILED", "last_completed_search": run, "manual_search": False}
    assert manual(failed)
    assert not manual({
        **failed, "manual_search": True, "last_completed_search": {**run, "manual_search": False},
    })
    other = str(uuid4())
    w.store.put(PROJECT, other, {"id": other, "product_id": w.product_id})
    assert not manual(run)
