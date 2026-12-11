from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_schemas import CustomerPreviewRequest
from app.main import app
from app.meta_campaign_delivery import meta_ad_destination_summary
from app.runtime_store import get_runtime_store


def _owner() -> tuple[TestClient, str]:
    created = customer_funnel_service.create_preview(CustomerPreviewRequest(
        brief="A Telegram bot for practising conversations in English.",
        product_link="https://t.me/example_product_bot",
        market="Germany",
        goal="Find users",
        budget_usd=50,
    ))
    client = TestClient(app)
    project_id = str(created.project_id)
    result = client.post("/customer/account/register", json={
        "email": f"meta-draft-{uuid4().hex}@example.org", "password": "test-only-password",
        "project_id": project_id, "customer_token": created.customer_token,
    })
    assert result.status_code == 200, result.text
    product_id = str(uuid4())
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, project_id)
    store.put(CUSTOMER_PROJECT_NAMESPACE, project_id, dict(project, product_id=product_id))
    store.put("product_intake", product_id, {"product": {
        "id": product_id, "name": "Conversation Club",
        "value_proposition": "Practice spoken English in Telegram.", "known_audience": ["English learners"],
    }})
    return client, project_id


def test_owner_enables_preview_without_a_provider_and_reviews_exact_version(monkeypatch):
    client, project_id = _owner()
    root = f"/customer/workspace/{project_id}"
    path = root + "/meta/ad-preview"

    def unexpected_policy_refresh(*args):
        raise AssertionError("Preview preparation must not refresh execution policy")

    monkeypatch.setattr("app.customer_channel_routes.customer_autopilot_service.refresh_channel_policy",
                        unexpected_policy_refresh)
    assert client.get(path).json() is None
    enabled = client.put(root + "/channels", json={"channels": [
        {"platform": "INSTAGRAM", "mode": "RESEARCH_ONLY", "meta_placement": "BOTH"}
    ]})
    assert enabled.status_code == 200, enabled.text
    meta = next(item for item in enabled.json() if item["platform"] == "INSTAGRAM")
    assert meta["meta_ad_preview_enabled"] and meta["meta_ad_preview_available"]
    assert meta["mode"] == "RESEARCH_ONLY" and not meta["execution_ready"]
    assert meta["meta_delivery"]["measurement_event"] == "BOT_START"

    workspace = client.get(root)
    assert workspace.status_code == 200, workspace.text
    snapshot = workspace.json()
    assert snapshot["project"]["research_state"] == "NOT_STARTED"
    assert snapshot["autopilot"]["product_id"] is None
    for period in snapshot["performance"]["periods"].values():
        assert period["meta_bot"] == {"link_visits": 0, "confirmed_bot_starts": None}

    preview = client.get(path).json()
    assert preview["destination_url"] == "https://t.me/example_product_bot"
    assert preview["destination_summary"] == {"kind": "bot", "address": "t.me/example_product_bot"}
    assert preview["placement"] == "BOTH"
    assert preview["feedback"] is None
    assert client.post(path).json() == preview
    image = client.get(preview["image_url"])
    assert image.status_code == 200 and image.content.startswith(b"\x89PNG")
    note = {"version": preview["version"], "feedback": "Keep the short headline."}
    assert client.post(path + "/feedback", json=note).json() == note
    assert client.get(path).json()["feedback"] == note["feedback"]
    stale = client.post(path + "/feedback", json=dict(note, version="0" * 64))
    assert stale.status_code == 409

    off = client.put(root + "/channels", json={"channels": [{"platform": "INSTAGRAM", "mode": "OFF"}]})
    meta = next(item for item in off.json() if item["platform"] == "INSTAGRAM")
    assert not meta["meta_ad_preview_enabled"] and meta["meta_ad_preview_available"]
    assert client.get(path).json()["version"] == preview["version"]


def test_another_customer_cannot_read_or_change_project_preview():
    _, project_id = _owner()
    other, _ = _owner()
    path = f"/customer/workspace/{project_id}/meta/ad-preview"
    note = {"version": "0" * 64, "feedback": "Private feedback"}
    for client, status in ((TestClient(app), 401), (other, 403)):
        assert client.get(path).status_code == status
        assert client.post(path).status_code == status
        assert client.post(path + "/feedback", json=note).status_code == status


