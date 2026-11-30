from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.customer_channel_routes as customer_channel_routes_module
import app.customer_channels as customer_channels_module
from app.customer_account import customer_account_service
from app.customer_channels import customer_channel_service
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import CustomerPreviewRequest
from app.growth_balance import growth_balance_service
from app.main import app
from app.paid_provider_connections import (
    MetaAccountMode,
    PaidProviderConnectionCreateRequest,
    paid_provider_connection_service,
)
from app.runtime_store import get_runtime_store


@pytest.fixture(autouse=True)
def reset_customer_channel_state():
    previous_meta_public_ready = customer_channel_service._settings.meta_oauth_public_ready
    customer_channel_service._settings.meta_oauth_public_ready = True
    customer_account_service.reset()
    customer_funnel_service.reset()
    growth_balance_service.reset()
    try:
        yield
    finally:
        customer_channel_service._settings.meta_oauth_public_ready = previous_meta_public_ready


def _registered_client() -> tuple[TestClient, object]:
    client = TestClient(app)
    preview = customer_funnel_service.create_preview(
        CustomerPreviewRequest(
            brief="AI bookkeeping assistant for US freelancers with a monthly subscription.",
            website_url="https://example.com",
            market="United States",
            goal="Get paying customers",
            budget_usd=1000,
        )
    )
    response = client.post(
        "/customer/account/register",
        json={
            "email": "channels@example.com",
            "password": "correct-horse-42",
            "project_id": str(preview.project_id),
            "customer_token": preview.customer_token,
        },
    )
    assert response.status_code == 200
    return client, preview


def test_community_actions_expose_telegram_execution_audit_evidence(monkeypatch) -> None:
    client, preview = _registered_client()
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    assert project is not None
    product_id = uuid4()
    action_id = uuid4()
    experiment_id = uuid4()
    project["product_id"] = str(product_id)
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id), project)

    when = datetime(2026, 9, 21, 17, 0, tzinfo=UTC)
    analytics = SimpleNamespace(
        experiments=[
            SimpleNamespace(
                action=SimpleNamespace(
                    id=action_id,
                    platform=SimpleNamespace(value="TELEGRAM"),
                    action_type=SimpleNamespace(value="STANDALONE_POST"),
                    status=SimpleNamespace(value="EXECUTED"),
                    target_url="https://t.me/example_group",
                    content_text="Try the product from this Telegram post.",
                ),
                experiment=SimpleNamespace(
                    id=experiment_id,
                    status=SimpleNamespace(value="RUNNING"),
                ),
                publisher_mode=SimpleNamespace(value="CLIENT_OWNED"),
                play=SimpleNamespace(opportunity_title="Telegram community seed"),
                replies=2,
                removals=0,
                costs=SimpleNamespace(execution_fee=0.001),
            )
        ]
    )
    monkeypatch.setattr(
        customer_channel_routes_module.distribution_analytics_service,
        "product_analytics",
        lambda _product_id: analytics,
    )
    monkeypatch.setattr(
        customer_channel_routes_module.customer_telegram_client_publish_service,
        "get_receipt",
        lambda _action_id: SimpleNamespace(
            outcome=SimpleNamespace(value="EXECUTED"),
            message="Telegram confirmed the client-owned publish.",
            executed_url="https://t.me/example_group/456",
            published_at=when,
            created_at=when,
        ),
    )
    monkeypatch.setattr(
        customer_channel_routes_module.customer_telegram_governance_service,
        "get_observation_internal",
        lambda _project_id, _action_id: SimpleNamespace(
            latest=SimpleNamespace(
                state=SimpleNamespace(value="PRESENT"),
                checked_at=when,
            )
        ),
    )

    response = client.get(f"/customer/workspace/{preview.project_id}/community-actions")

    assert response.status_code == 200
    [item] = response.json()
    assert item["execution_outcome"] == "EXECUTED"
    assert item["executed_url"] == "https://t.me/example_group/456"
    assert item["observation_state"] == "PRESENT"
    assert item["execution_fee_usd"] == 0.001
    assert item["content_text"] == "Try the product from this Telegram post."


def test_channel_controls_require_customer_session() -> None:
    preview = customer_funnel_service.create_preview(
        CustomerPreviewRequest(
            brief="AI bookkeeping assistant for US freelancers with a monthly subscription.",
            website_url="https://example.com",
            market="United States",
            goal="Get paying customers",
            budget_usd=1000,
        )
    )
    stranger = TestClient(app)

    response = stranger.get(f"/customer/workspace/{preview.project_id}/channels")

    assert response.status_code == 401


