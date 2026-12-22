from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from PIL import Image
from telethon import errors, functions, types

from app import telegram_story_transport as transport
from app.telegram_story_transport import StoryTransport, StoryTransportError, read_gallery

PROJECT_ID = uuid4()


def _jpeg():
    image = Image.new("RGB", (900, 900), "blue")
    output = BytesIO()
    exif = Image.Exif()
    exif[270] = "private metadata"
    image.save(output, format="JPEG", exif=exif)
    return output.getvalue()


def _identity(avatar=7):
    return types.User(
        id=42,
        first_name="Alex",
        last_name="G",
        username="alx_photo",
        photo=types.UserProfilePhoto(photo_id=avatar, dc_id=2) if avatar else None,
    )


def _photo(photo_id=7):
    return types.Photo(
        id=photo_id,
        access_hash=123,
        file_reference=b"private",
        dc_id=2,
        date=None,
        sizes=[
            types.PhotoSize(type="s", w=90, h=90, size=550),
            types.PhotoSizeProgressive(type="x", w=900, h=900, sizes=[600, 900]),
        ],
        video_sizes=[types.VideoSize(type="v", w=900, h=900, size=4000)],
    )


def _rpc(message, code=400):
    return errors.rpc_message_to_error(
        types.RpcError(code, message),
        functions.stories.CanSendStoryRequest(types.InputPeerSelf()),
    )


@pytest.fixture
def client(monkeypatch):
    telegram = AsyncMock()
    telegram.get_me.return_value = _identity()
    telegram.get_profile_photos.return_value = [_photo(2), _photo(), _photo(2)]
    telegram.download_media.return_value = _jpeg()
    telegram.return_value = SimpleNamespace(full_user=SimpleNamespace(id=42, about="Current bio"))
    monkeypatch.setattr(transport, "_new_client", lambda application, session: telegram)
    return telegram


@pytest.fixture
def service():
    return StoryTransport(
        SimpleNamespace(
            _require_ready=lambda: None,
            _settings=SimpleNamespace(
                telegram_client_publish_api_id=134,
                telegram_client_publish_api_hash="f" * 32,
            ),
            _active_session_internal=lambda project: "authorised",
        )
    )


async def test_own_avatar_first_bounded_static_gallery_and_metadata_stripped(client, service):
    gallery = await service.read(PROJECT_ID, 42)
    assert (gallery.display_name, gallery.username, gallery.about) == ("Alex G", "alx_photo", "Current bio")
    assert gallery.avatar_id == 7 and [p.id for p in gallery.photos] == [7, 2]
    client.get_profile_photos.assert_awaited_once_with(client.get_me.return_value, limit=10)
    for download in client.download_media.await_args_list:
        assert download.kwargs == {"thumb": "x", "file": bytes}
    with Image.open(BytesIO(gallery.photos[0].content)) as saved:
        assert saved.format == "JPEG" and saved.size == (800, 800)
        assert not saved.getexif()
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize("avatar", [None, 52])
async def test_pool_gallery_never_promotes_prior_photo_to_avatar(client, avatar):
    client.get_me.return_value = _identity(avatar)
    gallery = await read_gallery(client, 42)
    assert gallery.avatar_id is None
    assert [p.id for p in gallery.photos] == [2, 7]
    client.disconnect.assert_not_called()


async def test_pool_gallery_only_for_verified_account_and_intact_images(client):
    with pytest.raises(StoryTransportError, match="STORY_ACCOUNT_CHANGED"):
        await read_gallery(client, 11)
    client.assert_not_called()
    oversized = _photo()
    oversized.sizes = [types.PhotoSize(type="x", w=5000, h=5000, size=3000)]
    client.get_profile_photos.return_value = [_photo(3), oversized]
    client.download_media.return_value = b"unparseable"
    gallery = await read_gallery(client, 42)
    assert gallery.photos == () and gallery.avatar_id is None
    client.download_media.assert_awaited_once()


async def test_gallery_rejects_avatar_changed_during_read(client):
    client.get_me.side_effect = [_identity(), _identity(6)]
    with pytest.raises(StoryTransportError, match="STORY_AVATAR_CHANGED"):
        await read_gallery(client, 42)


@pytest.mark.parametrize(
    ("raw", "code", "seconds"),
    [
        ("STORY_SEND_FLOOD_WEEKLY_224", "STORY_WEEKLY_LIMIT", 224),
        ("STORY_SEND_FLOOD_MONTHLY_845888", "STORY_MONTHLY_LIMIT", 845888),
        ("STORIES_TOO_MUCH", "STORY_ACTIVE_LIMIT", None),
        ("PREMIUM_ACCOUNT_REQUIRED", "STORY_PREMIUM_REQUIRED", None),
        ("FLOOD_WAIT_12", "STORY_FLOOD_WAIT", 12),
    ],
)
@pytest.mark.parametrize("during_send", [False, True])
async def test_native_limits_before_upload_and_at_send(client, service, raw, code, seconds, during_send):
    available = types.stories.CanSendStoryCount(1)
    blocked = _rpc(raw, 420 if raw.startswith("FLOOD_WAIT") else 400)
    client.side_effect = [available, available, blocked] if during_send else [blocked]
    with pytest.raises(StoryTransportError) as caught:
        await service.publish(PROJECT_ID, 42, 7, _jpeg(), 6384)
    assert (caught.value.code, caught.value.retry_after, caught.value.uncertain) == (code, seconds, False)
    assert client.await_count == (3 if during_send else 1)
    assert client.upload_file.await_count == int(during_send)
    client.disconnect.assert_awaited_once()


