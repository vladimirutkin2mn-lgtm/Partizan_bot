"""Telegram I/O for visual stories. Session selection and permissions stay outside the gallery."""

import asyncio
import re
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from io import BytesIO
from uuid import UUID

from PIL import Image
from telethon import TelegramClient, errors, functions, types

from app.account_pool_telegram import TelegramApplication, _new_client
from app.telegram_client_publishing import (
    TelegramStoryPublishResult,
    customer_telegram_client_publish_service,
)


@dataclass(frozen=True)
class Photo:
    id: int
    content: bytes = field(repr=False)


@dataclass(frozen=True)
class Gallery:
    display_name: str
    username: str | None
    about: str
    photos: tuple[Photo, ...]
    premium: bool = False
    avatar_id: int | None = None


class StoryTransportError(Exception):
    def __init__(self, code: str, retry_after: int | None = None, *, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.uncertain = uncertain


def _safe_error(exc: Exception, *, sending: bool = False) -> StoryTransportError:
    # Telethon 1.x maps the story window errors to a generic BadRequestError.
    message = str(getattr(exc, "message", ""))
    window = re.fullmatch(r"STORY_SEND_FLOOD_(WEEKLY|MONTHLY)_(\d{1,10})", message)
    if window:
        return StoryTransportError(f"STORY_{window[1]}_LIMIT", int(window[2]))
    if message == "STORIES_TOO_MUCH":
        return StoryTransportError("STORY_ACTIVE_LIMIT")
    if message == "PREMIUM_ACCOUNT_REQUIRED" or isinstance(exc, errors.PremiumAccountRequiredError):
        return StoryTransportError("STORY_PREMIUM_REQUIRED")
    if isinstance(exc, errors.FloodError):
        return StoryTransportError("STORY_FLOOD_WAIT", getattr(exc, "seconds", None))
    rejected = isinstance(exc, (errors.BadRequestError, errors.ForbiddenError, errors.UnauthorizedError))
    if sending and not rejected:
        return StoryTransportError("STORY_UNCONFIRMED", uncertain=True)
    return StoryTransportError("STORY_UNAVAILABLE")


async def _self(client: TelegramClient, expected_user_id: int):
    me = await client.get_me()
    if (
        type(expected_user_id) is not int
        or expected_user_id <= 0
        or getattr(me, "id", None) != expected_user_id
        or me.bot
        or me.deleted
    ):
        raise StoryTransportError("STORY_ACCOUNT_CHANGED")
    return me


def _size(size) -> int:
    if isinstance(size, types.PhotoSizeProgressive):
        return max(size.sizes, default=0)
    if isinstance(size, types.PhotoCachedSize):
        return len(size.bytes)
    return getattr(size, "size", 0)


async def _photo(client: TelegramClient, native: types.Photo) -> Photo | None:
    # A video avatar also has a static rendition. Download only that photo,
    # bounded before transfer, then re-encode without EXIF or other metadata.
    sizes = [
        size
        for size in native.sizes
        if 0 < _size(size) <= 2_000_000 and 0 < size.w <= 1600 and 0 < size.h <= 1600
    ]
    if not sizes:
        return None
    best = max(sizes, key=lambda size: size.w * size.h)
    data = await client.download_media(native, file=bytes, thumb=best.type)
    if not data or len(data) > 2_000_000:
        return None
    with Image.open(BytesIO(data), formats=("JPEG",)) as image:
        if max(image.size) > 1600:
            return None
        image.thumbnail((800, 800))
        output = BytesIO()
        image.convert("RGB").save(output, format="JPEG", quality=90)
        return Photo(native.id, output.getvalue())


async def read_gallery(client: TelegramClient, expected_user_id: int) -> Gallery:
    """Read a connected account's own photos. Never use an older photo as a missing avatar."""
    try:
        async with asyncio.timeout(35):
            me = await _self(client, expected_user_id)
            full = await client(functions.users.GetFullUserRequest(types.InputUserSelf()))
            if full.full_user.id != expected_user_id:
                raise StoryTransportError("STORY_ACCOUNT_CHANGED")
            avatar = getattr(me.photo, "photo_id", None)
            photos = {}
            for native in await client.get_profile_photos(me, limit=10):
                if not isinstance(native, types.Photo) or native.id in photos:
                    continue
                try:
                    photo = await _photo(client, native)
                except (Image.DecompressionBombError, Image.UnidentifiedImageError):
                    continue
                if photo:
                    photos[photo.id] = photo

            # A change while downloading must not mark the old image as current.
            latest = await _self(client, expected_user_id)
            if getattr(latest.photo, "photo_id", None) != avatar:
                raise StoryTransportError("STORY_AVATAR_CHANGED")
            return Gallery(
                display_name=" ".join(filter(None, (me.first_name, me.last_name))).strip(),
                username=me.username,
                about=full.full_user.about or "",
                photos=tuple(sorted(photos.values(), key=lambda photo: photo.id != avatar)),
                premium=bool(me.premium),
                avatar_id=avatar if avatar in photos else None,
            )
    except StoryTransportError:
        raise
    except Exception as exc:
        failure = _safe_error(exc)
    raise failure


async def _check(client: TelegramClient, expected_user_id: int, avatar_id: int) -> int:
    me = await _self(client, expected_user_id)
    if type(avatar_id) is not int or getattr(me.photo, "photo_id", None) != avatar_id:
        raise StoryTransportError("STORY_AVATAR_CHANGED")
    result = await client(functions.stories.CanSendStoryRequest(peer=types.InputPeerSelf()))
    # This is the remaining active slots count, not a daily, weekly or monthly budget.
    if not isinstance(result, types.stories.CanSendStoryCount):
        raise StoryTransportError("STORY_UNAVAILABLE")
    if result.count_remains <= 0:
        raise StoryTransportError("STORY_ACTIVE_LIMIT")
    return result.count_remains


@asynccontextmanager
async def story_client(application: TelegramApplication, session: str):
    """Open exactly the supplied session, without update traffic, flood sleeps or automatic retries."""
    client = None
    try:
        if not session:
            raise StoryTransportError("STORY_UNAVAILABLE")
        client = _new_client(application, session)
        async with asyncio.timeout(15):
            await client.connect()
        yield client
        return
    except StoryTransportError:
        raise
    except Exception as exc:
        failure = _safe_error(exc)
    finally:
        if client is not None:
            with suppress(Exception):
                async with asyncio.timeout(5):
                    await client.disconnect()
    # Do not chain provider exceptions that may include private account details.
    raise failure


class StoryTransport:
    def __init__(self, publisher=None):
        self._publisher = publisher or customer_telegram_client_publish_service

    def _connected(self, project_id: UUID):
        try:
            self._publisher._require_ready()
            settings = self._publisher._settings
            application = TelegramApplication(
                name="customer",
                roles={"PUBLISH"},
                api_id=settings.telegram_client_publish_api_id,
                api_hash=settings.telegram_client_publish_api_hash,
            )
            return story_client(application, self._publisher._active_session_internal(project_id))
        except Exception as exc:
            failure = _safe_error(exc)
        raise failure

    async def read(self, project_id: UUID, expected_user_id: int) -> Gallery:
        async with self._connected(project_id) as client:
            return await read_gallery(client, expected_user_id)

    async def check(self, project_id: UUID, expected_user_id: int, avatar_id: int) -> int:
        async with self._connected(project_id) as client, asyncio.timeout(15):
            return await _check(client, expected_user_id, avatar_id)

    async def publish(
        self,
        project_id: UUID,
        expected_user_id: int,
        avatar_id: int,
        content: bytes,
        random_id: int,
        *,
        still_allowed: Callable[[], bool] | None = None,
        filename: str = "story.jpg",
        noforwards: bool = False,
    ) -> TelegramStoryPublishResult:
        if not content or not 0 < random_id < 2**63:
            raise StoryTransportError("STORY_UNAVAILABLE")
        async with self._connected(project_id) as client:
            async with asyncio.timeout(45):
                await _check(client, expected_user_id, avatar_id)
                uploaded = await client.upload_file(content, file_name=filename)
                # A different Telegram client can change the avatar or use the last
                # slot during upload. The final check uses the very same session.
                await _check(client, expected_user_id, avatar_id)
            request = functions.stories.SendStoryRequest(
                peer=types.InputPeerSelf(),
                media=types.InputMediaUploadedPhoto(file=uploaded),
                privacy_rules=[types.InputPrivacyValueAllowAll()],
                random_id=random_id,
                period=86400,
                noforwards=noforwards,
            )
            if still_allowed is not None and not still_allowed():
                raise StoryTransportError("STORY_PAUSED")
            try:
                async with asyncio.timeout(30):
                    response = await client(request)
                for update in response.updates:
                    if isinstance(update, types.UpdateStoryID) and update.random_id == random_id:
                        return TelegramStoryPublishResult(story_id=update.id, published_at=datetime.now(UTC))
            except Exception as exc:
                failure = _safe_error(exc, sending=True)
            else:
                failure = StoryTransportError("STORY_UNCONFIRMED", uncertain=True)
            raise failure