@pytest.mark.parametrize("keep_founder_description", [True, False])
def test_owner_can_prepare_meta_ad_from_a_legacy_campaign_brief(keep_founder_description):
    client, project_id = _owner()
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, project_id)
    product_id = project["product_id"]
    original_description = "Ролевой диалог в Telegram для взрослых."
    wrapper = (
        "Promoted asset: FemDom\nAsset type: Telegram channel or group\n\n"
        "Description: Сохранённое описание Telegram-продукта.\n\n"
        "Market: any\nTest budget: $50\nBusiness goal: Get paying customers\n"
        "Product link: https://t.me/+example-private-invite"
    )
    store.put(CUSTOMER_PROJECT_NAMESPACE, project_id, dict(
        project, project_name="FemDom" if keep_founder_description else None,
        customer_brief=original_description if keep_founder_description else None,
        brief=wrapper, reference_url="https://t.me/my_presence_bot",
    ))
    product = {
        "id": product_id, "name": "Promoted asset: FemDom",
        "description": wrapper, "value_proposition": wrapper, "status": "CONFIRMED",
    }
    store.put("product_intake", product_id, {"product": product})
    root = f"/customer/workspace/{project_id}"

    enabled = client.put(root + "/channels", json={
        "channels": [{"platform": "INSTAGRAM", "mode": "RESEARCH_ONLY"}],
    })
    assert enabled.status_code == 200, enabled.text
    meta = next(item for item in enabled.json() if item["platform"] == "INSTAGRAM")
    assert meta["meta_ad_preview_available"] and meta["meta_ad_preview_enabled"]
    assert not meta["execution_ready"]
    preview = client.get(root + "/meta/ad-preview").json()
    expected_description = (
        original_description if keep_founder_description else "Сохранённое описание Telegram-продукта."
    )
    assert preview["headline"] == "FemDom"
    assert preview["primary_text"] == expected_description
    assert preview["destination_url"] == "https://t.me/my_presence_bot"
    assert store.get("product_intake", product_id) == {"product": product}


def test_results_reports_the_current_draft_without_private_invites():
    client, project_id = _owner()
    store = get_runtime_store()
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, project_id)
    private_link = "https://t.me/+private-test-invite"
    store.put(CUSTOMER_PROJECT_NAMESPACE, project_id, dict(project, reference_url=private_link))
    root = f"/customer/workspace/{project_id}"
    results = root + "/results-connection"
    preview_path = root + "/meta/ad-preview"

    assert client.put(results, json={"asset_type": "website", "event_type": "SIGNUP"}).status_code == 200
    preview = client.post(preview_path)
    assert preview.status_code == 200, preview.text
    assert preview.json()["destination_url"] == private_link
    assert preview.json()["placement"] is None
    masked = {"kind": "invite", "address": None}
    assert preview.json()["destination_summary"] == masked

    status = client.get(results)
    assert status.status_code == 200, status.text
    assert status.json()["product_destination"] == status.json()["meta_draft_destination"] == masked
    assert status.json()["asset_type"] == "website"
    assert private_link not in status.text
    assert TestClient(app).get(results).status_code == 401

    bot_url = "https://t.me/ExampleProductBot"
    changed = client.put(results, json={
        "asset_type": "bot", "event_type": "BOT_START", "bot_url": bot_url,
    })
    assert changed.status_code == 200, changed.text
    assert changed.json()["meta_draft_destination"] is None
    assert changed.json()["meta_draft_requires_review"] is True
    assert changed.json()["product_destination"] == masked
    assert client.get(preview_path).json() is None
    assert client.post(preview_path).status_code == 200
    assert client.get(results).json()["meta_draft_destination"] == {
        "kind": "bot", "address": "t.me/exampleproductbot",
    }
    version = client.get(preview_path).json()["version"]
    namespace = f"meta_ad_preview:{project_id}"
    row = store.get(namespace, version)
    store.put(namespace, version, dict(row, destination_url="https://[broken"))
    assert client.get(preview_path).json() is None
    assert client.get(results).json()["meta_draft_destination"] is None


@pytest.mark.parametrize("destination", ["", "ftp://example.org", "https://[broken", "https://a:b@example.net"])
def test_invalid_meta_destination_is_unknown(destination):
    assert meta_ad_destination_summary(destination) is None
