"""The pilot owner can inspect saved observations without touching workspace or session state."""

from base64 import b64encode
from copy import deepcopy
from datetime import UTC
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app import customer_account_routes as routes
from app import telegram_search_shadow as shadow
from app import workspace_llm_cost_pilot as pilot
from app.config import Settings, get_settings
from app.customer_account import (
    CUSTOMER_ACCOUNT_NAMESPACE,
    CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE,
    CUSTOMER_ACCOUNT_SESSION_COOKIE,
    CUSTOMER_ACCOUNT_SESSION_NAMESPACE,
    CustomerAccountService,
)
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.main import app
from app.runtime_store import MemoryRuntimeStateStore


@pytest.fixture
def env(monkeypatch):
    store = MemoryRuntimeStateStore()
    account = CustomerAccountService(store)
    owner, key, product = uuid4(), str(uuid4()), str(uuid4())
    monkeypatch.setattr(pilot, "_PROJECT_ID", key)
    monkeypatch.setattr(pilot, "_PRODUCT_ID", product)
    monkeypatch.setattr(routes, "customer_account_service", account)
    monkeypatch.setattr(routes, "get_runtime_store", lambda: store)
    settings = Settings(
        _env_file=None, app_env="production", workspace_llm_cost_project_id=UUID(key),
        workspace_llm_cost_operator_account_id=owner,
    )
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    token = "synthetic-private-access"
    store.put(CUSTOMER_PROJECT_NAMESPACE, key, {
        "id": key, "product_id": product, "customer_account_id": str(owner), "status": "UNLOCKED",
        "customer_token_hash": sha256(token.encode()).hexdigest(),
    })
    store.put(CUSTOMER_ACCOUNT_NAMESPACE, str(owner), {"id": str(owner), "project_ids": [key]})
    store.put(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{owner}:{key}", {
        "account_id": str(owner), "project_id": key, "customer_token": token,
    })
    session = account._create_session(owner)
    client = TestClient(app, base_url="https://workspace.test")
    client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, session)
    read = []
    data = {
        "status": "OK", "objective": "NEW_COMMUNITIES", "release": "ba62cac3",
        "start": "2026-12-28T16:00:00Z", "end": "2027-01-04T16:00:00Z",
        "rows": [{"stage": "ADAPTIVE", "a": "WAIT", "b": "ADAPT", "reason": "EXPAND",
                  "extra": "<script>private</script>", "channels": 1, "groups": 0, "communities": 1}],
    }

    def report(source, *, now):
        read.append((source, now.tzinfo))
        return data

    monkeypatch.setattr(shadow, "private_observation_report", report)
    return SimpleNamespace(
        store=store, settings=settings, key=key, owner=owner, session=session,
        client=client, read=read, data=data, account=account,
        url=f"/customer/workspace/{key}/telegram-search-observation",
    )


def test_only_the_signed_in_owner_gets_a_private_read_only_page(env):
    before = deepcopy(env.store._payloads)
    page = env.client.get(env.url)
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "Расширение базы Telegram" in page.text and "Ещё один раунд" in page.text
    assert "28.12.2026 19:00" in page.text and "04.01.2027 19:00" in page.text
    secrets = ("<script", "private", env.key, env.session, str(env.owner))
    assert all(secret not in page.text for secret in secrets)
    assert page.headers["cache-control"] == "private, no-store"
    assert page.headers["referrer-policy"] == "no-referrer" and page.headers["x-frame-options"] == "DENY"
    csp = page.headers["content-security-policy"]
    css = page.text.split("<style>")[1].split("</style>")[0]
    assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
    assert "sha256-" + b64encode(sha256(css.encode()).digest()).decode() in csp
    assert env.read == [(env.store, UTC)] and env.store._payloads == before
    assert env.client.post(env.url).status_code == 405
    assert not any("telegram-search-observation" in path for path in app.openapi()["paths"])


@pytest.mark.parametrize(("state", "label"), [
    ("FINISHED", "Наблюдение завершено"),
    ("OTHER_RELEASE", "Версия изменилась"),
    ("STOPPED", "Запись остановлена"),
])
def test_preserve_evidence_when_the_window_ends(env, state, label):
    env.data["status"] = state
    page = env.client.get(env.url)
    assert page.status_code == 200 and label in page.text and "Ещё один раунд" in page.text


@pytest.mark.parametrize("change", [
    "anonymous", "expired", "stranger", "wrong_url", "operator", "settings", "product", "archive",
    "paused", "owner", "account", "access", "invalid_token",
])
def test_invalid_scope_never_reads_the_journal(env, change):
    key, owner = env.key, str(env.owner)
    url = env.url
    if change == "anonymous":
        env.client.cookies.clear()
    elif change == "stranger":
        other = uuid4()
        env.store.put(CUSTOMER_ACCOUNT_NAMESPACE, str(other), {"id": str(other), "project_ids": [key]})
        env.client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, env.account._create_session(other))
    elif change == "wrong_url":
        url = url.replace(key, str(uuid4()))
    elif change == "operator":
        env.settings.workspace_llm_cost_operator_account_id = uuid4()
    elif change == "settings":
        env.settings.workspace_llm_cost_project_id = None
    else:
        grant = CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{owner}:{key}"
        session = CUSTOMER_ACCOUNT_SESSION_NAMESPACE, env.account._session_key(env.session)
        project = CUSTOMER_PROJECT_NAMESPACE, key
        record, patch = {
            "expired": (session, {"expires_at": "2020-01-01T00:00:00Z"}),
            "product": (project, {"product_id": str(uuid4())}),
            "archive": (project, {"archived_at": "2026-12-28"}),
            "paused": (project, {"status": "PAUSED"}),
            "owner": (project, {"customer_account_id": str(uuid4())}),
            "account": ((CUSTOMER_ACCOUNT_NAMESPACE, owner), {"project_ids": []}),
            "access": (grant, {"account_id": str(uuid4())}),
            "invalid_token": (grant, {"customer_token": "stale"}),
        }[change]
        env.store.put(*record, {**env.store.get(*record), **patch})
    before = deepcopy(env.store._payloads)
    result = env.client.get(url)
    assert result.status_code == (401 if change in {"anonymous", "expired"} else 404)
    assert "no-store" in result.headers["cache-control"] and "ba62cac3" not in result.text
    assert not env.read and env.store._payloads == before


@pytest.mark.parametrize("change", ["unavailable", "missing", "revoked"])
def test_no_disclosure_if_report_missing_or_access_changes_during_read(monkeypatch, env, change):
    def read(store, *, now):
        if change == "revoked":
            store.delete(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{env.owner}:{env.key}")
            return env.data
        return None if change == "missing" else {"status": "UNAVAILABLE"}

    monkeypatch.setattr(shadow, "private_observation_report", read)
    response = env.client.get(env.url)
    assert response.status_code == 404 and "ba62cac3" not in response.text