def test_channel_controls_default_every_surface_to_research_only() -> None:
    client, preview = _registered_client()

    response = client.get(f"/customer/workspace/{preview.project_id}/channels")

    assert response.status_code == 200
    channels = {item["platform"]: item for item in response.json()}
    assert set(channels) == {"INSTAGRAM", "TIKTOK", "REDDIT", "TELEGRAM"}
    assert channels["INSTAGRAM"]["mode"] == "RESEARCH_ONLY"
    assert channels["INSTAGRAM"]["autonomous_execution_available"] is True
    assert channels["INSTAGRAM"]["execution_ready"] is False
    assert channels["INSTAGRAM"]["execution_blocker"] == "connect Meta first"
    for platform in ("TIKTOK", "REDDIT", "TELEGRAM"):
        assert channels[platform]["mode"] == "RESEARCH_ONLY"
        assert channels[platform]["autonomous_execution_available"] is False
        assert channels[platform]["execution_ready"] is False


def test_meta_customer_execution_fails_closed_until_public_ready() -> None:
    client, preview = _registered_client()
    customer_channel_service._settings.meta_oauth_public_ready = False

    response = client.get(f"/customer/workspace/{preview.project_id}/channels")

    assert response.status_code == 200
    instagram = next(item for item in response.json() if item["platform"] == "INSTAGRAM")
    assert instagram["mode"] == "RESEARCH_ONLY"
    assert instagram["autonomous_execution_available"] is False
    assert instagram["execution_ready"] is False
    assert instagram["execution_blocker"] == "Meta customer connection is temporarily unavailable"

    blocked = client.put(
        f"/customer/workspace/{preview.project_id}/channels",
        json={"channels": [{"platform": "INSTAGRAM", "mode": "AUTO"}]},
    )
    assert blocked.status_code == 409
    assert "Meta customer connection is temporarily unavailable" in blocked.json()["detail"]


def test_customer_can_turn_channels_off_and_policy_persists() -> None:
    client, preview = _registered_client()

    reddit = client.put(
        f"/customer/workspace/{preview.project_id}/channels",
        json={"channels": [{"platform": "REDDIT", "mode": "OFF"}]},
    )
    assert reddit.status_code == 200
    assert next(item for item in reddit.json() if item["platform"] == "REDDIT")["mode"] == "OFF"

    instagram = client.put(
        f"/customer/workspace/{preview.project_id}/channels",
        json={"channels": [{"platform": "INSTAGRAM", "mode": "OFF"}]},
    )
    assert instagram.status_code == 200

    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    assert project is not None
    assert project["channel_preferences"]["REDDIT"] == "OFF"
    assert project["channel_preferences"]["INSTAGRAM"] == "OFF"
    assert customer_channel_service.autonomous_platforms(project) == []


def test_channel_edits_do_not_resume_or_rebuild_a_customer_paused_autopilot(monkeypatch) -> None:
    client, preview = _registered_client()
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    assert project is not None
    project["autopilot_pause_reason"] = "CUSTOMER"
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id), project)

    def unexpected_refresh(*_args, **_kwargs):
        raise AssertionError("manual customer pause must survive channel edits")

    monkeypatch.setattr(
        customer_channel_routes_module.customer_autopilot_service,
        "refresh_channel_policy",
        unexpected_refresh,
    )

    response = client.put(
        f"/customer/workspace/{preview.project_id}/channels",
        json={"channels": [{"platform": "REDDIT", "mode": "OFF"}]},
    )

    assert response.status_code == 200
    updated = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    assert updated is not None
    assert updated["autopilot_pause_reason"] == "CUSTOMER"
    assert updated["channel_preferences"]["REDDIT"] == "OFF"


def test_customer_cannot_enable_auto_for_channel_without_customer_execution_path() -> None:
    client, preview = _registered_client()

    response = client.put(
        f"/customer/workspace/{preview.project_id}/channels",
        json={"channels": [{"platform": "REDDIT", "mode": "AUTO"}]},
    )

    assert response.status_code == 409
    assert "Autonomous execution is not available" in response.json()["detail"]
    current = client.get(f"/customer/workspace/{preview.project_id}/channels").json()
    assert next(item for item in current if item["platform"] == "REDDIT")["mode"] == "RESEARCH_ONLY"


