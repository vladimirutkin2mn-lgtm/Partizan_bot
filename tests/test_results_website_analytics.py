from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import results_website_analytics as analytics
from app.config import Settings
from app.customer_account import CUSTOMER_ACCOUNT_SESSION_COOKIE
from app.provider_secret_store import PROVIDER_SECRET_NAMESPACE, ProviderSecretStore
from app.runtime_store import MemoryRuntimeStateStore


@pytest.fixture
def workspace(monkeypatch):
    store = MemoryRuntimeStateStore()
    settings = Settings(
        partizan_public_base_url="https://app.example",
        results_ga4_client_id="google-id",
        results_ga4_client_secret="google-secret",
        results_metrica_client_id="yandex-id",
        results_metrica_client_secret="yandex-secret",
        provider_secret_encryption_key=Fernet.generate_key().decode(),
    )
    vault = ProviderSecretStore(store=store, settings=settings)
    monkeypatch.setattr(analytics, "get_settings", lambda: settings)
    monkeypatch.setattr(analytics, "get_runtime_store", lambda: store)
    monkeypatch.setattr(analytics, "ProviderSecretStore", lambda: vault)
    project, product, account = uuid4(), uuid4(), uuid4()

    def access(session, project_id):
        if not session:
            raise HTTPException(401)
        if project_id != project or session != "owner":
            raise HTTPException(403)
        return SimpleNamespace(account_id=account), "project-access"

    monkeypatch.setattr(analytics, "_project_access", access)
    monkeypatch.setattr(
        analytics.customer_funnel_service,
        "get_project_payload",
        lambda project_id, token: {"product_id": str(product)},
    )
    app = FastAPI()
    app.include_router(analytics.router)
    client = TestClient(app, follow_redirects=False)
    client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, "owner")
    return SimpleNamespace(
        client=client,
        project=project,
        base=analytics.BASE.format(project_id=project),
        product=product,
        store=store,
        vault=vault,
        settings=settings,
    )


def begin(ws, provider):
    response = ws.client.post(ws.base + "/authorize", json={"provider": provider})
    assert response.status_code == 200
    params = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    assert params["scope"] == [analytics.SCOPES[provider]]
    assert params["code_challenge_method"] == ["S256"]
    assert params["redirect_uri"] == [
        f"https://app.example/customer/results-analytics/oauth/{provider}/callback"
    ]
    assert "secret" not in response.text and "verifier" not in response.text
    return params["state"][0]


def finish(ws, provider, state):
    return ws.client.get(
        f"/customer/results-analytics/oauth/{provider}/callback",
        params={"state": state, "code": "code"},
    )


@pytest.mark.parametrize("provider,goal", [("ga4", "sign_up"), ("metrica", "27")])
def test_connect_report_refresh_failure_disconnect(workspace, monkeypatch, provider, goal):
    ws = workspace
    outage = False

    current, historical, foreign = uuid4(), uuid4(), uuid4()
    history_experiment = SimpleNamespace(
        product_id=ws.product, distribution_play_id=historical, action_id=uuid4(), id=uuid4()
    )
    current_play = SimpleNamespace(
        id=current, product_id=ws.product, platform=analytics.DistributionPlatform.TELEGRAM
    )
    foreign_play = SimpleNamespace(
        id=foreign, product_id=uuid4(), platform=analytics.DistributionPlatform.INSTAGRAM
    )

    def saved_plays(product_id):
        assert product_id == ws.product
        return SimpleNamespace(plays=[current_play, foreign_play])

    def experiments(product_id):
        assert product_id == ws.product
        return [history_experiment]

    def action(action_id):
        assert action_id == history_experiment.action_id
        return SimpleNamespace(
            experiment_id=history_experiment.id, platform=analytics.DistributionPlatform.REDDIT
        )

    monkeypatch.setattr(analytics.distribution_play_service, "get", saved_plays)
    monkeypatch.setattr(analytics.distribution_execution_service, "list_experiments", experiments)
    monkeypatch.setattr(analytics.distribution_execution_service, "get_action", action)
    report_rows = [
        (None, "telegram", 3),
        (str(current), "community", 5),
        (str(historical), "community", 4),
        (str(foreign), "paid_platform", 2),
        (None, "meta", 1),
    ]

    def request(method, url, **kwargs):
        status, payload = 200, {}
        if url == analytics.TOKEN_URLS[provider]:
            assert kwargs["data"]["code_verifier"]
            payload = {
                "access_token": "private_access",
                "refresh_token": "private_refresh",
                "expires_in": 600,
            }
        elif outage:
            status = 503
        elif provider == "ga4":
            assert kwargs["headers"]["Authorization"] == "Bearer private_access"
            assert url.endswith("/properties/12:runReport")
            query = kwargs["json"]
            filters = [item["filter"] for item in query["dimensionFilter"]["andGroup"]["expressions"]]
            assert {f["fieldName"]: f["stringFilter"]["value"] for f in filters} == {
                "eventName": goal,
                "sessionManualSource": "partizan",
                "sessionManualCampaignName": str(ws.product),
            }
            assert query["dimensions"] == [
                {"name": "sessionManualAdContent"},
                {"name": "sessionManualMedium"},
            ]
            payload = {
                "rowCount": len(report_rows),
                "metricHeaders": [{"name": "eventCount"}],
                "dimensionHeaders": query["dimensions"],
                "rows": [
                    {
                        "dimensionValues": [{"value": content or "(not set)"}, {"value": medium}],
                        "metricValues": [{"value": str(count)}],
                    }
                    for content, medium, count in report_rows
                ],
            }
        elif "/management/" in url:
            assert url.endswith("/counter/12/goal/27")
            payload = {"goal": {"id": 27}}
        else:
            assert method == "GET" and kwargs["headers"]["Authorization"] == "OAuth private_access"
            params = kwargs["params"]
            assert params["metrics"] == "ym:s:goal27reaches"
            assert (
                params["filters"]
                == f"ym:s:lastUTMSource=='partizan' AND ym:s:lastUTMCampaign=='{ws.product}'"
            )
            assert params["dimensions"] == "ym:s:lastUTMContent,ym:s:lastUTMMedium"
            assert params["include_undefined"] == "true"
            payload = {
                "total_rows": len(report_rows),
                "data": [
                    {
                        "dimensions": [{"name": content} if content else None, {"name": medium}],
                        "metrics": [count],
                    }
                    for content, medium, count in report_rows
                ],
            }
        return httpx.Response(status, json=payload, request=httpx.Request(method, url))

    monkeypatch.setattr(analytics.httpx, "request", request)
    assert ws.client.get(ws.base).json()["report"] is None
    state = begin(ws, provider)
    assert (
        finish(ws, provider, state).headers["location"] == f"/workspace?project={ws.project}#/results/connect"
    )
    assert finish(ws, provider, state).status_code == 400
    assert "private_" not in str(ws.store.list_namespace(PROVIDER_SECRET_NAMESPACE))
    assert "private_" not in ws.client.get(ws.base).text
    response = ws.client.put(ws.base, json={"goal": goal, "property_id": "12"})
    assert response.status_code == 200, response.text
    report = response.json()["report"]
    assert report["total"] == 15
    assert {row["source"]: row["count"] for row in report["by_source"]} == {
        "telegram": 8,
        "reddit": 4,
        "unknown": 2,
        "meta": 1,
    }
    outage = True
    assert ws.client.post(ws.base + "/refresh").status_code == 502
    assert ws.client.get(ws.base).json()["report"] == report
    assert ws.client.delete(ws.base).json()["authorized"] is False
    assert ws.store.list_namespace(PROVIDER_SECRET_NAMESPACE) == []
    assert ws.client.get(ws.base).json()["report"] is None


