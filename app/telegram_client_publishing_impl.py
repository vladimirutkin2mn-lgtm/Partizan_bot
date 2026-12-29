from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import secrets
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, HttpUrl, SecretStr, field_validator
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession
from telethon.tl import functions as telegram_functions
from telethon.tl import types as telegram_types

from app.action_preparation_basis import ACTION_BASIS_NAMESPACE, content_fingerprint
from app.channel_execution import PublisherMode
from app.config import Settings, get_settings
from app.customer_funnel import customer_funnel_service
from app.database_advisory_lock import postgres_session_advisory_lock, runtime_advisory_lock
from app.distribution_execution_schemas import DistributionActionExecutionRequest
from app.distribution_execution_service import distribution_execution_service
from app.distribution_types import (
    DistributionActionStatus,
    DistributionActionType,
    DistributionPlatform,
)
from app.provider_secret_store import (
    TELEGRAM_LOGIN_SECRET_PREFIX,
    TELEGRAM_SESSION_SECRET_PREFIX,
    ProviderSecretStore,
    provider_secret_store,
)
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_group_cadence import group_delivery_status
from app.telegram_group_delivery import GROUP_LOCK, group_action
from app.telegram_group_format import GROUP_REPLY_WINDOW
from app.telegram_group_suitability import MIN_GROUP_MEMBERS
from app.telegram_group_target_guard import group_target_allowed
from app.telegram_message_cadence import (
    CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
    TELEGRAM_ACCOUNT_MESSAGE_INTERVAL,
    TELEGRAM_CHANNEL_COMMENT_INTERVAL,
    telegram_message_history,
)
from app.telegram_participation_target import channel_post_fingerprint
from app.telegram_publication_language import PUBLICATION_LANGUAGE_NOTICE, action_language_allowed
from app.telegram_research import latest_group_entry

CUSTOMER_TELEGRAM_LOGIN_NAMESPACE = "customer_telegram_login"
CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE = "customer_telegram_connection"
CUSTOMER_TELEGRAM_PUBLISH_GUARD_NAMESPACE = "customer_telegram_publish_guard"

_LOGIN_TTL = timedelta(minutes=10)
_DUPLICATE_WINDOW = timedelta(hours=24)
_DAILY_WINDOW = timedelta(hours=24)
_MIN_PUBLISH_INTERVAL = timedelta(seconds=60)
_MAX_PUBLISHES_PER_DAY = 10
_MAX_CONTENT_LENGTH = 4000
_MIN_INTERVENING_CHANNEL_POSTS = 2
_CHANNEL_POST_HISTORY_LIMIT = 64
_MAX_PROFILE_ABOUT_LENGTH = 70
_MAX_PROFILE_FIRST_NAME_LENGTH = 64
_MAX_PROFILE_LAST_NAME_LENGTH = 64
_MAX_PROFILE_AVATAR_BYTES = 10 * 1024 * 1024
_PHONE_PATTERN = re.compile(r"^\+[1-9][0-9]{7,15}$")
_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{5,32}$")


class CustomerTelegramClientPublishError(RuntimeError):
    pass


class TelegramPublishCadenceError(CustomerTelegramClientPublishError):
    """This message must wait before an attempt can be made."""


class TelegramClientPublishTransportError(RuntimeError):
    def __init__(
        self,
        code: str,
        *,
        restriction_signal: str | None = None,
        required_stars: int | None = None,
    ) -> None:
        super().__init__(code)
        self.required_stars = required_stars
        self.code = code
        self.restriction_signal = restriction_signal


class TelegramLoginStatus(StrEnum):
    CODE_SENT = "CODE_SENT"
    PASSWORD_REQUIRED = "PASSWORD_REQUIRED"


class TelegramConnectionStatus(StrEnum):
    DISCONNECTED = "DISCONNECTED"
    ACTIVE = "ACTIVE"


