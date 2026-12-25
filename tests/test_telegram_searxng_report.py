"""Read-only operator report with real session checks and synthetic search evidence."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_telegram_search_requests import bind_search_owner

from app import telegram_searxng_report as report
from app.config import Settings
from app.customer_account import CUSTOMER_ACCOUNT_SESSION_COOKIE, CustomerAccountService
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE as PROJECT
from app.runtime_store import MemoryRuntimeStateStore

PATH = "/operator/diagnostics/searxng"
ATTEMPT = {
    "mode": "manual", "run_id": "501", "engine": "bing", "language": "ru",
    "surface": "CHANNEL", "query_kind": "CHANNEL", "query": 'site:t.me "Книги" канал',
    "started_at": "2026-12-25T22:32:38+00:00", "recorded_at": "2026-12-25T22:32:39+00:00",
    "next_attempt_at": "2026-12-26T00:02:38+00:00", "status": "NO_PUBLIC_LINKS", "http_status": 200,
    "result_count": 10, "found_count": 0, "reserved_count": 0,
    "results": [{"rank": n, "title": f"Книга №{n}", "url": f"https://example.org/books/{n}",
                 "snippet": f"Описание книги {n}", "decisions": [{"reason": "NOT_TELEGRAM"}]}
                for n in range(1, 11)],
}


@pytest.fixture
def env(monkeypatch):
    store, project_id = MemoryRuntimeStateStore(), uuid4()
    store.put(PROJECT, str(project_id), {"id": str(project_id)})
    project = bind_search_owner(store, project_id)
    owner = UUID(project["customer_account_id"])
    settings = Settings(
        workspace_llm_cost_project_id=project_id, workspace_llm_cost_operator_account_id=owner,
    )
    reader = Mock(return_value=[deepcopy(ATTEMPT)])
    monkeypatch.setattr(report, "get_runtime_store", lambda: store)
    monkeypatch.setattr(report, "get_settings", lambda: settings)
    monkeypatch.setattr(report, "read_attempts", reader)
    monkeypatch.setattr(report.pilot, "_PROJECT_ID", str(project_id))
    app = FastAPI()
    app.include_router(report.router)
    client = TestClient(app)
    token = CustomerAccountService(store)._create_session(owner)
    client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, token)
    return SimpleNamespace(client=client, store=store, settings=settings, reader=reader, owner=owner)


def test_operator_can_inspect_all_ten_results_without_a_write(env):
    before = deepcopy(env.store._payloads)
    response = env.client.get(PATH)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/plain")
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    text = response.text
    assert ATTEMPT["query"] in text and "26.12.2026 01:32:38 МСК" in text
    assert "03:02:38 МСК" in text and "HTTP 200" in text and text.count("NOT_TELEGRAM") == 10
    for item in ATTEMPT["results"]:
        assert f'{item["rank"]}. {item["title"]}\n' in text
        assert item["url"] in text and item["snippet"] in text
    env.reader.assert_called_once_with(env.store, owner=env.owner)
    assert env.store._payloads == before
    assert PATH not in env.client.get("/openapi.json").json()["paths"]
    assert env.client.post(PATH).status_code == 405


def test_filters_and_missing_values(env):
    scheduled = dict(ATTEMPT, mode="scheduled", status="ENGINE_BLOCKED", detail="CAPTCHA")
    for field in ("run_id", "query", "results", "result_count", "found_count", "reserved_count"):
        del scheduled[field]
    env.reader.return_value.append(scheduled)
    assert "№501" in env.client.get(PATH + "?run_id=501").text
    text = env.client.get(PATH + "?mode=scheduled").text
    assert "Плановый запрос" in text and "CAPTCHA" in text and "HTTP 200" in text
    assert "Результатов · —" in text and "Фраза · нет данных" in text and ATTEMPT["query"] not in text
    assert env.client.get(PATH + "?offset=1").text == text
    assert env.client.get(PATH + "?mode=manual&offset=1").status_code == 404
    assert env.client.get(PATH + "?run_id=502").status_code == 404
    env.reader.return_value.clear()
    assert env.client.get(PATH).status_code == 404


def test_multiple_decisions_for_one_rank_and_shortening(env):
    env.reader.return_value[0].update(
        query_kind="WEB", truncated=True, results=[{
            "rank": 1, "shortened": True, "url": "https://example.org",
            "decisions": [{"reason": "KNOWN", "url": "https://t.me/books"}, {"reason": "PRIVATE"}],
        }],
    )
    text = env.client.get(PATH).text
    assert "KNOWN" in text and "https://t.me/books" in text and "PRIVATE" in text
    assert "Текст сокращён" in text and "Часть выдачи" in text


@pytest.mark.parametrize("query", [
    "execute=1", "mode=manual&mode=manual", "mode=scheduled&run_id=4", "run_id=0", "run_id=-1",
    "mode=unknown", "offset=32", "offset=-1", "offset=00", "run_id=bad",
])
def test_reject_unexpected_parameters_before_reading_evidence(env, query):
    assert env.client.get(PATH + "?" + query).status_code == 400
    env.reader.assert_not_called()


@pytest.mark.parametrize("condition", [
    "absent", "expired", "forged", "transfer", "disabled", "other_project",
])
def test_requires_live_operator_session_and_exact_project(env, condition):
    if condition == "absent":
        env.client.cookies.clear()
    elif condition == "expired":
        token = env.client.cookies[CUSTOMER_ACCOUNT_SESSION_COOKIE]
        key = CustomerAccountService._session_key(token)
        env.store.put("customer_account_sessions", key, {"expires_at": "2000-01-01T00:00:00Z"})
    elif condition == "forged":
        access_key = f"{env.owner}:{env.settings.workspace_llm_cost_project_id}"
        env.store.put("customer_account_project_access", access_key, {"customer_token": "wrong"})
    elif condition == "transfer":
        env.settings.workspace_llm_cost_operator_account_id = uuid4()
    elif condition == "disabled":
        env.settings.workspace_llm_cost_operator_account_id = None
    else:
        env.settings.workspace_llm_cost_project_id = uuid4()
    before = deepcopy(env.store._payloads)
    response = env.client.get(PATH)
    assert response.status_code in (401, 404) and "no-store" in response.headers["cache-control"]
    assert "Книги" not in response.text and env.store._payloads == before
    env.reader.assert_not_called()