def test_pending_callback_rejects_wrong_provider_changed_state_and_foreign_session(workspace):
    ws = workspace
    state = begin(ws, "ga4")
    assert finish(ws, "metrica", state).status_code == 400
    assert finish(ws, "ga4", state + "a").status_code == 400
    assert finish(ws, "ga4", state + "Ж").status_code == 400
    ws.client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, "outsider")
    assert finish(ws, "ga4", state).status_code == 403
    assert ws.client.get(ws.base).status_code == 403
    ws.client.cookies.clear()
    assert ws.client.delete(ws.base).status_code == 401


def test_unconfigured_provider_is_not_available(workspace):
    ws = workspace
    ws.settings.results_ga4_client_id = None
    assert ws.client.get(ws.base).json()["available_providers"] == ["metrica"]
    assert ws.client.post(ws.base + "/authorize", json={"provider": "ga4"}).status_code == 503
    assert not ws.store.list_namespace(analytics.NAMESPACE)


def test_ga4_zero_attribution_requires_recognized_event_on_selection(monkeypatch):
    known = False

    def report(method, url, *, json, **kwargs):
        scoped = "andGroup" in json["dimensionFilter"]
        rows = (
            []
            if scoped or not known
            else [{"dimensionValues": [{"value": "sign_up"}], "metricValues": [{"value": "7"}]}]
        )
        return {
            "rows": rows,
            "metricHeaders": [{"name": "eventCount"}],
            "dimensionHeaders": [{"name": "eventName"}],
        }

    monkeypatch.setattr(analytics, "_api", report)
    args = ("token", "12", "sign_up", str(uuid4()), "2026-01-01", "2026-01-30")
    with pytest.raises(HTTPException, match="90 days"):
        analytics._ga_report(*args, selecting=True)
    known = True
    assert analytics._ga_report(*args, selecting=True) == []


def test_reauthorization_denial_preserves_last_confirmed_connection(workspace, monkeypatch):
    ws = workspace
    monkeypatch.setattr(analytics, "_api", lambda *args, **kwargs: {"access_token": "credential"})
    assert finish(ws, "metrica", begin(ws, "metrica")).status_code == 303
    state = begin(ws, "ga4")
    response = ws.client.get(
        "/customer/results-analytics/oauth/ga4/callback", params={"state": state, "error": "access_denied"}
    )
    assert response.status_code == 303 and "results_analytics=declined" in response.headers["location"]
    assert ws.client.get(ws.base).json()["provider"] == "metrica"
    state = begin(ws, "ga4")

    def fail(*args, **kwargs):
        raise HTTPException(502)

    monkeypatch.setattr(analytics, "_api", fail)
    response = finish(ws, "ga4", state)
    assert response.status_code == 303 and "results_analytics=failed" in response.headers["location"]
    assert ws.client.get(ws.base).json()["provider"] == "metrica"