def test_customer_can_save_managed_meta_placements_without_triggering_channel_policy(monkeypatch):
    client, preview = _registered_client()
    store = get_runtime_store()
    project_id = str(preview.project_id)
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, project_id)
    product_id = uuid4()
    project["product_id"] = str(product_id)
    store.put(CUSTOMER_PROJECT_NAMESPACE, project_id, project)
    paid_provider_connection_service.upsert_meta(
        product_id,
        PaidProviderConnectionCreateRequest(
            account_mode=MetaAccountMode.PARTIZAN_MANAGED,
            ad_account_id="123",
            page_id="456",
            access_token_env="META_TEST_PLACEMENTS_TOKEN",
            api_version="v25.0",
            country_codes=["US"],
        ),
    )

    def unexpected_refresh(*_args, **_kwargs):
        raise AssertionError("saving Meta placements should not refresh the execution policy")

    monkeypatch.setattr(
        customer_channel_routes_module.customer_autopilot_service,
        "refresh_channel_policy",
        unexpected_refresh,
    )
    url = f"/customer/workspace/{project_id}/channels"
    payload = {"channels": [{"platform": "INSTAGRAM", "meta_placement": "FACEBOOK"}]}
    assert TestClient(app).put(url, json=payload).status_code == 401
    assert client.put(
        url, json={"channels": [{"platform": "TELEGRAM", "meta_placement": "FACEBOOK"}]}
    ).status_code == 422
    saved = client.put(url, json=payload)
    assert saved.status_code == 200
    channels = client.get(url).json()
    meta = next(row for row in channels if row["platform"] == "INSTAGRAM")
    assert meta["meta_delivery"]["placement"] == "FACEBOOK"
    assert meta["meta_delivery"]["measurement_event"] == "SIGNUP"
    assert meta["execution_ready"] is False
    assert meta["mode"] == "RESEARCH_ONLY"


def test_channel_view_exposes_per_platform_spend_customers_cac_revenue_and_roas(monkeypatch) -> None:
    client, preview = _registered_client()
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    assert project is not None
    project["product_id"] = str(uuid4())
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id), project)

    analytics = SimpleNamespace(
        breakdowns=[
            SimpleNamespace(
                dimension="PLATFORM",
                key="REDDIT",
                experiment_count=3,
                spend=80.0,
                paid_users=4,
                revenue=240.0,
                cac=20.0,
                roas=3.0,
            )
        ]
    )
    monkeypatch.setattr(
        customer_channels_module.distribution_analytics_service,
        "product_analytics",
        lambda _product_id: analytics,
    )

    response = client.get(f"/customer/workspace/{preview.project_id}/channels")

    assert response.status_code == 200
    reddit = next(item for item in response.json() if item["platform"] == "REDDIT")
    assert reddit["experiment_count"] == 3
    assert reddit["spend_usd"] == 80.0
    assert reddit["paid_customers"] == 4
    assert reddit["cac_usd"] == 20.0
    assert reddit["revenue_usd"] == 240.0
    assert reddit["roas"] == 3.0


def test_customer_cannot_enable_auto_until_connection_and_payment_path_are_ready(
    monkeypatch,
) -> None:
    client, preview = _registered_client()

    monkeypatch.setattr(customer_channel_service, "_meta_connected", lambda _project: True)
    monkeypatch.setattr(
        customer_channel_service._balance,
        "rail_view",
        lambda _project_id: {"settlement_ready": False},
    )

    blocked = client.put(
        f"/customer/workspace/{preview.project_id}/channels",
        json={"channels": [{"platform": "INSTAGRAM", "mode": "AUTO"}]},
    )

    assert blocked.status_code == 409
    assert "payment path is not ready" in blocked.json()["detail"]

    monkeypatch.setattr(
        customer_channel_service._balance,
        "rail_view",
        lambda _project_id: {"settlement_ready": True},
    )
    ready = client.put(
        f"/customer/workspace/{preview.project_id}/channels",
        json={"channels": [{"platform": "INSTAGRAM", "mode": "AUTO"}]},
    )

    assert ready.status_code == 200
    instagram = next(item for item in ready.json() if item["platform"] == "INSTAGRAM")
    assert instagram["mode"] == "AUTO"
    assert instagram["execution_ready"] is True
    assert instagram["execution_blocker"] is None


def test_channel_controls_read_analytics_once_per_request(monkeypatch):
    client, preview = _registered_client()
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    product_id = uuid4()
    project["product_id"] = str(product_id)
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id), project)
    reads = []

    def analytics(checked_id):
        reads.append(checked_id)
        return SimpleNamespace(breakdowns=[], total_costs=SimpleNamespace(distribution_spend=0))

    monkeypatch.setattr(
        customer_channels_module.distribution_analytics_service, "product_analytics", analytics)
    result = client.get(f"/customer/workspace/{preview.project_id}/channels")
    assert result.status_code == 200, result.text
    assert len(result.json()) == 4
    assert reads == [product_id]
