"""Offline: real workspace cookies, encrypted pool and account, synthetic image and Telegram I/O."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from test_workspace_pool_candidates import seed_candidates
from test_workspace_pool_limits import seed_limits
from test_workspace_telegram_pool_routes import ORIGIN, register
from test_workspace_telegram_pool_routes import env as route_env  # noqa: F401

from app import telegram_story_profiles as profiles
from app import telegram_visual_stories as service
from app import telegram_visual_story_routes as routes
from app import workspace_telegram_pool_grant as grant
from app.customer_account import CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE
from app.main import app
from app.telegram_sender_formats import CONNECTION, GRANT, PROJECT
from app.telegram_story_limits import DAY, LIMITS, PACE, window
from app.telegram_story_profiles import MEDIA, PROFILES, StoryError
from app.telegram_story_transport import Gallery, Photo, StoryTransport, StoryTransportError

HEADERS = {"X-Partizan-Story": "1"}
NATIVE = "TELEGRAM:1001"


@pytest.fixture
def env(route_env, monkeypatch):  # noqa: F811
    e = route_env
    s = e.store
    product = s.get(PROJECT, e.project_id)["product_id"]
    e.project, e.owner_id = UUID(e.project_id), UUID(e.owner)
    asyncio.run(seed_candidates(s, e.settings, e.owner, e.project_id, product))
    seed_limits(s, e.project, product, now=datetime.now(UTC))
    e.settings.telegram_client_publish_public_ready = True
    e.provider = AsyncMock(spec=StoryTransport)
    e.provider.read.return_value = Gallery(
        "New name",
        "example",
        "Updated bio",
        (Photo(42, b"photo"), Photo(41, b"portrait")),
        avatar_id=42,
    )
    e.provider.publish.return_value = SimpleNamespace(story_id=9, published_at=datetime.now(UTC))
    e.generate = AsyncMock(return_value=b"new-story")
    monkeypatch.setattr(routes, "get_settings", lambda: e.settings)
    monkeypatch.setattr(service, "StoryTransport", lambda: e.provider)
    monkeypatch.setattr(service.images, "configuration_blocker", lambda: None)
    monkeypatch.setattr(service.images, "generate", e.generate)
    e.base = e.workspace + "/telegram/visual-stories"
    e.client.headers.update(HEADERS)
    e.view = lambda: e.client.get(e.base).json()["profiles"]
    e.main, e.pool = e.view()
    e.pid, e.sid = e.main["id"], e.pool["id"]
    e.post = lambda path, **data: e.client.post(e.base + "/" + path, json={"profile_id": e.pid, **data})
    e.refresh = lambda: e.post("refresh").json()["profiles"][0]
    e.stories = service.VisualStories(profiles.Directory(s, e.settings, e.owner_id, e.project))
    return e


def prepared(e):
    row = e.refresh()
    chosen = row["photos"][1]["id"]
    result = e.post("generate", photo_id=chosen, confirm_generation=True)
    assert result.status_code == 202 and result.json()["profiles"][0]["generating"]
    card = e.view()[0]
    draft = card["draft"]
    assert card["can_publish"] and draft["photo_id"] == chosen and card["reference_id"] == chosen
    return {"draft_id": draft["id"], "fingerprint": draft["fingerprint"]}


def test_browser_to_telegram_flow_without_community_actions_or_profile_packs(env):
    e = env
    assert e.main["blocker"] == "STORY_REFRESH_REQUIRED"
    assert e.pool["blocker"] == "STORY_POOL_READ_ONLY"
    before = deepcopy(e.store._payloads)
    assert e.view() == [e.main, e.pool]
    assert e.store._payloads == before and not e.provider.mock_calls
    review = prepared(e)
    row = e.view()[0]
    assert row["display_name"] == "New name" and row["about"] == "Updated bio"
    assert row["avatar_id"] == row["photos"][0]["id"]
    assert row["username"] == "example"
    e.provider.check.assert_awaited_once_with(e.project, 1001, 42)
    assert e.generate.await_args.args[0] == b"portrait"
    assert e.client.get(row["draft"]["url"]).content == b"new-story"
    assert "new-story" not in str(e.store.list_namespace(MEDIA))
    assert e.client.get(row["photos"][0]["url"]).content == b"photo"
    assert "secret_reference" not in str(e.view())
    for bad in (
        {},
        {"confirm_publish": False},
        {"confirm_publish": 1},
        {"confirm_publish": True, "caption": "Caption"},
        {"confirm_publish": True, "fingerprint": "a" * 64},
    ):
        assert e.post("publish", **{**review, **bad}).status_code in (409, 422)
    e.provider.publish.assert_not_awaited()

    async def send(*args, still_allowed):
        assert still_allowed() and args[:4] == (e.project, 1001, 42, b"new-story")
        assert args[4] > 0
        return SimpleNamespace(story_id=123, published_at=datetime.now(UTC))

    e.provider.publish.side_effect = send
    result = e.post("publish", **review, confirm_publish=True)
    assert result.status_code == 200, result.text
    sent = result.json()["profiles"][0]
    assert sent["draft"] is None and sent["history"][0]["url"] == row["draft"]["url"]
    assert sent["blocker"] == "STORY_CADENCE"
    assert (
        datetime.fromisoformat(sent["next_at"])
        == datetime.fromisoformat(sent["history"][0]["published_at"]) + PACE
    )
    assert e.post("publish", **review, confirm_publish=True).status_code == 409
    assert e.post("generate", photo_id=row["avatar_id"], confirm_generation=True).status_code == 409
    e.provider.publish.assert_awaited_once()
    e.provider.check.assert_awaited_once()
    assert all(e.store._payloads[key] == value for key, value in before.items())


def test_reference_cannot_be_overridden_with_urls_captions_or_other_projects(env):
    e = env
    card = e.refresh()
    args = {"photo_id": card["avatar_id"], "confirm_generation": True}
    for bad in (
        {"photo_id": "f" * 64},
        {"photo_id": "https://example.org"},
        {"caption": "example"},
        {"confirm_generation": "true"},
        {"confirm_generation": False},
        {"language": "ru"},
    ):
        assert e.post("generate", **{**args, **bad}).status_code in (422, 409)
    e.generate.assert_not_awaited()
    e.provider.check.assert_not_awaited()
    url = card["photos"][0]["url"]
    assert "no-store" in e.client.get(url).headers["cache-control"]
    client = TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN, **HEADERS})
    assert client.get(url).status_code == 401
    register(client)
    assert client.get(url).status_code == 404
    for headers in (
        {"Origin": "https://evil.test"},
        {"X-Partizan-Story": "0"},
        {"Sec-Fetch-Site": "cross-site"},
    ):
        assert (
            e.client.post(
                e.base + "/generate", json={**args, "profile_id": e.pid}, headers=headers
            ).status_code
            == 403
        )
    e.store.delete(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{e.owner}:{e.project_id}")
    assert e.client.get(url).status_code == 404


def test_pool_has_separate_gallery_cannot_send_or_share_character(env, monkeypatch):
    e = env

    @asynccontextmanager
    async def connect(application, session):
        assert application.roles == {"PUBLISH"} and session
        yield "pool-client"

    gallery = AsyncMock(
        return_value=Gallery("Pool only", None, "Private bio", (Photo(42, b"pool"),), avatar_id=42)
    )
    monkeypatch.setattr(profiles, "story_client", connect)
    monkeypatch.setattr(profiles, "read_gallery", gallery)
    primary = e.refresh()
    row = e.post("refresh", profile_id=e.sid).json()["profiles"][1]
    gallery.assert_awaited_once_with("pool-client", 1002)
    assert row["about"] == "Private bio" and not row["can_generate"] and not row["can_publish"]
    assert row["avatar_id"] != primary["avatar_id"]
    url = row["photos"][0]["url"]
    assert e.client.get(url).content == b"pool"
    assert e.client.get(url.replace(e.sid, e.pid)).status_code == 404
    for profile_id in [e.sid, e.pid]:
        assert (
            e.post(
                "generate", profile_id=profile_id, photo_id=row["avatar_id"], confirm_generation=True
            ).status_code
            == 409
        )
    e.generate.assert_not_awaited()
    e.store.delete(grant.GRANTS, e.project_id)
    assert e.client.get(url).status_code == 404 and len(e.view()) == 1


@pytest.mark.parametrize(
    "code",
    [
        "STORY_WEEKLY_LIMIT",
        "STORY_MONTHLY_LIMIT",
        "STORY_PREMIUM_REQUIRED",
        "STORY_ACTIVE_LIMIT",
        "STORY_FLOOD_WAIT",
    ],
)
def test_telegram_blocks_before_any_paid_generation_and_waits_across_reconnect(env, code):
    e = env
    card = e.refresh()
    e.provider.check.side_effect = StoryTransportError(code, 12345)
    for _ in range(2):
        response = e.post("generate", photo_id=card["avatar_id"], confirm_generation=True)
        assert response.status_code == 409 and response.json()["detail"]["code"] == code
    e.provider.check.assert_awaited_once()
    e.generate.assert_not_awaited()
    assert datetime.fromisoformat(e.view()[0]["next_at"]) > datetime.now(UTC) + timedelta(seconds=12000)
    old = e.store.get(CONNECTION, e.project_id)
    e.store.put(CONNECTION, e.project_id, {**old, "connected_at": datetime.now(UTC).isoformat()})
    assert e.view()[0]["id"] != e.pid and e.view()[0]["photos"] == []
    assert e.client.get(card["photos"][0]["url"]).status_code == 404
    assert e.view()[0]["blocker"] == code


def test_windows():
    now = datetime.now(UTC)

    def check(days):
        return window({"sent": [(now - d * DAY).isoformat() for d in days]}, now, generating=False)

    assert check([3]) == (None, None)
    assert check([3, 4, 5]) == (now + 2 * DAY, "STORY_WEEKLY_LIMIT")
    assert check(list(range(3, 13))) == (now + 18 * DAY, "STORY_MONTHLY_LIMIT")
    assert check([3, 6, 9, 12, 15, 18, 21, 24, 27, 30]) == (None, None)


def test_discard_does_not_reset_scene_or_paid_cap(env):
    e = env
    for _ in range(3):
        review = prepared(e)
        url = e.view()[0]["draft"]["url"]
        assert e.post("discard", **review).status_code == 200
        assert e.client.get(url).status_code == 404
    assert len({call.args[1] for call in e.generate.await_args_list}) == 3
    assert e.view()[0]["blocker"] == "STORY_GENERATION_LIMIT"
    assert e.store.get(LIMITS, NATIVE).get("sent", []) == []


def test_rejected_image_does_not_create_a_publishable_draft(env):
    e = env
    e.generate.side_effect = service.images.StoryImageError("STORY_IMAGE_REJECTED")
    assert e.post("generate", photo_id=e.refresh()["avatar_id"], confirm_generation=True).status_code == 202
    card = e.view()[0]
    assert card["last_error"] == "STORY_IMAGE_REJECTED" and card["draft"] is None
    assert not card["can_publish"]
    e.provider.publish.assert_not_awaited()


@pytest.mark.parametrize("change", ["avatar", "pause", "account", "grant", "access", "reconnect", "scope"])
def test_stale_confirmation_never_authorizes_a_send(env, change):
    e = env
    review = prepared(e)
    if change == "avatar":
        e.provider.read.return_value = Gallery("New", None, "", (Photo(45, b"x"),), avatar_id=45)
        e.refresh()
    elif change == "pause":
        e.store.put(
            PROJECT, e.project_id, {**e.store.get(PROJECT, e.project_id), "autopilot_pause_reason": "pause"}
        )
    elif change in ("account", "reconnect"):
        row = e.store.get(CONNECTION, e.project_id)
        if change == "account":
            row["telegram_user_id"] = 9000
        else:
            row["connected_at"] = datetime.now(UTC).isoformat()
        e.store.put(CONNECTION, e.project_id, row)
    elif change == "grant":
        e.store.delete(GRANT, e.project_id)
    elif change == "scope":
        e.store.put(PROJECT, e.project_id, {**e.store.get(PROJECT, e.project_id), "product_id": str(uuid4())})
    else:
        e.store.delete(CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{e.owner}:{e.project_id}")
    assert e.post("publish", **review, confirm_publish=True).status_code in (409, 404)
    e.provider.publish.assert_not_awaited()


@pytest.mark.parametrize("uncertain", [True, False])
def test_lost_receipt_never_retries_or_hides_a_real_limit(env, uncertain):
    e = env
    review = prepared(e)
    code = "STORY_UNCONFIRMED" if uncertain else "STORY_WEEKLY_LIMIT"
    e.provider.publish.side_effect = StoryTransportError(code, 3600, uncertain=uncertain)
    assert e.post("publish", **review, confirm_publish=True).status_code == 409
    card = e.view()[0]
    assert card["blocker"] == code
    assert card["draft"]["status"] == ("UNKNOWN" if uncertain else "DRAFT")
    assert e.post("publish", **review, confirm_publish=True).status_code == 409
    e.provider.publish.assert_awaited_once()
    assert bool(e.store.get(LIMITS, NATIVE).get("sent")) == uncertain


def test_no_parallel_edits_or_confirmation_replays(env):
    e = env
    photo = e.refresh()["avatar_id"]

    async def race():
        task = await e.stories.prepare(e.pid, photo)
        with pytest.raises(StoryError):
            await e.stories.prepare(e.pid, photo)
        await asyncio.gather(e.stories.generate(e.pid, task), e.stories.generate(e.pid, task))
        draft = e.store.get(PROFILES, e.pid)["draft"]

        async def publish():
            await e.stories.publish(e.pid, task, draft["fingerprint"])

        results = await asyncio.gather(publish(), publish(), return_exceptions=True)
        assert sum(isinstance(r, StoryError) for r in results) == 1

    asyncio.run(race())
    assert e.generate.await_count == e.provider.publish.await_count == 1


def test_a_missing_receipt_can_be_dismissed_only_after_cooldown(env, monkeypatch):
    e = env
    review = prepared(e)
    e.provider.publish.side_effect = StoryTransportError("STORY_UNCONFIRMED", uncertain=True)
    assert e.post("publish", **review, confirm_publish=True).status_code == 409
    assert not e.view()[0]["can_dismiss"]
    assert e.post("discard", **review).status_code == 409
    future = datetime.now(UTC) + timedelta(hours=73)
    monkeypatch.setattr(service, "_now", lambda: future)
    assert e.view()[0]["can_dismiss"]
    assert e.post("publish", **review, confirm_publish=True).status_code == 409
    assert e.post("discard", **review).status_code == 200
    assert e.view()[0]["draft"] is None
    e.provider.publish.assert_awaited_once()


def test_revocation_during_upload_prevents_send_and_releases_reservation(env):
    e = env
    review = prepared(e)

    async def revoke(*args, still_allowed):
        assert still_allowed()
        e.store.delete(GRANT, e.project_id)
        assert not still_allowed()
        raise StoryTransportError("STORY_PAUSED")

    e.provider.publish.side_effect = revoke
    assert e.post("publish", **review, confirm_publish=True).status_code == 409
    assert e.view()[0]["draft"]["status"] == "DRAFT"
    assert not e.store.get(LIMITS, NATIVE).get("sent")


def test_earlier_profile_packs_use_the_same_account_window(env, monkeypatch):
    from app import telegram_story_transport
    from app.provider_secret_store import ProviderSecretStore
    from app.telegram_client_publishing import (
        CustomerTelegramClientPublishError,
        CustomerTelegramClientPublishService,
    )

    e = env
    e.refresh()
    publisher = CustomerTelegramClientPublishService(
        store=e.store,
        settings=e.settings,
        secret_store=ProviderSecretStore(store=e.store, settings=e.settings),
    )
    profile = SimpleNamespace(avatar=SimpleNamespace(photo_id=42))
    monkeypatch.setattr(publisher, "profile_internal", AsyncMock(return_value=profile))
    monkeypatch.setattr(telegram_story_transport, "StoryTransport", lambda publisher: e.provider)

    def send(**kwargs):
        return asyncio.run(
            publisher.publish_story_internal(
                e.project, content=b"approved", filename="photo.jpg", noforwards=True, **kwargs
            )
        )

    with pytest.raises(CustomerTelegramClientPublishError, match="caption"):
        send(caption="legacy")
    assert send().story_id == 9
    assert e.provider.publish.await_args.kwargs["noforwards"]
    assert e.view()[0]["blocker"] == "STORY_CADENCE"
    with pytest.raises(CustomerTelegramClientPublishError, match="STORY_CADENCE"):
        send()
    e.provider.publish.assert_awaited_once()


def photo_request(e):
    import base64
    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (941, 1672), "navy").save(out, "PNG")
    return {
        "photo_id": e.refresh()["avatar_id"],
        "content_base64": base64.b64encode(out.getvalue()).decode(),
        "confirm_review": True,
    }


def test_ready_photo_requires_consent_and_keeps_the_same_bytes_for_review(env):
    e = env
    body = photo_request(e)
    assert e.post("review-photo", **dict(body, confirm_review=False)).status_code == 409
    assert e.post("review-photo", **dict(body, confirm_review=1)).status_code == 422
    assert e.post("review-photo", **dict(body, confirm_publish=True)).status_code == 422
    assert e.post("review-photo", **dict(body, caption="text")).status_code == 422
    assert e.post("review-photo", **dict(body, content_base64="https://bad.invalid")).status_code == 409
    assert e.post("review-photo", **dict(body, photo_id="f" * 64)).status_code == 409
    assert e.post("review-photo", **body, profile_id=e.sid).status_code == 409
    assert e.post("generate", **body).status_code == 413
    e.provider.check.assert_not_awaited()
    e.generate.assert_not_awaited()
    expected = service.images.prepare_photo(body["content_base64"])
    e.generate.return_value = expected
    result = e.post("review-photo", **body)
    assert result.status_code == 202, result.text[:190]
    e.provider.check.assert_awaited_once_with(e.project, 1001, 42)
    e.generate.assert_awaited_once_with(
        b"photo", None, project_id=e.project,
        product_id=UUID(e.store.get(PROJECT, e.project_id)["product_id"]),
        prepared_photo=expected,
    )
    assert e.post("review-photo", **body).status_code == 409
    row = e.view()[0]
    assert e.client.get(row["draft"]["url"]).content == expected
    assert body["content_base64"] not in str(e.store._payloads)
    assert len(e.store.get(LIMITS, NATIVE)["attempts"]) == 1
    assert not e.store.get(LIMITS, NATIVE).get("sent")
    e.provider.publish.assert_not_awaited()


def test_reviewed_upload_cannot_be_swapped_or_implicitly_regenerated(env):
    e = env
    args = photo_request(e)
    job = asyncio.run(e.stories.prepare(e.pid, args["photo_id"], prepared_photo=b"owner-selected"))
    asyncio.run(e.stories.generate(e.pid, job))
    e.generate.assert_not_awaited()
    assert not e.view()[0]["draft"]
    assert e.post("review-photo", **args).status_code == 202
    assert e.view()[0]["last_error"] == "STORY_PHOTO_INVALID"
    assert not e.view()[0]["draft"]
    e.provider.publish.assert_not_awaited()


def test_story_configuration_blocker_and_telegram_limit_precede_paid_review(env, monkeypatch):
    e = env
    args = photo_request(e)
    monkeypatch.setattr(service.images, "configuration_blocker", lambda: "STORY_IMAGES_DISABLED")
    assert e.view()[0]["blocker"] == "STORY_IMAGES_DISABLED"
    assert e.post("review-photo", **args).status_code == 409
    assert e.post("generate", photo_id=args["photo_id"], confirm_generation=True).status_code == 409
    e.provider.check.assert_not_awaited()
    monkeypatch.setattr(service.images, "configuration_blocker", lambda: None)
    e.provider.check.side_effect = StoryTransportError("STORY_WEEKLY_LIMIT", 900)
    assert e.post("review-photo", **args).status_code == 409
    assert e.view()[0]["blocker"] == "STORY_WEEKLY_LIMIT"
    e.generate.assert_not_awaited()
    e.provider.publish.assert_not_awaited()
