from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import CustomerPreviewRequest
from app.main import app
from app.runtime_store import get_runtime_store


def register_owner() -> tuple[TestClient, str]:
    preview = customer_funnel_service.create_preview(
        CustomerPreviewRequest(
            brief="An online bookkeeping tool for independent designers.",
            market="United States",
            website_url="https://example.com",
            goal="Get paying customers",
            budget_usd=100,
        )
    )
    client = TestClient(app)
    project_id = str(preview.project_id)
    response = client.post(
        "/customer/account/register",
        json={
            "email": f"results-{uuid4().hex}@example.com",
            "password": "test-integration-password",
            "project_id": project_id,
            "customer_token": preview.customer_token,
        },
    )
    assert response.status_code == 200
    return client, project_id


@pytest.fixture
def owner(monkeypatch):
    settings = Settings(_env_file=None, operator_auth_required=True)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    client, project_id = register_owner()
    product_id = str(uuid4())
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, project_id)
    store.put(CUSTOMER_PROJECT_NAMESPACE, project_id, dict(project, product_id=product_id))
    return client, f"/customer/workspace/{project_id}/results-connection", product_id


def test_results_connection_requires_project_owner(owner):
    client, path, _ = owner
    assert client.get(path).json()["status"] == "not_connected"
    guest = TestClient(app)
    other, _ = register_owner()
    for visitor, expected in ((guest, 401), (other, 403)):
        assert visitor.get(path).status_code == expected
        assert visitor.put(path, json={"asset_type": "website", "event_type": "PAID"}).status_code == expected
        assert visitor.post(path + "/key", json={}).status_code == expected


def test_owner_can_prove_then_change_a_goal_without_campaign_or_operator_access(owner):
    client, path, product_id = owner
    target = {"asset_type": "website", "event_type": "SIGNUP"}
    initial = client.put(path, json=target).json()
    assert initial["status"] == "awaiting_test"
    assert product_id in initial["test_url"]
    issue = client.post(path + "/key", json={})
    assert issue.status_code == 200
    assert issue.headers["cache-control"] == "no-store"
    secret = issue.json()["event_key"]
    assert secret not in client.get(path).text
    assert client.post(path + "/key", json={}).status_code == 409
    credentials = {"X-Partizan-Event-Key": secret}
    sender = TestClient(app)
    receipt = {"event_id": str(uuid4()), "event_type": "SIGNUP"}
    assert sender.post(initial["test_url"], json=receipt).status_code == 401
    first = sender.post(initial["test_url"], headers=credentials, json=receipt)
    assert first.status_code == 200, first.text
    repeated = sender.post(initial["test_url"], headers=credentials, json=receipt)
    assert repeated.json()["verified_at"] == first.json()["verified_at"]
    checked = client.get(path).json()
    assert checked["status"] == "verified"
    assert checked["last_live_at"] is None
    assert client.put(path, json=target).json()["status"] == "verified"
    assert client.put(path, json=dict(target, event_type="PAID")).json()["status"] == "awaiting_test"
    assert sender.post(initial["test_url"], json=receipt, headers=credentials).status_code == 409
    issue = client.post(path + "/key", json={"replace": True})
    assert issue.status_code == 200
    receipt["event_type"] = "PAID"
    assert sender.post(initial["test_url"], json=receipt, headers=credentials).status_code == 401
    credentials = {"X-Partizan-Event-Key": issue.json()["event_key"]}
    assert sender.post(initial["test_url"], headers=credentials, json=receipt).status_code == 200


def test_project_without_product_can_see_results_setup():
    client, project_id = register_owner()
    path = f"/customer/workspace/{project_id}/results-connection"
    assert client.get(path).json()["product_id"] is None
    assert client.put(path, json={"asset_type": "website", "event_type": "SIGNUP"}).status_code == 409
    assert client.post(path + "/key", json={}).status_code == 409
