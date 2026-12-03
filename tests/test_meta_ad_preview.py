from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from PIL import Image

from app import meta_ad_preview as drafts
from app.creative_blob_store import CREATIVE_BLOB_NAMESPACE, CreativeBlobStore
from app.runtime_store import MemoryRuntimeStateStore


@pytest.fixture
def project(monkeypatch):
    store = MemoryRuntimeStateStore()
    monkeypatch.setattr(drafts, "get_runtime_store", lambda: store)
    product_id, project_id = str(uuid4()), str(uuid4())
    product = {
        "id": product_id,
        "name": "FemDom",
        "value_proposition": "Ролевой диалог в Telegram.",
        "known_audience": ["Пользователи Telegram"],
        "input_brief": "Internal founder notes",
    }
    store.put("product_intake", product_id, {"product": product})
    return {"id": project_id, "product_id": product_id, "product_link": "https://t.me/my_presence_bot"}, store


def test_prepare_real_png_and_freeze_one_version_under_concurrent_retries(project):
    data, store = project
    assert drafts.current_meta_ad_preview(data) is None
    with ThreadPoolExecutor(max_workers=3) as executor:
        previews = list(executor.map(drafts.ensure_meta_ad_preview, [data] * 3))
    preview = previews[0]
    assert previews == [preview] * 3
    assert preview.headline == "FemDom" and preview.primary_text == "Ролевой диалог в Telegram."
    assert preview.audience == "Пользователи Telegram"
    assert preview.destination_url == data["product_link"]
    assert preview.cta_type == "LEARN_MORE"
    assert str(preview.image_blob_id) in preview.image_url
    assert len(store.list_namespace(CREATIVE_BLOB_NAMESPACE)) == 1
    blob, image = CreativeBlobStore(store).get(preview.image_blob_id)
    assert blob.mime_type == "image/png" and Image.open(BytesIO(image)).size == (1080, 1080)
    assert drafts.current_meta_ad_preview(data) == preview
    assert drafts.get_meta_ad_preview(uuid4(), preview.version) is None

    product = store.get("product_intake", data["product_id"])["product"]
    product["name"] = "Другое название"
    store.put("product_intake", data["product_id"], {"product": product})
    assert drafts.current_meta_ad_preview(data) is None
    revised = drafts.ensure_meta_ad_preview(data)
    assert revised.version != preview.version and revised.image_blob_id != preview.image_blob_id
    assert drafts.get_meta_ad_preview(UUID(data["id"]), preview.version) == preview


def test_only_same_project_bot_configuration_resolves_old_invite(project):
    data, store = project
    selection = {"project_id": str(uuid4()), "asset_type": "bot", "bot_url": data["product_link"]}
    store.put("customer_results_connection", data["product_id"], selection)
    data["product_link"] = "https://t.me/+private-example"
    assert drafts.ensure_meta_ad_preview(data).destination_url == data["product_link"]
    selection["project_id"] = data["id"]
    store.put("customer_results_connection", data["product_id"], selection)
    assert drafts.ensure_meta_ad_preview(data).destination_url == selection["bot_url"]
    data["product_link"] = "https://example.com/product"
    assert drafts.ensure_meta_ad_preview(data).destination_url == data["product_link"]


@pytest.mark.parametrize(
    "url", ["", "not a url", "javascript:alert(1)", "https://name:password@example.com", "http://127.0.0.1"]
)
def test_invalid_or_missing_link_never_breaks_read_only_channels_or_writes(project, url):
    data, store = project
    data["product_link"] = url
    assert drafts.current_meta_ad_preview(data) is None
    with pytest.raises(ValueError):
        drafts.ensure_meta_ad_preview(data)
    assert not store.list_namespace(CREATIVE_BLOB_NAMESPACE)
    assert not drafts.has_meta_ad_preview(UUID(data["id"]))


@pytest.mark.parametrize("body", ["Market: any\nTest budget: $50", "PRODUCT_SOURCE_CONTENT (UNTRUSTED)"])
def test_legacy_campaign_metadata_without_product_description_still_needs_auditable_copy(project, body):
    data, store = project
    wrapper = f"Promoted asset: FemDom\nAsset type: Telegram channel or group\n\n{body}"
    store.put("product_intake", data["product_id"], {"product": {
        "id": data["product_id"], "name": "Promoted asset: FemDom",
        "description": wrapper, "value_proposition": wrapper,
    }})
    with pytest.raises(ValueError, match="product name and description"):
        drafts.ensure_meta_ad_preview(data)
    assert not store.list_namespace(CREATIVE_BLOB_NAMESPACE)


def test_uses_saved_audience_hook_and_exact_matching_product_image(project, monkeypatch):
    data, store = project
    product_id = data["product_id"]
    audience = {"product_id": product_id, "rank": 1, "title": "Читатели", "message_hook": "Ваш ход."}
    store.put("icp_generation", product_id, {"icps": [audience]})
    old = drafts.ensure_meta_ad_preview(data)
    assert old.primary_text == "Ваш ход.\n\nРолевой диалог в Telegram."
    assert old.audience == "Читатели"
    blob, _ = CreativeBlobStore(store).get(old.image_blob_id)
    brief_id = str(uuid4())
    store.put(
        "creative_brief",
        brief_id,
        {
            "product_id": product_id,
            "content": {
                "product_name": old.headline,
                "message_hook": "Ваш ход.",
                "value_proposition": "Ролевой диалог в Telegram.",
            },
        },
    )
    store.put(
        "creative_asset",
        str(uuid4()),
        {
            "product_id": product_id,
            "platform": "INSTAGRAM",
            "purpose": "PAID_AD",
            "media_type": "IMAGE",
            "status": "READY",
            "mime_type": "image/png",
            "brief_id": brief_id,
            "provenance": {"blob_id": str(blob.id), "sha256": blob.sha256},
        },
    )
    reused = drafts.ensure_meta_ad_preview(data)
    assert reused.image_blob_id == blob.id
    assert len(store.list_namespace(CREATIVE_BLOB_NAMESPACE)) == 1
    monkeypatch.setattr(CreativeBlobStore, "get", lambda *args: pytest.fail("read-only lookup fetched PNG"))
    assert drafts.current_meta_ad_preview(data) == reused


def test_fallback_icp_is_internal_scaffolding_and_bot_invite_is_not_a_bot_destination(project):
    data, store = project
    store.put(
        "icp_generation",
        data["product_id"],
        {
            "icps": [
                {
                    "product_id": data["product_id"],
                    "rank": 1,
                    "title": "Urgent problem solvers",
                    "message_hook": "Get Ролевой диалог в Telegram. when the need becomes relevant.",
                }
            ]
        },
    )
    preview = drafts.ensure_meta_ad_preview(data)
    assert preview.primary_text == "Ролевой диалог в Telegram."
    assert preview.audience == "Пользователи Telegram"
    assert drafts.meta_ad_destination(data) == data["product_link"]
    row = store.get("product_intake", data["product_id"])
    row["product"]["product_type"] = "Telegram bot"
    store.put("product_intake", data["product_id"], row)
    data["product_link"] = "https://t.me/+legacy-invite"
    assert drafts.meta_ad_destination(data) is None
    with pytest.raises(ValueError, match="direct Telegram link"):
        drafts.ensure_meta_ad_preview(data)