async def test_connect_flood_and_read_errors_do_not_leak_provider_data(client, service):
    client.connect.side_effect = _rpc("FLOOD_WAIT_75", 420)
    with pytest.raises(StoryTransportError, match="STORY_FLOOD_WAIT") as caught:
        await service.read(PROJECT_ID, 42)
    assert caught.value.retry_after == 75
    client.connect.side_effect = None
    client.get_me.side_effect = RuntimeError("sensitive")
    with pytest.raises(StoryTransportError, match="STORY_UNAVAILABLE") as caught:
        await service.read(PROJECT_ID, 42)
    assert "sensitive" not in str(caught.value)
    assert caught.value.__context__ is None


async def test_no_upload_to_wrong_identity_or_without_capacity(client, service):
    with pytest.raises(StoryTransportError, match="STORY_ACCOUNT_CHANGED"):
        await service.publish(PROJECT_ID, 45, 7, _jpeg(), 6384)
    with pytest.raises(StoryTransportError, match="STORY_AVATAR_CHANGED"):
        await service.publish(PROJECT_ID, 42, 15, _jpeg(), 6384)
    client.return_value = types.stories.CanSendStoryCount(0)
    with pytest.raises(StoryTransportError, match="STORY_ACTIVE_LIMIT"):
        await service.publish(PROJECT_ID, 42, 7, _jpeg(), 6384)
    client.upload_file.assert_not_called()
    client.return_value = types.stories.CanSendStoryCount(2)
    assert await service.check(PROJECT_ID, 42, 7) == 2


async def test_avatar_rechecked_after_upload(client, service):
    client.get_me.side_effect = [_identity(), _identity(9)]
    client.return_value = types.stories.CanSendStoryCount(1)
    with pytest.raises(StoryTransportError, match="STORY_AVATAR_CHANGED"):
        await service.publish(PROJECT_ID, 42, 7, _jpeg(), 6384)
    client.upload_file.assert_awaited_once()
    client.assert_awaited_once()


async def test_publish_exact_reviewed_bytes_public_24h_without_text(client, service):
    available = types.stories.CanSendStoryCount(1)
    result = SimpleNamespace(updates=[types.UpdateStoryID(id=15, random_id=6384)])
    client.side_effect = [available, available, result]
    client.upload_file.return_value = types.InputFile(7, 1, "story.jpg", "digest")
    client.disconnect.side_effect = OSError("cleanup")
    jpeg = _jpeg()
    receipt = await service.publish(PROJECT_ID, 42, 7, jpeg, 6384)
    assert receipt.story_id == 15
    client.upload_file.assert_awaited_once_with(jpeg, file_name="story.jpg")
    before, after, send = [call.args[0] for call in client.await_args_list]
    for request in (before, after):
        assert isinstance(request, functions.stories.CanSendStoryRequest)
        assert isinstance(request.peer, types.InputPeerSelf)
    assert isinstance(send, functions.stories.SendStoryRequest)
    assert isinstance(send.peer, types.InputPeerSelf)
    assert isinstance(send.media, types.InputMediaUploadedPhoto)
    assert isinstance(send.privacy_rules[0], types.InputPrivacyValueAllowAll)
    assert send.caption is None and send.entities is None and send.media_areas is None
    assert send.period == 86400 and send.random_id == 6384 and not send.pinned
    assert bytes(send)


@pytest.mark.parametrize(
    "result",
    [
        TimeoutError(),
        SimpleNamespace(updates=[types.UpdateStoryID(id=15, random_id=16)]),
    ],
)
async def test_missing_exact_receipt_is_uncertain_no_retry(client, service, result):
    available = types.stories.CanSendStoryCount(1)
    client.side_effect = [available, available, result]
    with pytest.raises(StoryTransportError, match="STORY_UNCONFIRMED") as caught:
        await service.publish(PROJECT_ID, 42, 7, _jpeg(), 6384)
    assert caught.value.uncertain
    assert client.await_count == 3


@pytest.mark.parametrize("raise_error", [False, True])
async def test_revoke_during_upload_blocks_dispatch(client, service, raise_error):
    client.return_value = types.stories.CanSendStoryCount(1)

    def authorised():
        assert client.await_count == 2
        if raise_error:
            raise RuntimeError("private configuration")
        return False

    with pytest.raises(StoryTransportError) as caught:
        await service.publish(PROJECT_ID, 42, 7, _jpeg(), 6384, still_allowed=authorised)
    assert caught.value.code == ("STORY_UNAVAILABLE" if raise_error else "STORY_PAUSED")
    assert not caught.value.uncertain and client.await_count == 2


async def test_shared_story_client_auth_errors_are_sanitized_and_not_chained(client):
    client.connect.side_effect = RuntimeError("sensitive provider detail")
    with pytest.raises(StoryTransportError) as caught:
        async with transport.story_client(None, "owned session"):
            pytest.fail("unauthorised session")
    assert caught.value.code == "STORY_UNAVAILABLE"
    assert caught.value.__context__ is None
    assert "sensitive" not in repr(caught.value)
    client.disconnect.assert_awaited_once()
