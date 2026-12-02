from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import CustomerPreviewRequest
from app.distribution_execution_service import distribution_execution_service
from app.main import app
from app.publication_ratings import rating_examples
from app.runtime_store import get_runtime_store


def register_owner():
    client = TestClient(app)
    project = customer_funnel_service.create_preview(
        CustomerPreviewRequest(
            brief="A subscription product for a Telegram community.",
            website_url="https://example.com",
            market="United States",
            goal="Find customers",
            budget_usd=200,
        )
    )
    response = client.post(
        "/customer/account/register",
        json={
            "email": f"ratings-{uuid4()}@example.com",
            "password": "a-test-42-password",
            "project_id": str(project.project_id),
            "customer_token": project.customer_token,
        },
    )
    assert response.status_code == 200
    store = get_runtime_store()
    current = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project.project_id))
    product = uuid4()
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(project.project_id), {**current, "product_id": str(product)})
    return client, project.project_id, product


@pytest.fixture
def owner():
    yield register_owner()
    distribution_execution_service.reset()


def published(product, *, status="EXECUTED", text="The published comment", action_type="COMMENT"):
    store = get_runtime_store()
    action_id, experiment_id = uuid4(), uuid4()
    action = {
        "id": str(action_id),
        "experiment_id": str(experiment_id),
        "platform": "TELEGRAM",
        "status": status,
        "executed_at": datetime.now(UTC).isoformat(),
        "content_text": text,
        "action_type": action_type,
    }
    store.put("distribution_action", str(action_id), action)
    store.put(
        "distribution_experiment",
        str(experiment_id),
        {
            "id": str(experiment_id),
            "product_id": str(product),
            "action_id": str(action_id),
        },
    )
    return str(action_id)


def route(project_id, action_id):
    return f"/customer/workspace/{project_id}/publications/{action_id}/rating"


def test_rate_edit_and_retry_by_version(owner):
    client, project_id, product = owner
    action_id = published(product)
    url = route(project_id, action_id)
    initial = client.get(url).json()
    assert initial["rating"] is None
    payload = {
        "verdict": "down",
        "comment": "Too formal",
        "suggested_text": "Could we try this?",
        "expected_revision": None,
        "content_version": initial["content_version"],
    }
    first = client.put(url, json=payload).json()
    assert first["content_text"] == initial["content_text"] == "The published comment"
    assert first["rating"]["verdict"] == "down"
    assert client.put(url, json=payload).json() == first
    assert client.get(url).json() == first
    assert client.put(url, json={**payload, "verdict": "up"}).status_code == 409
    second = client.put(
        url,
        json={
            **payload,
            "expected_revision": first["rating"]["revision"],
            "verdict": "up",
        },
    ).json()["rating"]
    assert second["revision"] != first["rating"]["revision"]
    used = rating_examples(project_id, product, "TELEGRAM", "COMMENT")
    assert len(used) == 1
    assert used[0]["action_id"] == action_id and used[0]["revision"] == second["revision"]
    assert used[0]["text"] == "The published comment" and used[0]["suggested_text"] == "Could we try this?"

    action = get_runtime_store().get("distribution_action", action_id)
    get_runtime_store().put("distribution_action", action_id, {**action, "content_text": "An updated text"})
    assert client.put(url, json=payload).status_code == 409
    assert client.get(url).json()["rating"] is None
    assert rating_examples(project_id, product, "TELEGRAM", "COMMENT") == []


def test_requires_owner_and_positive_publication_evidence(owner):
    client, project_id, product = owner
    action_id = published(product)
    url = route(project_id, action_id)
    assert TestClient(app).get(url).status_code == 401
    outsider, _, _ = register_owner()
    assert outsider.get(url).status_code == 403
    assert client.get(route(project_id, published(uuid4()))).status_code == 404
    assert client.get(route(project_id, published(product, status="PREPARED"))).status_code == 404
    assert client.get(route(project_id, published(product, text="   "))).status_code == 404
    store = get_runtime_store()
    receipt_namespace = "customer_telegram_publish_receipt"
    store.put(receipt_namespace, action_id, {"outcome": "FAILED"})
    assert client.get(url).status_code == 404
    store.put(receipt_namespace, action_id, {"outcome": "EXECUTED"})
    assert client.get(url).status_code == 404
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    store.put(receipt_namespace, action_id, {"outcome": "EXECUTED", "published_at": future})
    assert client.get(url).status_code == 404
    store.put(
        receipt_namespace, action_id, {"outcome": "EXECUTED", "published_at": datetime.now(UTC).isoformat()}
    )
    assert client.get(url).status_code == 200


def test_recent_examples_stay_within_one_project_and_surface(owner):
    client, project_id, product = owner
    ids = []
    for i in range(5):
        action_id = published(product, text=f"Message {i}")
        url = route(project_id, action_id)
        version = client.get(url).json()["content_version"]
        assert (
            client.put(
                url,
                json={
                    "verdict": "up",
                    "expected_revision": None,
                    "content_version": version,
                },
            ).status_code
            == 200
        )
        ids.append(action_id)
    result = rating_examples(None, product, "TELEGRAM", "COMMENT")
    assert [entry["action_id"] for entry in result] == list(reversed(ids[1:]))
    assert rating_examples(project_id, uuid4(), "TELEGRAM", "COMMENT") == []
    assert rating_examples(project_id, product, "REDDIT", "COMMENT") == []
    assert rating_examples(project_id, product, "TELEGRAM", "REPLY") == []
    second_project_id = str(uuid4())
    get_runtime_store().put(
        CUSTOMER_PROJECT_NAMESPACE,
        second_project_id,
        {"id": second_project_id, "product_id": str(product), "customer_account_id": str(uuid4())},
    )
    assert rating_examples(None, product, "TELEGRAM", "COMMENT") == []