class TelegramClientPublishOutcome(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    EXECUTED = "EXECUTED"
    FAILED = "FAILED"
    UNAVAILABLE = "UNAVAILABLE"


class TelegramLoginStartRequest(BaseModel):
    phone_number: str = Field(min_length=8, max_length=17)

    @field_validator("phone_number")
    @classmethod
    def validate_phone_number(cls, value: str) -> str:
        normalized = value.strip().replace(" ", "").replace("-", "")
        if not _PHONE_PATTERN.fullmatch(normalized):
            raise ValueError("Use an international Telegram phone number such as +15551234567")
        return normalized


class TelegramLoginConfirmRequest(BaseModel):
    challenge_id: UUID
    code: SecretStr
    password: SecretStr | None = None

    @field_validator("code")
    @classmethod
    def validate_code(cls, value: SecretStr) -> SecretStr:
        normalized = value.get_secret_value().strip()
        if not normalized or len(normalized) > 12:
            raise ValueError("Telegram login code is invalid")
        return SecretStr(normalized)

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        normalized = value.get_secret_value()
        if not normalized or len(normalized) > 256:
            raise ValueError("Telegram two-factor password is invalid")
        return SecretStr(normalized)


class TelegramPublishRequest(BaseModel):
    retry: bool = False
    expected_telegram_user_id: int | None = None


class TelegramLoginChallengeView(BaseModel):
    challenge_id: UUID
    status: TelegramLoginStatus
    phone_hint: str
    expires_at: datetime


class TelegramConnectionView(BaseModel):
    status: TelegramConnectionStatus
    telegram_user_id: int | None = None
    username: str | None = None
    display_name: str | None = None
    connected_at: datetime | None = None
    last_verified_at: datetime | None = None


class TelegramClientPublishReceipt(BaseModel):
    action_id: UUID
    outcome: TelegramClientPublishOutcome
    message: str
    external_reference: str | None = Field(default=None, max_length=500)
    executed_url: HttpUrl | None = None
    published_at: datetime | None = None
    metadata: dict = Field(default_factory=dict)
    created_at: datetime


class TelegramClientIdentity(BaseModel):
    user_id: int
    username: str | None = None
    display_name: str | None = None


class TelegramLoginStartResult(BaseModel):
    session: str
    phone_code_hash: str


class TelegramLoginCompleteResult(BaseModel):
    session: str
    password_required: bool = False
    identity: TelegramClientIdentity | None = None


class TelegramPublishResult(BaseModel):
    peer_id: int
    message_id: int
    published_at: datetime
    executed_url: HttpUrl
    source_community_id: int | None = None


class TelegramChannelInviteSnapshot(BaseModel):
    link: str = Field(min_length=5, max_length=500)
    usage: int = Field(default=0, ge=0)
    requested: int = Field(default=0, ge=0)
    revoked: bool = False


class TelegramStoryPublishResult(BaseModel):
    story_id: int = Field(gt=0)
    published_at: datetime


class TelegramStoryViewsSnapshot(BaseModel):
    story_id: int = Field(gt=0)
    views_count: int = Field(default=0, ge=0)
    forwards_count: int = Field(default=0, ge=0)
    reactions_count: int = Field(default=0, ge=0)


class TelegramProfilePhotoReference(BaseModel):
    photo_id: int
    access_hash: int
    file_reference_b64: str = Field(min_length=1, max_length=16384)


class TelegramProfileSnapshot(BaseModel):
    about: str = Field(default="", max_length=512)
    username: str | None = None
    display_name: str | None = None
    first_name: str = ""
    last_name: str = ""
    avatar: TelegramProfilePhotoReference | None = None


@dataclass(frozen=True)
class TelegramPublishTarget:
    username: str
    reply_to_message_id: int | None
    previous_channel_post_id: int | None = None
    expected_source_community_id: int | None = None
    literal_review_text: bool = False
    expected_reply_text_sha256: str | None = None
    expected_sender_id: int | None = None
    expected_comment_post: str | None = None


class TelegramClientPublishTransport(Protocol):
    async def begin_login(self, phone_number: str) -> TelegramLoginStartResult: ...

    async def complete_login(
        self,
        *,
        session: str,
        phone_number: str,
        phone_code_hash: str,
        code: str,
        password: str | None,
    ) -> TelegramLoginCompleteResult: ...

    async def profile(self, *, session: str) -> TelegramProfileSnapshot: ...

    async def update_profile_about(
        self,
        *,
        session: str,
        about: str,
    ) -> TelegramProfileSnapshot: ...

    async def update_profile(
        self,
        *,
        session: str,
        about: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> TelegramProfileSnapshot: ...

    async def upload_profile_photo(
        self,
        *,
        session: str,
        content: bytes,
        filename: str,
    ) -> TelegramProfileSnapshot: ...

    async def restore_profile_photo(
        self,
        *,
        session: str,
        avatar: TelegramProfilePhotoReference | None,
    ) -> TelegramProfileSnapshot: ...

    async def create_channel_invite(
        self,
        *,
        session: str,
        channel_username: str,
        title: str,
    ) -> TelegramChannelInviteSnapshot: ...

    async def channel_invite(
        self,
        *,
        session: str,
        channel_username: str,
        link: str,
    ) -> TelegramChannelInviteSnapshot: ...

    async def story_views(
        self,
        *,
        session: str,
        story_id: int,
    ) -> TelegramStoryViewsSnapshot: ...

    async def delete_story(
        self,
        *,
        session: str,
        story_id: int,
    ) -> None: ...

    async def publish(
        self,
        *,
        session: str,
        target: TelegramPublishTarget,
        action_type: DistributionActionType,
        text: str,
    ) -> TelegramPublishResult: ...


class TelethonClientPublishTransport:
    """Telethon user-session transport with no join, invite, participant or DM operations."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()

    async def begin_login(self, phone_number: str) -> TelegramLoginStartResult:
        client = self._client()
        try:
            await client.connect()
            sent = await client.send_code_request(phone_number)
            return TelegramLoginStartResult(
                session=client.session.save(),
                phone_code_hash=str(sent.phone_code_hash),
            )
        except Exception as exc:
            raise self._safe_error(exc, "LOGIN_START_FAILED") from None
        finally:
            await client.disconnect()

    async def complete_login(
        self,
        *,
        session: str,
        phone_number: str,
        phone_code_hash: str,
        code: str,
        password: str | None,
    ) -> TelegramLoginCompleteResult:
        client = self._client(session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                try:
                    await client.sign_in(
                        phone=phone_number,
                        code=code,
                        phone_code_hash=phone_code_hash,
                    )
                except SessionPasswordNeededError:
                    if password is None:
                        return TelegramLoginCompleteResult(
                            session=client.session.save(),
                            password_required=True,
                        )
                    await client.sign_in(password=password)
            me = await client.get_me()
            if me is None or not getattr(me, "id", None):
                raise TelegramClientPublishTransportError("IDENTITY_NOT_AVAILABLE")
            first_name = str(getattr(me, "first_name", "") or "").strip()
            last_name = str(getattr(me, "last_name", "") or "").strip()
            display_name = " ".join(part for part in (first_name, last_name) if part) or None
            return TelegramLoginCompleteResult(
                session=client.session.save(),
                identity=TelegramClientIdentity(
                    user_id=int(me.id),
                    username=(str(me.username) if getattr(me, "username", None) else None),
                    display_name=display_name,
                ),
            )
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            raise self._safe_error(exc, "LOGIN_CONFIRM_FAILED") from None
        finally:
            await client.disconnect()

    async def profile(self, *, session: str) -> TelegramProfileSnapshot:
        client = self._client(session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramClientPublishTransportError("SESSION_NOT_AUTHORIZED")
            return await self._profile_snapshot(client)
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            raise self._safe_error(exc, "PROFILE_READ_FAILED") from None
        finally:
            await client.disconnect()

    async def update_profile_about(
        self,
        *,
        session: str,
        about: str,
    ) -> TelegramProfileSnapshot:
        return await self.update_profile(session=session, about=about)

    async def update_profile(
        self,
        *,
        session: str,
        about: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> TelegramProfileSnapshot:
        client = self._client(session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramClientPublishTransportError("SESSION_NOT_AUTHORIZED")
            await client(
                telegram_functions.account.UpdateProfileRequest(
                    about=about,
                    first_name=first_name,
                    last_name=last_name,
                )
            )
            return await self._profile_snapshot(client)
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            raise self._safe_error(exc, "PROFILE_UPDATE_FAILED") from None
        finally:
            await client.disconnect()

    async def upload_profile_photo(
        self,
        *,
        session: str,
        content: bytes,
        filename: str,
    ) -> TelegramProfileSnapshot:
        client = self._client(session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramClientPublishTransportError("SESSION_NOT_AUTHORIZED")
            uploaded = await client.upload_file(content, file_name=filename)
            await client(
                telegram_functions.photos.UploadProfilePhotoRequest(
                    file=uploaded,
                )
            )
            return await self._profile_snapshot(client)
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            raise self._safe_error(exc, "PROFILE_PHOTO_UPDATE_FAILED") from None
        finally:
            await client.disconnect()

    async def restore_profile_photo(
        self,
        *,
        session: str,
        avatar: TelegramProfilePhotoReference | None,
    ) -> TelegramProfileSnapshot:
        client = self._client(session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramClientPublishTransportError("SESSION_NOT_AUTHORIZED")
            if avatar is None:
                current = await self._profile_snapshot(client)
                if current.avatar is not None:
                    await client(
                        telegram_functions.photos.DeletePhotosRequest(
                            id=[self._input_photo(current.avatar)]
                        )
                    )
            else:
                await client(
                    telegram_functions.photos.UpdateProfilePhotoRequest(
                        id=self._input_photo(avatar)
                    )
                )
            return await self._profile_snapshot(client)
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            raise self._safe_error(exc, "PROFILE_PHOTO_RESTORE_FAILED") from None
        finally:
            await client.disconnect()

    async def create_channel_invite(
        self,
        *,
        session: str,
        channel_username: str,
        title: str,
    ) -> TelegramChannelInviteSnapshot:
        client = self._client(session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramClientPublishTransportError("SESSION_NOT_AUTHORIZED")
            entity = await self._channel_entity(client, channel_username)
            invite = await client(
                telegram_functions.messages.ExportChatInviteRequest(
                    peer=entity,
                    title=title,
                )
            )
            return self._invite_snapshot(invite)
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            raise self._safe_error(exc, "CHANNEL_INVITE_CREATE_FAILED") from None
        finally:
            await client.disconnect()

    async def channel_invite(
        self,
        *,
        session: str,
        channel_username: str,
        link: str,
    ) -> TelegramChannelInviteSnapshot:
        client = self._client(session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramClientPublishTransportError("SESSION_NOT_AUTHORIZED")
            entity = await self._channel_entity(client, channel_username)
            result = await client(
                telegram_functions.messages.GetExportedChatInviteRequest(
                    peer=entity,
                    link=link,
                )
            )
            invite = getattr(result, "invite", result)
            return self._invite_snapshot(invite)
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            raise self._safe_error(exc, "CHANNEL_INVITE_READ_FAILED") from None
        finally:
            await client.disconnect()

    async def story_views(
        self,
        *,
        session: str,
        story_id: int,
    ) -> TelegramStoryViewsSnapshot:
        client = self._client(session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramClientPublishTransportError("SESSION_NOT_AUTHORIZED")
            result = await client(
                telegram_functions.stories.GetStoriesViewsRequest(
                    peer=telegram_types.InputPeerSelf(),
                    id=[story_id],
                )
            )
            views = list(getattr(result, "views", []) or [])
            if not views:
                raise TelegramClientPublishTransportError("STORY_NOT_FOUND")
            item = views[0]
            return TelegramStoryViewsSnapshot(
                story_id=story_id,
                views_count=int(getattr(item, "views_count", 0) or 0),
                forwards_count=int(getattr(item, "forwards_count", 0) or 0),
                reactions_count=int(getattr(item, "reactions_count", 0) or 0),
            )
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            raise self._safe_error(exc, "STORY_VIEWS_READ_FAILED") from None
        finally:
            await client.disconnect()

    async def delete_story(
        self,
        *,
        session: str,
        story_id: int,
    ) -> None:
        client = self._client(session)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramClientPublishTransportError("SESSION_NOT_AUTHORIZED")
            await client(
                telegram_functions.stories.DeleteStoriesRequest(
                    peer=telegram_types.InputPeerSelf(),
                    id=[story_id],
                )
            )
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            raise self._safe_error(exc, "STORY_DELETE_FAILED") from None
        finally:
            await client.disconnect()

    async def publish(
        self,
        *,
        session: str,
        target: TelegramPublishTarget,
        action_type: DistributionActionType,
        text: str,
    ) -> TelegramPublishResult:
        client = self._client(session)
        send_started = False
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramClientPublishTransportError("SESSION_NOT_AUTHORIZED")
            entity = await client.get_entity(f"@{target.username}")
            if not isinstance(entity, telegram_types.Channel):
                raise TelegramClientPublishTransportError("COMMUNITY_TARGET_REQUIRED")
            if (
                target.expected_source_community_id is not None
                and entity.id != target.expected_source_community_id
            ):
                raise TelegramClientPublishTransportError("COMMUNITY_TARGET_CHANGED")
            if action_type in {DistributionActionType.REPLY, DistributionActionType.STANDALONE_POST}:
                count = getattr(entity, "participants_count", None)
                if type(count) is int and count < MIN_GROUP_MEMBERS:
                    raise TelegramClientPublishTransportError("GROUP_TOO_SMALL")
            sender = target.expected_sender_id
            if action_type == DistributionActionType.REPLY or sender is not None:
                if not target.expected_source_community_id or (
                    action_type != DistributionActionType.COMMENT and not getattr(entity, "megagroup", False)
                ):
                    raise TelegramClientPublishTransportError("INVALID_GROUP_MESSAGE_CONTEXT")
                if (
                    type(sender) is not int or sender <= 0
                    or getattr(await client.get_me(), "id", None) != sender
                ):
                    raise TelegramClientPublishTransportError("PUBLISHER_ACCOUNT_CHANGED")
            await self._require_latest_reply_target(client, entity, action_type, target)
            send_options = self._send_message_thread_kwargs(action_type, target)
            if target.literal_review_text:
                send_options["parse_mode"] = None
            if action_type in {DistributionActionType.STANDALONE_POST, DistributionActionType.REPLY}:
                from app.telegram_paid_messages import group_message_price

                price = await group_message_price(client, entity)
                if price != 0:
                    raise TelegramClientPublishTransportError(
                        "PAID_MESSAGE_REQUIRED" if price else "MESSAGE_PRICE_UNKNOWN",
                        required_stars=price,
                    )
            send_started = True
            message = await client.send_message(entity, text, **send_options)
            published_at = message.date
            if published_at.tzinfo is None:
                published_at = published_at.replace(tzinfo=UTC)
            return TelegramPublishResult(
                peer_id=self._message_peer_id(message, fallback=int(entity.id)),
                message_id=int(message.id),
                published_at=published_at,
                executed_url=self._executed_url(action_type, target, int(message.id)),
                source_community_id=int(entity.id),
            )
        except TelegramClientPublishTransportError:
            raise
        except Exception as exc:
            fallback = (
                "PUBLISH_PRECHECK_FAILED"
                if target.literal_review_text and not send_started
                else "PUBLISH_FAILED"
            )
            raise self._safe_error(exc, fallback) from None
        finally:
            await client.disconnect()

    async def _require_latest_reply_target(
        self,
        client,
        entity,
        action_type: DistributionActionType,
        target: TelegramPublishTarget,
    ) -> None:
        """Fail closed when a drafted COMMENT/REPLY no longer targets the latest message.

        The check runs on the publisher's connected account immediately before send;
        it does not rewrite the prepared action or cause an extra LLM call.
        """
        if action_type not in {
            DistributionActionType.COMMENT,
            DistributionActionType.REPLY,
        }:
            return
        if target.reply_to_message_id is None:
            raise TelegramClientPublishTransportError("MESSAGE_TARGET_REQUIRED")
        reply = action_type == DistributionActionType.REPLY
        peer = target.expected_source_community_id
        if reply and (
            type(peer) is not int or peer <= 0 or getattr(entity, "id", None) != peer
            or not getattr(entity, "megagroup", False) or not target.expected_reply_text_sha256
        ):
            raise TelegramClientPublishTransportError("INVALID_GROUP_MESSAGE_CONTEXT")
        previous_post_id = (
            target.previous_channel_post_id if action_type == DistributionActionType.COMMENT else None
        )
        try:
            messages = await client.get_messages(
                entity, limit=_CHANNEL_POST_HISTORY_LIMIT if previous_post_id is not None else 1
            )
            latest = messages[0] if messages else None
            if reply:
                # As at preflight, skip only service events, never our own or a newer post.
                latest = await latest_group_entry(
                    client, entity, peer, latest, expected_id=target.reply_to_message_id,
                )
        except Exception as exc:
            code = (
                "CHANNEL_POST_GAP_CHECK_FAILED"
                if previous_post_id is not None
                else "LATEST_MESSAGE_CHECK_FAILED"
            )
            raise TelegramClientPublishTransportError(code) from exc
        if previous_post_id is not None:
            latest = next((message for message in messages if self._is_channel_post(message)), None)
        latest_id = int(getattr(latest, "id", 0) or 0)
        if latest_id <= 0:
            raise TelegramClientPublishTransportError("LATEST_MESSAGE_UNKNOWN")
        if latest_id != target.reply_to_message_id:
            raise TelegramClientPublishTransportError("TARGET_NO_LONGER_LATEST")
        if target.expected_comment_post:
            if (
                action_type != DistributionActionType.COMMENT or getattr(entity, "megagroup", False)
                or not getattr(getattr(latest, "replies", None), "comments", False)
                or channel_post_fingerprint(
                    getattr(entity, "id", None), latest_id, getattr(latest, "message", None),
                    getattr(latest, "date", None),
                ) != target.expected_comment_post
            ):
                raise TelegramClientPublishTransportError("TARGET_MESSAGE_CHANGED")
        if reply:
            if getattr(getattr(latest, "peer_id", None), "channel_id", None) != peer:
                raise TelegramClientPublishTransportError("COMMUNITY_TARGET_CHANGED")
            if getattr(latest, "out", None) is True:
                raise TelegramClientPublishTransportError("TARGET_IS_OWN_MESSAGE")
            if getattr(latest, "out", None) is not False:
                raise TelegramClientPublishTransportError("LATEST_MESSAGE_UNKNOWN")
            published = getattr(latest, "date", None)
            now = datetime.now(UTC)
            if (
                not isinstance(published, datetime) or published.utcoffset() is None
                or not published <= now < published + GROUP_REPLY_WINDOW
            ):
                raise TelegramClientPublishTransportError("TARGET_MESSAGE_STALE")
            text = getattr(latest, "message", None)
            if (
                not isinstance(text, str) or not text.strip()
                or content_fingerprint(text.strip()) != target.expected_reply_text_sha256
            ):
                raise TelegramClientPublishTransportError("TARGET_MESSAGE_CHANGED")
        if previous_post_id is not None:
            self._require_channel_post_gap(messages, latest, previous_post_id, latest_id)

    @staticmethod
    def _is_channel_post(message) -> bool:
        return message is not None and not isinstance(
            message, (telegram_types.MessageEmpty, telegram_types.MessageService)
        )

    @classmethod
    def _require_channel_post_gap(cls, messages, latest, previous_post_id: int, latest_id: int) -> None:
        """Count intervening posts, grouping the individual messages of an album."""
        albums = {getattr(latest, "grouped_id", None)}
        previous = next(
            (message for message in messages if getattr(message, "id", None) == previous_post_id), None
        )
        if previous is not None:
            albums.add(getattr(previous, "grouped_id", None))
        posts = 0
        oldest_album = None
        for message in messages:
            if not cls._is_channel_post(message):
                continue
            message_id = int(getattr(message, "id", 0) or 0)
            if not previous_post_id < message_id < latest_id:
                continue
            album = getattr(message, "grouped_id", None)
            if album is not None and album in albums:
                continue
            if album is not None:
                albums.add(album)
            posts += 1
            oldest_album = album
        if previous is None and oldest_album is not None:
            # If the old post is no longer visible, its remaining album
            # messages could be the earliest result after that post.
            posts -= 1
        if posts < _MIN_INTERVENING_CHANNEL_POSTS:
            raise TelegramClientPublishTransportError("CHANNEL_POST_GAP")

    def _send_message_thread_kwargs(
        self,
        action_type: DistributionActionType,
        target: TelegramPublishTarget,
    ) -> dict[str, int]:
        if action_type == DistributionActionType.COMMENT:
            if target.reply_to_message_id is None:
                raise TelegramClientPublishTransportError("COMMENT_TARGET_REQUIRED")
            return {"comment_to": target.reply_to_message_id}
        if action_type == DistributionActionType.REPLY:
            if target.reply_to_message_id is None:
                raise TelegramClientPublishTransportError("REPLY_TARGET_REQUIRED")
            return {"reply_to": target.reply_to_message_id}
        return {}

    def _executed_url(
        self,
        action_type: DistributionActionType,
        target: TelegramPublishTarget,
        message_id: int,
    ) -> str:
        if (
            action_type == DistributionActionType.COMMENT
            and target.reply_to_message_id is not None
        ):
            return (
                f"https://t.me/{target.username}/{target.reply_to_message_id}"
                f"?comment={message_id}"
            )
        return f"https://t.me/{target.username}/{message_id}"

    def _message_peer_id(self, message, *, fallback: int) -> int:
        peer = getattr(message, "peer_id", None)
        for attribute in ("channel_id", "chat_id", "user_id"):
            value = getattr(peer, attribute, None)
            if value is not None:
                return int(value)
        return fallback

    async def _channel_entity(
        self,
        client: TelegramClient,
        channel_username: str,
    ):
        normalized = channel_username.strip().lstrip("@")
        if not _USERNAME_PATTERN.fullmatch(normalized):
            raise TelegramClientPublishTransportError("CHANNEL_USERNAME_INVALID")
        entity = await client.get_entity(f"@{normalized}")
        if not isinstance(entity, telegram_types.Channel):
            raise TelegramClientPublishTransportError("CHANNEL_TARGET_REQUIRED")
        return entity

    def _invite_snapshot(self, invite) -> TelegramChannelInviteSnapshot:
        link = str(getattr(invite, "link", "") or "").strip()
        if not link:
            raise TelegramClientPublishTransportError("CHANNEL_INVITE_NOT_AVAILABLE")
        usage = getattr(invite, "usage", None)
        requested = getattr(invite, "requested", None)
        return TelegramChannelInviteSnapshot(
            link=link,
            usage=int(usage or 0),
            requested=int(requested or 0),
            revoked=bool(getattr(invite, "revoked", False)),
        )

    async def _profile_snapshot(self, client: TelegramClient) -> TelegramProfileSnapshot:
        me = await client.get_me()
        if me is None or not getattr(me, "id", None):
            raise TelegramClientPublishTransportError("IDENTITY_NOT_AVAILABLE")
        full = await client(telegram_functions.users.GetFullUserRequest(id=me))
        about = str(getattr(getattr(full, "full_user", None), "about", "") or "")
        first_name = str(getattr(me, "first_name", "") or "").strip()
        last_name = str(getattr(me, "last_name", "") or "").strip()
        display_name = " ".join(part for part in (first_name, last_name) if part) or None

        avatar = None
        photos = await client.get_profile_photos(me, limit=1)
        if photos:
            photo = photos[0]
            if isinstance(photo, telegram_types.Photo):
                file_reference = bytes(getattr(photo, "file_reference", b"") or b"")
                access_hash = getattr(photo, "access_hash", None)
                if file_reference and access_hash is not None:
                    avatar = TelegramProfilePhotoReference(
                        photo_id=int(photo.id),
                        access_hash=int(access_hash),
                        file_reference_b64=base64.b64encode(file_reference).decode("ascii"),
                    )

        return TelegramProfileSnapshot(
            about=about,
            username=(str(me.username) if getattr(me, "username", None) else None),
            display_name=display_name,
            first_name=first_name,
            last_name=last_name,
            avatar=avatar,
        )

    def _input_photo(
        self,
        avatar: TelegramProfilePhotoReference,
    ) -> telegram_types.InputPhoto:
        return telegram_types.InputPhoto(
            id=avatar.photo_id,
            access_hash=avatar.access_hash,
            file_reference=base64.b64decode(avatar.file_reference_b64),
        )

    def _client(self, session: str = "") -> TelegramClient:
        api_id = self._settings.telegram_client_publish_api_id
        api_hash = self._settings.telegram_client_publish_api_hash
        if api_id is None or api_hash is None:
            raise TelegramClientPublishTransportError("CLIENT_PUBLISH_API_NOT_CONFIGURED")
        return TelegramClient(
            StringSession(session),
            api_id,
            api_hash.get_secret_value(),
        )

    def _safe_error(self, exc: Exception, fallback: str) -> TelegramClientPublishTransportError:
        from app.telegram_paid_messages import paid_message_error_price

        price = paid_message_error_price(exc)
        if price is not None:
            return TelegramClientPublishTransportError("PAID_MESSAGE_REQUIRED", required_stars=price or None)
        name = type(exc).__name__
        mapping = {
            "ChatWriteForbiddenError": ("WRITE_FORBIDDEN", "WRITE_RESTRICTED"),
            "UserBannedInChannelError": ("ACCOUNT_BANNED_IN_COMMUNITY", "ACCOUNT_RESTRICTED"),
            "SlowModeWaitError": ("SLOW_MODE", "SLOW_MODE"),
            "FloodWaitError": ("RATE_LIMITED", None),
            "ChannelPrivateError": ("COMMUNITY_NOT_ACCESSIBLE", "COMMUNITY_RESTRICTED"),
            "PhoneCodeInvalidError": ("LOGIN_CODE_INVALID", None),
            "PhoneCodeExpiredError": ("LOGIN_CODE_EXPIRED", None),
            "PasswordHashInvalidError": ("TWO_FACTOR_PASSWORD_INVALID", None),
            "AboutTooLongError": ("PROFILE_ABOUT_TOO_LONG", None),
            "FirstNameInvalidError": ("PROFILE_NAME_INVALID", None),
            "ImageProcessFailedError": ("PROFILE_PHOTO_INVALID", None),
            "PhotoCropSizeSmallError": ("PROFILE_PHOTO_TOO_SMALL", None),
            "ChatAdminRequiredError": ("CHANNEL_ADMIN_REQUIRED", None),
            "InviteHashExpiredError": ("CHANNEL_INVITE_EXPIRED", None),
            "UsernameInvalidError": ("CHANNEL_USERNAME_INVALID", None),
            "UsernameNotOccupiedError": ("CHANNEL_NOT_FOUND", None),
            "BoostsRequiredError": ("STORY_BOOSTS_REQUIRED", None),
            "MediaCaptionTooLongError": ("STORY_CAPTION_TOO_LONG", None),
            "MediaEmptyError": ("STORY_MEDIA_EMPTY", None),
            "MediaFileInvalidError": ("STORY_MEDIA_INVALID", None),
            "MediaTypeInvalidError": ("STORY_MEDIA_TYPE_INVALID", None),
            "StoryIdEmptyError": ("STORY_NOT_FOUND", None),
            "StoriesNeverCreatedError": ("STORY_NOT_FOUND", None),
            "StoryPeriodInvalidError": ("STORY_PERIOD_INVALID", None),
        }
        code, restriction = mapping.get(name, (fallback, None))
        return TelegramClientPublishTransportError(code, restriction_signal=restriction)


class CustomerTelegramClientPublishService:
    def __init__(
        self,
        *,
        store: RuntimeStateStore | None = None,
        settings: Settings | None = None,
        secret_store: ProviderSecretStore | None = None,
        transport: TelegramClientPublishTransport | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._settings = settings or get_settings()
        self._secret_store = secret_store or provider_secret_store
        self._transport = transport or TelethonClientPublishTransport(self._settings)
        self._publish_lock = asyncio.Lock()

    def readiness_blocker(self) -> str | None:
        if self._settings.telegram_client_publish_provider != "telethon":
            return "Telegram client-owned publishing provider is unavailable"
        if not self._settings.telegram_client_publish_public_ready:
            return "Telegram client-owned publishing is not enabled for customers yet"
        if (
            self._settings.telegram_client_publish_api_id is None
            or self._settings.telegram_client_publish_api_hash is None
        ):
            return "Telegram client-owned publishing API credentials are not configured"
        if self._settings.provider_secret_encryption_key is None:
            return "Encrypted provider secret storage is not configured"
        return None

    async def begin_login(
        self,
        project_id: UUID,
        customer_token: str,
        payload: TelegramLoginStartRequest,
    ) -> TelegramLoginChallengeView:
        customer_funnel_service.get_project_payload(project_id, customer_token)
        self._require_ready()
        result = await self._transport.begin_login(payload.phone_number)
        now = datetime.now(UTC)
        challenge_id = uuid4()
        secret_reference = self._secret_store.create_reference(
            prefix=TELEGRAM_LOGIN_SECRET_PREFIX
        )
        self._secret_store.put(
            secret_reference,
            json.dumps(
                {
                    "phone_number": payload.phone_number,
                    "phone_code_hash": result.phone_code_hash,
                    "session": result.session,
                }
            ),
        )
        record = {
            "challenge_id": str(challenge_id),
            "project_id": str(project_id),
            "secret_reference": secret_reference,
            "phone_hint": self._mask_phone(payload.phone_number),
            "created_at": now.isoformat(),
            "expires_at": (now + _LOGIN_TTL).isoformat(),
        }
        self._store.put(CUSTOMER_TELEGRAM_LOGIN_NAMESPACE, str(challenge_id), record)
        return TelegramLoginChallengeView(
            challenge_id=challenge_id,
            status=TelegramLoginStatus.CODE_SENT,
            phone_hint=record["phone_hint"],
            expires_at=datetime.fromisoformat(record["expires_at"]),
        )

    async def complete_login(
        self,
        project_id: UUID,
        customer_token: str,
        payload: TelegramLoginConfirmRequest,
    ) -> TelegramConnectionView | TelegramLoginChallengeView:
        customer_funnel_service.get_project_payload(project_id, customer_token)
        self._require_ready()
        record = self._login_record(project_id, payload.challenge_id)
        expires_at = self._as_utc(datetime.fromisoformat(str(record["expires_at"])))
        if expires_at <= datetime.now(UTC):
            self._delete_login(record)
            raise CustomerTelegramClientPublishError("Telegram login challenge has expired")
        secret_reference = str(record["secret_reference"])
        encrypted_payload = self._secret_store.get(secret_reference)
        if encrypted_payload is None:
            raise CustomerTelegramClientPublishError("Telegram login challenge is no longer available")
        try:
            secret_payload = json.loads(encrypted_payload)
            phone_number = str(secret_payload["phone_number"])
            phone_code_hash = str(secret_payload["phone_code_hash"])
            session = str(secret_payload["session"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise CustomerTelegramClientPublishError(
                "Telegram login challenge is malformed"
            ) from exc

        result = await self._transport.complete_login(
            session=session,
            phone_number=phone_number,
            phone_code_hash=phone_code_hash,
            code=payload.code.get_secret_value(),
            password=(
                payload.password.get_secret_value() if payload.password is not None else None
            ),
        )
        if result.password_required:
            secret_payload["session"] = result.session
            self._secret_store.put(secret_reference, json.dumps(secret_payload))
            return TelegramLoginChallengeView(
                challenge_id=payload.challenge_id,
                status=TelegramLoginStatus.PASSWORD_REQUIRED,
                phone_hint=str(record["phone_hint"]),
                expires_at=expires_at,
            )
        if result.identity is None:
            raise CustomerTelegramClientPublishError(
                "Telegram login completed without an account identity"
            )

        final_reference = self._secret_store.create_reference(
            prefix=TELEGRAM_SESSION_SECRET_PREFIX
        )
        self._secret_store.put(final_reference, result.session)
        previous = self._store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id))
        if previous is not None:
            previous_reference = str(previous.get("secret_reference") or "")
            if previous_reference:
                self._secret_store.delete(previous_reference)
        now = datetime.now(UTC)
        connection = {
            "project_id": str(project_id),
            "status": TelegramConnectionStatus.ACTIVE.value,
            "secret_reference": final_reference,
            "telegram_user_id": result.identity.user_id,
            "username": result.identity.username,
            "display_name": result.identity.display_name,
            "connected_at": now.isoformat(),
            "last_verified_at": now.isoformat(),
        }
        self._store.put(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id), connection)
        self._delete_login(record)
        return self.connection(project_id, customer_token)

    def connection(
        self,
        project_id: UUID,
        customer_token: str,
    ) -> TelegramConnectionView:
        customer_funnel_service.get_project_payload(project_id, customer_token)
        record = self._store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id))
        if record is None:
            return TelegramConnectionView(status=TelegramConnectionStatus.DISCONNECTED)
        return self._connection_view(record)

    def is_connected(self, project_id: UUID) -> bool:
        record = self._store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id))
        return bool(record and record.get("status") == TelegramConnectionStatus.ACTIVE.value)

    async def profile_internal(self, project_id: UUID) -> TelegramProfileSnapshot:
        self._require_ready()
        session = self._active_session_internal(project_id)
        return await self._transport.profile(session=session)

    async def update_profile_about_internal(
        self,
        project_id: UUID,
        about: str,
    ) -> TelegramProfileSnapshot:
        return await self.update_profile_fields_internal(
            project_id,
            about=about,
        )

    async def update_profile_name_internal(
        self,
        project_id: UUID,
        display_name: str,
    ) -> TelegramProfileSnapshot:
        normalized = " ".join(display_name.split())
        if not normalized:
            raise CustomerTelegramClientPublishError("Telegram display name is required")
        first_name, separator, last_name = normalized.partition(" ")
        return await self.update_profile_fields_internal(
            project_id,
            first_name=first_name,
            last_name=(last_name if separator else ""),
        )

    async def update_profile_fields_internal(
        self,
        project_id: UUID,
        *,
        about: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
    ) -> TelegramProfileSnapshot:
        self._require_ready()
        normalized_about = None if about is None else about.strip()
        normalized_first = None if first_name is None else " ".join(first_name.split())
        normalized_last = None if last_name is None else " ".join(last_name.split())

        if normalized_about is not None and len(normalized_about) > _MAX_PROFILE_ABOUT_LENGTH:
            raise CustomerTelegramClientPublishError(
                f"Telegram profile CTA exceeds {_MAX_PROFILE_ABOUT_LENGTH} characters"
            )
        if normalized_first is not None:
            if not normalized_first:
                raise CustomerTelegramClientPublishError("Telegram first name is required")
            if len(normalized_first) > _MAX_PROFILE_FIRST_NAME_LENGTH:
                raise CustomerTelegramClientPublishError("Telegram first name is too long")
        if normalized_last is not None and len(normalized_last) > _MAX_PROFILE_LAST_NAME_LENGTH:
            raise CustomerTelegramClientPublishError("Telegram last name is too long")
        if normalized_about is None and normalized_first is None and normalized_last is None:
            raise CustomerTelegramClientPublishError("No Telegram profile fields were provided")

        session = self._active_session_internal(project_id)
        return await self._transport.update_profile(
            session=session,
            about=normalized_about,
            first_name=normalized_first,
            last_name=normalized_last,
        )

    async def update_profile_avatar_internal(
        self,
        project_id: UUID,
        content: bytes,
        *,
        filename: str = "avatar.jpg",
    ) -> TelegramProfileSnapshot:
        self._require_ready()
        if not content:
            raise CustomerTelegramClientPublishError("Telegram avatar content is required")
        if len(content) > _MAX_PROFILE_AVATAR_BYTES:
            raise CustomerTelegramClientPublishError(
                f"Telegram avatar exceeds the {_MAX_PROFILE_AVATAR_BYTES}-byte safety limit"
            )
        safe_filename = filename.strip() or "avatar.jpg"
        session = self._active_session_internal(project_id)
        return await self._transport.upload_profile_photo(
            session=session,
            content=content,
            filename=safe_filename,
        )

    async def restore_profile_avatar_internal(
        self,
        project_id: UUID,
        avatar: TelegramProfilePhotoReference | None,
    ) -> TelegramProfileSnapshot:
        self._require_ready()
        session = self._active_session_internal(project_id)
        return await self._transport.restore_profile_photo(
            session=session,
            avatar=avatar,
        )

    async def create_channel_invite_internal(
        self,
        project_id: UUID,
        channel_username: str,
        *,
        title: str,
    ) -> TelegramChannelInviteSnapshot:
        self._require_ready()
        normalized_title = " ".join(title.split())
        if not normalized_title or len(normalized_title) > 32:
            raise CustomerTelegramClientPublishError(
                "Telegram invite title must be between 1 and 32 characters"
            )
        session = self._active_session_internal(project_id)
        try:
            return await self._transport.create_channel_invite(
                session=session,
                channel_username=channel_username,
                title=normalized_title,
            )
        except TelegramClientPublishTransportError as exc:
            raise CustomerTelegramClientPublishError(exc.code) from exc

    async def channel_invite_internal(
        self,
        project_id: UUID,
        channel_username: str,
        link: str,
    ) -> TelegramChannelInviteSnapshot:
        self._require_ready()
        normalized_link = link.strip()
        if not normalized_link:
            raise CustomerTelegramClientPublishError("Telegram invite link is required")
        session = self._active_session_internal(project_id)
        try:
            return await self._transport.channel_invite(
                session=session,
                channel_username=channel_username,
                link=normalized_link,
            )
        except TelegramClientPublishTransportError as exc:
            raise CustomerTelegramClientPublishError(exc.code) from exc

    async def publish_story_internal(
        self,
        project_id: UUID,
        *,
        content: bytes,
        filename: str,
        caption: str = "",
        period_seconds: int = 86400,
        noforwards: bool = False,
    ) -> TelegramStoryPublishResult:
        self._require_ready()
        if not content:
            raise CustomerTelegramClientPublishError("Telegram story image is required")
        if period_seconds != 86400:
            raise CustomerTelegramClientPublishError(
                "Customer-owned story publishing currently supports a 24-hour period only"
            )
        # Previously approved profile packs use the same account window and native
        # checks. Never silently remove an already reviewed caption.
        from app.telegram_story_limits import LIMITS, append_time, window, with_wait
        from app.telegram_story_transport import StoryTransport, StoryTransportError

        if caption:
            raise CustomerTelegramClientPublishError("Telegram stories must have no caption")
        connection = self._store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id)) or {}
        async with self._lock_publisher_account(project_id, connection) as uid:
            account = f"TELEGRAM:{uid}"
            old = self._store.get(LIMITS, account)
            limits = old or {}
            now = datetime.now(UTC)
            _, blocked = window(limits, now, generating=False)
            if blocked:
                raise TelegramPublishCadenceError(blocked)
            snapshot = await self.profile_internal(project_id)
            if not snapshot.avatar:
                raise CustomerTelegramClientPublishError("STORY_NO_PHOTO")
            reserved = {**limits, "sent": append_time(limits, "sent", now)}
            if not self._store.replace_snapshots([(LIMITS, account, old, reserved)]):
                raise TelegramPublishCadenceError("STORY_BUSY")
            try:
                receipt = await StoryTransport(self).publish(
                    project_id, uid, snapshot.avatar.photo_id, content, secrets.randbelow(2**63 - 1) + 1,
                    filename=filename, noforwards=noforwards,
                    still_allowed=lambda: self._store.get(
                        CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id),
                    ) == connection,
                )
            except StoryTransportError as exc:
                if not exc.uncertain:
                    self._store.compare_and_swap(
                        LIMITS, account, reserved, with_wait(limits, exc, datetime.now(UTC)),
                    )
                    raise TelegramPublishCadenceError(exc.code) from exc
                raise CustomerTelegramClientPublishError(exc.code) from exc
            self._store.compare_and_swap(
                LIMITS, account, reserved,
                {**limits, "sent": append_time(limits, "sent", receipt.published_at)},
            )
            return receipt

    async def story_views_internal(
        self,
        project_id: UUID,
        story_id: int,
    ) -> TelegramStoryViewsSnapshot:
        self._require_ready()
        if story_id <= 0:
            raise CustomerTelegramClientPublishError("Telegram story id is invalid")
        session = self._active_session_internal(project_id)
        try:
            return await self._transport.story_views(
                session=session,
                story_id=story_id,
            )
        except TelegramClientPublishTransportError as exc:
            raise CustomerTelegramClientPublishError(exc.code) from exc

    async def delete_story_internal(
        self,
        project_id: UUID,
        story_id: int,
    ) -> None:
        self._require_ready()
        if story_id <= 0:
            raise CustomerTelegramClientPublishError("Telegram story id is invalid")
        session = self._active_session_internal(project_id)
        try:
            await self._transport.delete_story(
                session=session,
                story_id=story_id,
            )
        except TelegramClientPublishTransportError as exc:
            raise CustomerTelegramClientPublishError(exc.code) from exc

    def _active_session_internal(self, project_id: UUID) -> str:
        connection = self._store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id))
        if connection is None or connection.get("status") != TelegramConnectionStatus.ACTIVE.value:
            raise CustomerTelegramClientPublishError("Connect an authorised Telegram account first")
        session_reference = str(connection.get("secret_reference") or "")
        session = self._secret_store.get(session_reference) if session_reference else None
        if session is None:
            raise CustomerTelegramClientPublishError(
                "The authorised Telegram session is no longer available"
            )
        return session

    def disconnect(
        self,
        project_id: UUID,
        customer_token: str,
    ) -> TelegramConnectionView:
        customer_funnel_service.get_project_payload(project_id, customer_token)
        record = self._store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id))
        if record is not None:
            reference = str(record.get("secret_reference") or "")
            if reference:
                self._secret_store.delete(reference)
            self._store.delete(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id))
        return TelegramConnectionView(status=TelegramConnectionStatus.DISCONNECTED)

    async def publish(
        self,
        project_id: UUID,
        customer_token: str,
        action_id: UUID,
        payload: TelegramPublishRequest,
    ) -> TelegramClientPublishReceipt:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        return await self._publish_for_project(project_id, project, action_id, payload)

    async def publish_internal(
        self,
        project_id: UUID,
        project: dict,
        action_id: UUID,
        payload: TelegramPublishRequest,
    ) -> TelegramClientPublishReceipt:
        return await self._publish_for_project(project_id, project, action_id, payload)

    async def _publish_for_project(
        self,
        project_id: UUID,
        project: dict,
        action_id: UUID,
        payload: TelegramPublishRequest,
    ) -> TelegramClientPublishReceipt:
        self._require_ready()
        action = distribution_execution_service.get_action(action_id)
        if action.platform != DistributionPlatform.TELEGRAM:
            raise CustomerTelegramClientPublishError("Action is not a Telegram action")
        if action.action_type not in {
            DistributionActionType.COMMENT,
            DistributionActionType.REPLY,
            DistributionActionType.STANDALONE_POST,
        }:
            raise CustomerTelegramClientPublishError(
                "Telegram client publishing does not support this action"
            )
        if action.experiment_id is None:
            raise CustomerTelegramClientPublishError("Telegram action has no DistributionExperiment")
        experiment = distribution_execution_service.get_experiment(action.experiment_id)
        if str(project.get("product_id") or "") != str(experiment.product_id):
            raise CustomerTelegramClientPublishError(
                "Telegram action does not belong to this customer project"
            )

        existing = self.get_receipt(action_id)
        if existing is not None and not payload.retry:
            return existing
        if existing is not None and existing.outcome == TelegramClientPublishOutcome.EXECUTED:
            return existing
        if existing is not None and existing.outcome == TelegramClientPublishOutcome.IN_PROGRESS:
            raise CustomerTelegramClientPublishError(
                "The previous Telegram publish outcome is unknown; reconcile before retrying"
            )
        if action.status != DistributionActionStatus.APPROVED:
            raise CustomerTelegramClientPublishError(
                "Telegram action must be explicitly APPROVED before publishing"
            )

        raw_modes = project.get("channel_publisher_modes")
        selected_mode = (
            str(raw_modes.get(DistributionPlatform.TELEGRAM.value) or PublisherMode.MANUAL.value)
            if isinstance(raw_modes, dict)
            else PublisherMode.MANUAL.value
        )
        if selected_mode != PublisherMode.CLIENT_OWNED.value:
            raise CustomerTelegramClientPublishError(
                "Select CLIENT_OWNED as the Telegram publisher mode before publishing"
            )

        connection = self._store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id))
        if connection is None or connection.get("status") != TelegramConnectionStatus.ACTIVE.value:
            raise CustomerTelegramClientPublishError("Connect an authorised Telegram account first")
        if (
            payload.expected_telegram_user_id is not None
            and connection.get("telegram_user_id") != payload.expected_telegram_user_id
        ):
            raise CustomerTelegramClientPublishError(
                "The connected Telegram account changed; review the message again"
            )
        saved_group = action.operational_metadata
        if saved_group.get("telegram_group_review_previous_play") and (
            saved_group.get("customer_project_id") != str(project_id)
            or str(saved_group.get("telegram_draft_account_id")) != str(connection.get("telegram_user_id"))
        ):
            raise CustomerTelegramClientPublishError(
                "The reviewed Telegram account changed. Review the draft again."
            )
        session_reference = str(connection.get("secret_reference") or "")
        session = self._secret_store.get(session_reference) if session_reference else None
        if session is None:
            raise CustomerTelegramClientPublishError(
                "The authorised Telegram session is no longer available"
            )
        text = str(action.content_text or "")
        if not text.strip():
            raise CustomerTelegramClientPublishError("Telegram action has no approved content")
        if len(text) > _MAX_CONTENT_LENGTH:
            raise CustomerTelegramClientPublishError(
                f"Telegram content exceeds the {_MAX_CONTENT_LENGTH}-character safety limit"
            )
        target = self._parse_target(action.action_type, str(action.target_url or ""))
        fingerprint = self._fingerprint(target, text)

        async with self._lock_publisher_account(
            project_id, connection, group=group_action(action),
        ) as account_id:
            # Both the API and worker can receive the same action before either has a receipt.
            existing = self.get_receipt(action_id)
            if existing is not None:
                if not payload.retry or existing.outcome == TelegramClientPublishOutcome.EXECUTED:
                    return existing
                if existing.outcome == TelegramClientPublishOutcome.IN_PROGRESS:
                    raise CustomerTelegramClientPublishError(
                        "The previous Telegram publish outcome is unknown; reconcile before retrying"
                    )
            if group_action(action) and distribution_execution_service.get_action(action_id) != action:
                raise CustomerTelegramClientPublishError("The group approval changed. Review it again.")
            # Approval and today's product language settings may be from different runs.
            if not action_language_allowed(self._store, experiment.product_id, action):
                raise CustomerTelegramClientPublishError(PUBLICATION_LANGUAGE_NOTICE)
            source_id = self._native_community_id(action, target)
            if saved_group.get("telegram_comment_previous_play"):
                from app.telegram_channel_review import RECHECK_NOTICE, restored_comment_current

                if (
                    source_id != saved_group.get("telegram_target_entity_id")
                    or payload.expected_telegram_user_id != account_id
                    or not restored_comment_current(self._store, project_id, experiment.product_id, action)
                ):
                    raise CustomerTelegramClientPublishError(RECHECK_NOTICE)
                target = replace(
                    target, expected_sender_id=account_id, literal_review_text=True,
                    expected_comment_post=saved_group["telegram_comment_post_sha256"],
                )
            if saved_group.get("telegram_group_review_previous_play"):
                from app.telegram_group_draft_scope import publishable_group_review

                if not publishable_group_review(self._store, experiment.product_id, project_id, action):
                    raise CustomerTelegramClientPublishError(
                        "The reviewed group is no longer available for this account."
                    )
                target = replace(target, literal_review_text=True)
                if not source_id or source_id != saved_group.get("telegram_draft_entity_id"):
                    raise CustomerTelegramClientPublishError(
                        "The reviewed Telegram group changed. Review the draft again."
                    )

            if action.action_type in {DistributionActionType.REPLY, DistributionActionType.STANDALONE_POST}:
                from app.telegram_sender_formats import require_reviewed_sender

                reviewed = require_reviewed_sender(
                    self._store, project_id, experiment.product_id, action, connection,
                )
                bound_peer = saved_group.get("telegram_target_entity_id")
                if reviewed:
                    if saved_group.get("telegram_group_review_previous_play") and bound_peer is None:
                        bound_peer = saved_group.get("telegram_draft_entity_id")
                    if bound_peer is None:
                        raise CustomerTelegramClientPublishError(
                            "The original Telegram group cannot be verified. Prepare a new message."
                        )
                    target = replace(target, expected_sender_id=account_id, literal_review_text=True)
                if (bound_peer is not None and (type(bound_peer) is not int or bound_peer != source_id)) or (
                    not group_target_allowed(self._store, experiment.product_id, target.username, source_id)
                ):
                    raise CustomerTelegramClientPublishError(
                        "Telegram group needs a current suitability check before publishing."
                    )
            if action.action_type == DistributionActionType.REPLY:
                # Do not reconstruct missing evidence from a mutable, possibly newer discovery.
                digest = saved_group.get("telegram_reply_text_sha256")
                basis = self._store.get(ACTION_BASIS_NAMESPACE, str(action.id)) or {}
                original = action.content_payload.get("context_text")
                if (
                    saved_group.get("telegram_target_entity_id") is None
                    or str(saved_group.get("telegram_draft_account_id")) != str(account_id)
                    or basis.get("target_fingerprint") != content_fingerprint(action.target_url)
                    or not isinstance(original, str) or not original.strip()
                    or content_fingerprint(original.strip()) != digest
                ):
                    raise CustomerTelegramClientPublishError(
                        "The Telegram reply target or sender cannot be verified. Prepare a new reply."
                    )
                target = replace(
                    target, expected_reply_text_sha256=digest, expected_sender_id=account_id,
                    literal_review_text=True,
                )
            if group_action(action):
                group = group_delivery_status(self._store, project_id, experiment.product_id, action)
                if group.blocked_reason == "GROUP_DELIVERY_UNKNOWN":
                    raise CustomerTelegramClientPublishError(
                        "The previous Telegram publish outcome is unknown; reconcile before retrying"
                    )
                if group.retry_at:
                    raise TelegramPublishCadenceError(
                        f"Wait before sending another message to this group. Try after "
                        f"{group.retry_at:%d %b %H:%M:%S} UTC"
                    )
                if group.blocked_reason:
                    raise TelegramPublishCadenceError("Wait for a new conversation and review a fresh draft.")
            target = self._cadence_target(account_id, target, action.action_type, source_id=source_id)
            self._enforce_publish_guard(project_id, fingerprint)
            in_progress = TelegramClientPublishReceipt(
                action_id=action.id,
                outcome=TelegramClientPublishOutcome.IN_PROGRESS,
                message="Telegram client-owned publish attempt started.",
                metadata={
                    "action_type": action.action_type.value,
                    "target_username": target.username,
                    "telegram_user_id": account_id,
                    "reply_to_message_id": target.reply_to_message_id,
                    "source_community_id": source_id,
                },
                created_at=datetime.now(UTC),
            )
            self._persist_receipt(in_progress)
            try:
                result = await self._transport.publish(
                    session=session,
                    target=target,
                    action_type=action.action_type,
                    text=text if target.literal_review_text else text.strip(),
                )
            except TelegramClientPublishTransportError as exc:
                if target.literal_review_text and exc.code == "PUBLISH_FAILED":
                    return self._unconfirmed_group_delivery(in_progress)
                if exc.code in {"CHANNEL_POST_GAP", "CHANNEL_POST_GAP_CHECK_FAILED"}:
                    # This gate runs before send. Keep an existing receipt, if any,
                    # but do not treat an intentionally skipped post as a failed send.
                    if existing is None:
                        self._store.delete(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, str(action.id))
                    else:
                        self._persist_receipt(existing)
                    if exc.code == "CHANNEL_POST_GAP":
                        raise TelegramPublishCadenceError(
                            "Skip at least two posts after your last comment in this channel. "
                            "Review a later post"
                        ) from exc
                    raise TelegramPublishCadenceError(
                        "Telegram could not verify the spacing between channel comments; try again later"
                    ) from exc
                failed = TelegramClientPublishReceipt(
                    action_id=action.id,
                    outcome=TelegramClientPublishOutcome.FAILED,
                    message="Telegram rejected or failed the client-owned publish attempt.",
                    metadata={
                        **in_progress.metadata,
                        "error_code": exc.code,
                        **({"required_stars": exc.required_stars} if exc.required_stars else {}),
                        "restriction_signal": exc.restriction_signal,
                    },
                    created_at=datetime.now(UTC),
                )
                self._persist_receipt(failed)
                return failed
            except Exception as exc:
                if target.literal_review_text:
                    return self._unconfirmed_group_delivery(in_progress)
                failed = TelegramClientPublishReceipt(
                    action_id=action.id,
                    outcome=TelegramClientPublishOutcome.FAILED,
                    message="Telegram client-owned publish failed without a confirmed remote result.",
                    metadata={
                        **in_progress.metadata,
                        "provider_error_type": type(exc).__name__,
                    },
                    created_at=datetime.now(UTC),
                )
                self._persist_receipt(failed)
                return failed

            receipt = TelegramClientPublishReceipt(
                action_id=action.id,
                outcome=TelegramClientPublishOutcome.EXECUTED,
                message="Telegram confirmed the client-owned publish.",
                external_reference=f"telegram-client:{result.peer_id}:{result.message_id}",
                executed_url=result.executed_url,
                published_at=result.published_at,
                metadata={
                    "action_type": action.action_type.value,
                    "target_username": target.username,
                    "remote_peer_id": result.peer_id,
                    "remote_message_id": result.message_id,
                    "reply_to_message_id": target.reply_to_message_id,
                    "comment_to_message_id": (
                        target.reply_to_message_id
                        if action.action_type == DistributionActionType.COMMENT
                        else None
                    ),
                    "telegram_user_id": account_id,
                    "source_community_id": result.source_community_id or source_id,
                    "restriction_signal": None,
                },
                created_at=datetime.now(UTC),
            )
            self._persist_receipt(receipt)
            self._record_publish(project_id, fingerprint)
            distribution_execution_service.mark_executed(
                action.id,
                DistributionActionExecutionRequest(
                    external_reference=receipt.external_reference,
                    executed_url=receipt.executed_url,
                    notes="Confirmed by Telegram client-owned publishing transport.",
                ),
            )
            return receipt

    @asynccontextmanager
    async def _lock_publisher_account(self, project_id: UUID, connection: dict, *, group=False):
        account_id = connection.get("telegram_user_id")
        if type(account_id) is not int or account_id <= 0:
            raise CustomerTelegramClientPublishError("Reconnect Telegram so Partizan can verify the account")
        material = f"partizan:telegram-message-publish:{account_id}".encode()
        lock_key = int.from_bytes(hashlib.sha256(material).digest()[:8], "big", signed=True)
        account_lock = (
            nullcontext(True) if self._store.ephemeral else postgres_session_advisory_lock(lock_key)
        )
        async with self._publish_lock:
            with account_lock as acquired:
                if not acquired:
                    raise TelegramPublishCadenceError(
                        "This Telegram account is already sending a message; try again shortly"
                    )
                current = self._store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id)) or {}
                if (
                    current.get("status") != TelegramConnectionStatus.ACTIVE.value
                    or current.get("telegram_user_id") != account_id
                    or current.get("secret_reference") != connection.get("secret_reference")
                ):
                    raise CustomerTelegramClientPublishError(
                        "The connected Telegram account changed; review the message again"
                    )
                # Also serialize different senders of the same project with closure of an
                # unresolved approval. Re-read the action under both locks before dispatch.
                group_lock = runtime_advisory_lock(self._store, GROUP_LOCK, str(project_id))
                with group_lock if group else nullcontext(True) as locked:
                    if not locked:
                        raise TelegramPublishCadenceError("A group delivery is already being checked.")
                    yield account_id

    def _native_community_id(self, action, target: TelegramPublishTarget) -> int | None:
        from app.audience_intelligence_service import AUDIENCE_OPPORTUNITY_NAMESPACE

        row = self._store.get(AUDIENCE_OPPORTUNITY_NAMESPACE, str(action.opportunity_id)) or {}
        return self._source_community_id(row.get("metadata") or {}, target)

    @staticmethod
    def _source_community_id(metadata: dict, target: TelegramPublishTarget) -> int | None:
        if (
            metadata.get("native_research_status") != "VERIFIED"
            or str(metadata.get("handle") or "").casefold() != target.username.casefold()
        ):
            return None
        peer_id = metadata.get("telegram_entity_id")
        return peer_id if type(peer_id) is int and peer_id > 0 else None

    def check_automatic_draft_cadence(
        self, project_id: UUID, action_type: DistributionActionType, target_url: str, metadata: dict,
    ) -> None:
        # The transport enforces this again under the account lock before any send.
        connection = self._store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(project_id)) or {}
        account_id = connection.get("telegram_user_id")
        if connection.get("status") != TelegramConnectionStatus.ACTIVE.value or type(account_id) is not int:
            return
        target = self._parse_target(action_type, target_url)
        self._cadence_target(
            account_id, target, action_type, source_id=self._source_community_id(metadata, target),
        )

    def _cadence_target(
        self, account_id: int, target: TelegramPublishTarget, action_type: DistributionActionType,
        *, source_id: int | None,
    ) -> TelegramPublishTarget:
        comment = action_type == DistributionActionType.COMMENT
        last_send, last_comment, last_post_id = telegram_message_history(
            self._store,
            account_id,
            comment_channel=target.username.casefold() if comment else None,
            source_community_id=source_id,
        )
        now = datetime.now(UTC)
        if last_comment is not None and now < last_comment + TELEGRAM_CHANNEL_COMMENT_INTERVAL:
            retry_at = last_comment + TELEGRAM_CHANNEL_COMMENT_INTERVAL
            raise TelegramPublishCadenceError(
                "Wait 24 hours between comments in this Telegram channel. "
                f"Try after {retry_at:%d %b %H:%M} UTC"
            )
        if last_send is not None and now < last_send + TELEGRAM_ACCOUNT_MESSAGE_INTERVAL:
            retry_at = last_send + TELEGRAM_ACCOUNT_MESSAGE_INTERVAL
            raise TelegramPublishCadenceError(
                "Wait 90 minutes between messages from this Telegram account. "
                f"Try after {retry_at:%d %b %H:%M} UTC"
            )
        if (
            last_post_id is not None
            and target.reply_to_message_id is not None
            and target.reply_to_message_id <= last_post_id + 2
        ):
            # Too few message IDs implies too few posts. A larger gap still
            # requires the native check for actual posts and albums.
            raise TelegramPublishCadenceError(
                "Skip at least two posts after your last comment in this channel. Review a later post"
            )
        return replace(
            target,
            previous_channel_post_id=last_post_id,
            expected_source_community_id=source_id,
        )

    def _unconfirmed_group_delivery(
        self, started: TelegramClientPublishReceipt
    ) -> TelegramClientPublishReceipt:
        # Telegram may already have delivered this exact owner-reviewed message.
        # Keep the existing in-flight guard until the remote outcome is reconciled.
        unknown = started.model_copy(
            update={
                "message": "Telegram delivery is unconfirmed. Check the group before retrying.",
                "metadata": {**started.metadata, "delivery_unconfirmed": True},
            }
        )
        self._persist_receipt(unknown)
        return unknown

    def get_receipt(self, action_id: UUID) -> TelegramClientPublishReceipt | None:
        payload = self._store.get(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, str(action_id))
        if payload is None:
            return None
        return TelegramClientPublishReceipt.model_validate(payload)

    def reset(self) -> None:
        if self._store.ephemeral:
            for namespace in (
                CUSTOMER_TELEGRAM_LOGIN_NAMESPACE,
                CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE,
                CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
                CUSTOMER_TELEGRAM_PUBLISH_GUARD_NAMESPACE,
            ):
                self._store.clear_namespace(namespace)

    def _require_ready(self) -> None:
        blocker = self.readiness_blocker()
        if blocker is not None:
            raise CustomerTelegramClientPublishError(blocker)

    def _login_record(self, project_id: UUID, challenge_id: UUID) -> dict:
        record = self._store.get(CUSTOMER_TELEGRAM_LOGIN_NAMESPACE, str(challenge_id))
        if record is None or str(record.get("project_id")) != str(project_id):
            raise CustomerTelegramClientPublishError("Telegram login challenge is invalid")
        return record

    def _delete_login(self, record: dict) -> None:
        reference = str(record.get("secret_reference") or "")
        if reference:
            self._secret_store.delete(reference)
        challenge_id = str(record.get("challenge_id") or "")
        if challenge_id:
            self._store.delete(CUSTOMER_TELEGRAM_LOGIN_NAMESPACE, challenge_id)

    def _connection_view(self, record: dict) -> TelegramConnectionView:
        return TelegramConnectionView(
            status=TelegramConnectionStatus(str(record["status"])),
            telegram_user_id=int(record["telegram_user_id"]),
            username=(str(record["username"]) if record.get("username") else None),
            display_name=(str(record["display_name"]) if record.get("display_name") else None),
            connected_at=datetime.fromisoformat(str(record["connected_at"])),
            last_verified_at=datetime.fromisoformat(str(record["last_verified_at"])),
        )

    def _parse_target(
        self,
        action_type: DistributionActionType,
        raw_url: str,
    ) -> TelegramPublishTarget:
        parts = urlsplit(raw_url)
        if parts.scheme != "https" or parts.netloc.lower() not in {"t.me", "www.t.me"}:
            raise CustomerTelegramClientPublishError(
                "Telegram client publishing accepts only public https://t.me targets"
            )
        path = [part for part in parts.path.split("/") if part]
        if not path or path[0].startswith("+") or path[0].lower() == "joinchat":
            raise CustomerTelegramClientPublishError("Private Telegram invite targets are not supported")
        username = path[0]
        if not _USERNAME_PATTERN.fullmatch(username):
            raise CustomerTelegramClientPublishError("Telegram public target username is invalid")
        if action_type == DistributionActionType.STANDALONE_POST:
            if len(path) != 1:
                raise CustomerTelegramClientPublishError(
                    "Telegram standalone posts require a community URL, not a message URL"
                )
            return TelegramPublishTarget(username=username, reply_to_message_id=None)
        if len(path) != 2 or not path[1].isdigit() or int(path[1]) <= 0:
            raise CustomerTelegramClientPublishError(
                "Telegram comments/replies require a concrete public message URL"
            )
        return TelegramPublishTarget(username=username, reply_to_message_id=int(path[1]))

    def _fingerprint(self, target: TelegramPublishTarget, text: str) -> str:
        normalized = " ".join(text.casefold().split())
        material = f"{target.username.casefold()}:{target.reply_to_message_id}:{normalized}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _enforce_publish_guard(self, project_id: UUID, fingerprint: str) -> None:
        now = datetime.now(UTC)
        record = self._store.get(CUSTOMER_TELEGRAM_PUBLISH_GUARD_NAMESPACE, str(project_id)) or {}
        history = [
            item
            for item in record.get("history", [])
            if self._history_time(item) >= now - _DAILY_WINDOW
        ]
        if any(
            item.get("fingerprint") == fingerprint
            and self._history_time(item) >= now - _DUPLICATE_WINDOW
            for item in history
        ):
            raise CustomerTelegramClientPublishError(
                "Duplicate Telegram content to the same target is blocked for 24 hours"
            )
        if history and max(self._history_time(item) for item in history) > now - _MIN_PUBLISH_INTERVAL:
            raise CustomerTelegramClientPublishError(
                "Telegram client-owned publishing is limited to one confirmed publish per minute"
            )
        if len(history) >= _MAX_PUBLISHES_PER_DAY:
            raise CustomerTelegramClientPublishError(
                f"Telegram client-owned publishing is limited to {_MAX_PUBLISHES_PER_DAY} publishes per day"
            )

    def _record_publish(self, project_id: UUID, fingerprint: str) -> None:
        now = datetime.now(UTC)
        record = self._store.get(CUSTOMER_TELEGRAM_PUBLISH_GUARD_NAMESPACE, str(project_id)) or {}
        history = [
            item
            for item in record.get("history", [])
            if self._history_time(item) >= now - _DAILY_WINDOW
        ]
        history.append({"fingerprint": fingerprint, "published_at": now.isoformat()})
        self._store.put(
            CUSTOMER_TELEGRAM_PUBLISH_GUARD_NAMESPACE,
            str(project_id),
            {"project_id": str(project_id), "history": history[-_MAX_PUBLISHES_PER_DAY:]},
        )

    def _history_time(self, item: dict) -> datetime:
        try:
            return self._as_utc(datetime.fromisoformat(str(item["published_at"])))
        except (KeyError, TypeError, ValueError):
            return datetime.min.replace(tzinfo=UTC)

    def _persist_receipt(self, receipt: TelegramClientPublishReceipt) -> None:
        self._store.put(
            CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
            str(receipt.action_id),
            receipt.model_dump(mode="json"),
        )

    def _mask_phone(self, phone_number: str) -> str:
        return f"{phone_number[:2]}{'*' * max(4, len(phone_number) - 6)}{phone_number[-4:]}"

    def _as_utc(self, value: datetime) -> datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


customer_telegram_client_publish_service = CustomerTelegramClientPublishService()
