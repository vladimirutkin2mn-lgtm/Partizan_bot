from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.channels import GetParticipantRequest

from app.config import get_settings
from app.telegram_access_failure import AccessFailure, access_failure_code
from app.telegram_client_publishing import customer_telegram_client_publish_service
from app.telegram_comment_access import _send_messages_blocked, preflight_comment_access
from app.telegram_community_restrictions import telegram_community_restriction_memory
from app.telegram_paid_messages import group_message_price, star_amount
from app.telegram_participation_target import TelegramParticipationMode, channel_post_fingerprint
from app.telegram_public_post_links import referenced_public_posts
from app.telegram_research import (
    SAVED_TELEGRAM_POST_MAX_CHARS,
    TelethonTelegramResearchTransport,
    latest_group_entry,
)


@dataclass(frozen=True, slots=True)
class TelegramCommentTarget:
    handle: str
    post_id: int


@dataclass(frozen=True, slots=True)
class GroupMessageSnapshot:
    """Only a verified incoming text may be reconsidered by the manual draft planner."""

    peer: int
    number: int
    published: datetime
    text: str = field(repr=False)
    member_count: int | None = None

    @classmethod
    def from_message(cls, message, entity, handle):
        peer = getattr(entity, "id", None)
        number = getattr(message, "id", None)
        text = getattr(message, "message", None)
        date = getattr(message, "date", None)
        if (
            type(peer) is not int or peer <= 0 or type(number) is not int or not 0 < number < 10**15
            or getattr(getattr(message, "peer_id", None), "channel_id", None) != peer
            or getattr(message, "out", None) is not False or getattr(message, "action", None) is not None
            or getattr(message, "fwd_from", None) or getattr(message, "media", None)
            or not isinstance(text, str) or not text.strip() or len(text) > SAVED_TELEGRAM_POST_MAX_CHARS
            or not isinstance(date, datetime) or date.utcoffset() is None or date > datetime.now(UTC)
            or referenced_public_posts(message, own_handle=handle)
        ):
            return None
        count = getattr(entity, "participants_count", None)
        return cls(peer, number, date.astimezone(UTC), text.strip(), count)


@dataclass(frozen=True, slots=True)
class TelegramOpportunityPreflightResult:
    status: str
    handle: str | None = None
    post_id: int | None = None
    linked_chat_id: int | None = None
    reason: str | None = None
    action_target_mode: str | None = None
    # Ephemeral proof from this exact latest-post check. Omitted from public_dict.
    latest_comment_post: str | None = field(default=None, repr=False, compare=False)
    newer_group_message: GroupMessageSnapshot | None = field(default=None, repr=False, compare=False)

    required_stars: int | None = None
    peer_id: int | None = field(default=None, repr=False, compare=False)

    @property
    def execution_ready(self) -> bool:
        return self.status == "READY"

    @property
    def recoverable(self) -> bool:
        return self.status in {"READY", "JOIN_REQUIRED"}

    def public_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"status": self.status}
        if self.handle is not None:
            payload["handle"] = self.handle
        if self.post_id is not None:
            payload["post_id"] = self.post_id
        if self.linked_chat_id is not None:
            payload["linked_chat_id"] = self.linked_chat_id
        if self.reason is not None:
            payload["reason"] = self.reason
        if self.required_stars:
            payload["required_stars"] = self.required_stars
        if self.action_target_mode is not None:
            payload["action_target_mode"] = self.action_target_mode
        return payload


AccessChecker = Callable[[Any, Any], Awaitable[Any]]
SessionProvider = Callable[[UUID], str]
ClientFactory = Callable[[str], Any]
RestrictionChecker = Callable[[UUID, str], dict | None]


def public_join_aliases(entity: object) -> tuple[str, ...]:
    """Check native public aliases before a join, independently of guest access."""
    if (
        type(entity).__name__ == "ChannelForbidden" or not getattr(entity, "megagroup", False)
        or getattr(entity, "min", False) or getattr(entity, "kicked", False)
    ):
        return ()
    try:
        names = TelethonTelegramResearchTransport._public_usernames(entity)
    except (TypeError, AttributeError):
        return ()
    return names if any(re.fullmatch(r"[a-z][a-z0-9_]{4,31}", name) for name in names) else ()


def _check_error(
    exc: Exception, stage: AccessFailure, handle: str, post_id: int | None = None, mode: str | None = None,
) -> TelegramOpportunityPreflightResult:
    """Keep explicit write denials distinct from failures to inspect a peer or message."""
    error = type(exc).__name__
    denied = stage != "SESSION_UNAVAILABLE" and error in {
        "UserBannedInChannelError", "ChatWriteForbiddenError",
    }
    return TelegramOpportunityPreflightResult(
        status="NO_WRITE_ACCESS" if denied else "PRECHECK_FAILED",
        handle=handle, post_id=post_id, action_target_mode=mode,
        reason=error if denied else access_failure_code(error) or stage,
    )


def _discussion_result(access: Any) -> tuple[str, str | None]:
    status = str(getattr(access, "status", "PRECHECK_FAILED"))
    reason = getattr(access, "error_type", None)
    if status == "PRECHECK_FAILED":
        return status, access_failure_code(reason) or "DISCUSSION_LOOKUP_FAILED"
    if status == "NO_WRITE_ACCESS" and not reason:
        return status, "WRITE_ACCESS_RIGHTS_BLOCKED"
    return status, str(reason) if reason else None


class TelegramOpportunityPreflightService:
    """Read-only publisher preflight for explicit Telegram participation actions.

    This service never joins or sends. CHANNEL_COMMENT checks linked-discussion
    write access, including guest comments. GROUP_REPLY verifies the exact message
    and current group access.
    STANDALONE_POST verifies the public group and current account write access without
    requiring an artificial recent-message target.
    """

    def __init__(
        self,
        *,
        session_provider: SessionProvider | None = None,
        client_factory: ClientFactory | None = None,
        access_checker: AccessChecker | None = None,
        restriction_checker: RestrictionChecker | None = None,
        restriction_memory=None,
    ) -> None:
        self._session_provider = (
            session_provider or customer_telegram_client_publish_service._active_session_internal
        )
        self._client_factory = client_factory or self._default_client
        self._access_checker = access_checker or preflight_comment_access
        self._restriction_memory = restriction_memory or telegram_community_restriction_memory
        self._restriction_checker = restriction_checker or self._restriction_memory.get

    async def check_target(
        self,
        project_id: UUID,
        target_url: str,
        action_target_mode: str,
        *,
        require_latest: bool = False,
        expected_group_message: tuple[int, str] | None = None,
        recheck_group_message: GroupMessageSnapshot | None = None,
    ) -> TelegramOpportunityPreflightResult:
        """A contextual group reply binds the latest message to its native peer ID and text."""
        mode = str(action_target_mode or "").upper()
        if mode == TelegramParticipationMode.CHANNEL_COMMENT.value:
            return await self._observed_check(
                project_id, self._check_comment_target(project_id, target_url, require_latest=require_latest)
            )
        if mode in {
            TelegramParticipationMode.GROUP_REPLY.value,
            TelegramParticipationMode.STANDALONE_POST.value,
        }:
            return await self._observed_check(
                project_id,
                self._check_group_target(
                    project_id, target_url, mode, require_latest=require_latest,
                    expected_group_message=expected_group_message,
                    recheck_group_message=recheck_group_message,
                ),
            )
        return TelegramOpportunityPreflightResult(
            status="PRECHECK_FAILED",
            reason="UNSUPPORTED_ACTION_TARGET_MODE",
            action_target_mode=mode or None,
        )

    async def _observed_check(self, project_id, operation):
        account = self._restriction_memory.account_key(project_id)
        result = await operation
        if self._restriction_memory.account_key(project_id) != account:
            return TelegramOpportunityPreflightResult(
                status="PRECHECK_FAILED",
                handle=result.handle,
                reason="PUBLISHER_ACCOUNT_CHANGED",
                action_target_mode=result.action_target_mode,
            )
        self._restriction_memory.observe_preflight(project_id, result, account_key=account)
        return result

    async def check_comment_target(self, project_id: UUID, target_url: str):
        return await self._observed_check(project_id, self._check_comment_target(project_id, target_url))

    async def check_community(self, project_id: UUID, handle: str):
        """Read current publisher rights without fetching/analysing any post or joining."""
        return await self._observed_check(project_id, self._check_community(project_id, handle))

    async def _check_community(self, project_id, handle):
        handle = str(handle or "").strip().lstrip("@").casefold()
        if not self._parse_public_target(f"https://t.me/{handle}", require_message=False):
            return TelegramOpportunityPreflightResult(
                status="PRECHECK_FAILED", reason="INVALID_COMMUNITY_HANDLE"
            )
        known = self._restriction_checker(project_id, handle)
        if known is not None:
            return TelegramOpportunityPreflightResult(
                status="NO_WRITE_ACCESS",
                handle=handle,
                reason="LEGACY_ACCOUNT_SCOPE_UNVERIFIED"
                if known.get("account_scope_unverified")
                else str(known.get("reason") or "KNOWN_COMMUNITY_WRITE_RESTRICTION"),
            )
        client, error = self._client_for_project(project_id, handle, None, None)
        if error is not None:
            return error
        stage: AccessFailure = "SESSION_UNAVAILABLE"
        try:
            await client.connect()
            if not await client.is_user_authorized():
                return TelegramOpportunityPreflightResult(
                    status="PRECHECK_FAILED", handle=handle, reason="SESSION_NOT_AUTHORIZED"
                )
            if not await self._publisher_account_matches(project_id, client):
                return TelegramOpportunityPreflightResult(
                    status="PRECHECK_FAILED", handle=handle, reason="PUBLISHER_ACCOUNT_CHANGED"
                )
            stage = "COMMUNITY_LOOKUP_FAILED"
            entity = await client.get_entity(f"@{handle}")
            if bool(getattr(entity, "megagroup", False)):
                stage = "MEMBERSHIP_LOOKUP_FAILED"
                return await self._group_result(client, entity, handle)
            stage = "DISCUSSION_LOOKUP_FAILED"
            access = await self._access_checker(client, entity)
            status, reason = _discussion_result(access)
            return TelegramOpportunityPreflightResult(
                status=status,
                handle=handle,
                reason=reason,
                linked_chat_id=getattr(access, "linked_chat_id", None),
                required_stars=star_amount(getattr(access, "required_stars", None)),
                peer_id=getattr(entity, "id", None),
            )
        except Exception as exc:
            return _check_error(exc, stage, handle)
        finally:
            await self._disconnect_safely(client)

    async def _check_comment_target(
        self,
        project_id: UUID,
        target_url: str,
        *,
        require_latest: bool = False,
    ) -> TelegramOpportunityPreflightResult:
        mode = TelegramParticipationMode.CHANNEL_COMMENT.value
        target = self.parse_comment_target(target_url)
        if target is None:
            return TelegramOpportunityPreflightResult(
                status="PRECHECK_FAILED",
                reason="INVALID_TARGET_URL",
                action_target_mode=mode,
            )

        known_restriction = self._restriction_checker(project_id, target.handle)
        if known_restriction is not None:
            return TelegramOpportunityPreflightResult(
                status="NO_WRITE_ACCESS",
                handle=target.handle,
                post_id=target.post_id,
                reason=str(known_restriction.get("reason") or "KNOWN_COMMUNITY_WRITE_RESTRICTION"),
                action_target_mode=mode,
            )

        client, error = self._client_for_project(project_id, target.handle, target.post_id, mode)
        if error is not None:
            return error
        assert client is not None

        stage: AccessFailure = "SESSION_UNAVAILABLE"
        try:
            await client.connect()
            if not await client.is_user_authorized():
                return TelegramOpportunityPreflightResult(
                    status="PRECHECK_FAILED",
                    handle=target.handle,
                    post_id=target.post_id,
                    reason="SESSION_NOT_AUTHORIZED",
                    action_target_mode=mode,
                )

            if not await self._publisher_account_matches(project_id, client):
                return TelegramOpportunityPreflightResult(
                    status="PRECHECK_FAILED", handle=target.handle, reason="PUBLISHER_ACCOUNT_CHANGED"
                )
            stage = "COMMUNITY_LOOKUP_FAILED"
            entity = await client.get_entity(f"@{target.handle}")
            stage = "MESSAGE_LOOKUP_FAILED"
            message = await self._post_for_check(client, entity, target.post_id, require_latest)
            if message is None or int(getattr(message, "id", 0) or 0) != target.post_id:
                return TelegramOpportunityPreflightResult(
                    status="PRECHECK_FAILED",
                    handle=target.handle,
                    post_id=target.post_id,
                    reason="TARGET_NO_LONGER_LATEST" if require_latest and message else "TARGET_NOT_FOUND",
                    action_target_mode=mode,
                )
            replies = getattr(message, "replies", None)
            if replies is None or getattr(replies, "comments", None) is False:
                return TelegramOpportunityPreflightResult(
                    status="NO_DISCUSSION",
                    handle=target.handle,
                    post_id=target.post_id,
                    reason="TARGET_HAS_NO_DISCUSSION",
                    action_target_mode=mode,
                )

            stage = "DISCUSSION_LOOKUP_FAILED"
            access = await self._access_checker(client, entity)
            linked = getattr(access, "linked_chat_id", None)
            if linked and getattr(replies, "channel_id", None) not in {None, linked}:
                return TelegramOpportunityPreflightResult(
                    status="NO_DISCUSSION", handle=target.handle, post_id=target.post_id,
                    reason="TARGET_DISCUSSION_CHANGED", action_target_mode=mode,
                )
            status, reason = _discussion_result(access)
            return TelegramOpportunityPreflightResult(
                status=status,
                handle=target.handle,
                post_id=target.post_id,
                linked_chat_id=(int(getattr(access, "linked_chat_id", 0) or 0) or None),
                required_stars=star_amount(getattr(access, "required_stars", None)),
                peer_id=getattr(entity, "id", None),
                reason=reason,
                action_target_mode=mode,
                latest_comment_post=channel_post_fingerprint(
                    getattr(entity, "id", None), target.post_id,
                    getattr(message, "message", None), getattr(message, "date", None),
                ) if require_latest and status == "READY" else None,
            )
        except Exception as exc:
            return _check_error(exc, stage, target.handle, target.post_id, mode)
        finally:
            await self._disconnect_safely(client)

    @staticmethod
    async def _post_for_check(client, entity, post_id, require_latest):
        if require_latest:
            messages = await client.get_messages(entity, limit=1)
            return messages[0] if messages else None
        return await client.get_messages(entity, ids=post_id)

    async def _check_group_target(
        self,
        project_id: UUID,
        target_url: str,
        mode: str,
        *,
        require_latest: bool = False,
        expected_group_message: tuple[int, str] | None = None,
        recheck_group_message: GroupMessageSnapshot | None = None,
    ) -> TelegramOpportunityPreflightResult:
        require_message = mode == TelegramParticipationMode.GROUP_REPLY.value
        parsed = self._parse_public_target(target_url, require_message=require_message)
        if parsed is None:
            return TelegramOpportunityPreflightResult(
                status="PRECHECK_FAILED",
                reason="INVALID_TARGET_URL",
                action_target_mode=mode,
            )
        handle, post_id = parsed

        def failed(reason: str) -> TelegramOpportunityPreflightResult:
            return TelegramOpportunityPreflightResult(
                status="PRECHECK_FAILED", handle=handle, post_id=post_id,
                reason=reason, action_target_mode=mode,
            )

        if recheck_group_message:
            if (not require_latest or expected_group_message is not None
                    or (require_message and post_id != recheck_group_message.number)):
                return failed("INVALID_GROUP_MESSAGE_CONTEXT")
            peer = recheck_group_message.peer
        elif expected_group_message is not None:
            peer, text = expected_group_message
            if (
                not require_message or not require_latest or type(peer) is not int or peer <= 0
                or not isinstance(text, str) or not text.strip()
            ):
                return failed("INVALID_GROUP_MESSAGE_CONTEXT")

        known_restriction = self._restriction_checker(project_id, handle)
        if known_restriction is not None:
            return TelegramOpportunityPreflightResult(
                status="NO_WRITE_ACCESS",
                handle=handle,
                post_id=post_id,
                reason=str(known_restriction.get("reason") or "KNOWN_COMMUNITY_WRITE_RESTRICTION"),
                action_target_mode=mode,
            )

        client, error = self._client_for_project(project_id, handle, post_id, mode)
        if error is not None:
            return error
        assert client is not None

        stage: AccessFailure = "SESSION_UNAVAILABLE"
        try:
            await client.connect()
            if not await client.is_user_authorized():
                return TelegramOpportunityPreflightResult(
                    status="PRECHECK_FAILED",
                    handle=handle,
                    post_id=post_id,
                    reason="SESSION_NOT_AUTHORIZED",
                    action_target_mode=mode,
                )
            if not await self._publisher_account_matches(project_id, client):
                return TelegramOpportunityPreflightResult(
                    status="PRECHECK_FAILED", handle=handle, reason="PUBLISHER_ACCOUNT_CHANGED"
                )
            stage = "COMMUNITY_LOOKUP_FAILED"
            entity = await client.get_entity(f"@{handle}")
            if not bool(getattr(entity, "megagroup", False)):
                return failed("TARGET_IS_NOT_GROUP")

            if recheck_group_message:
                # A second move ends this attempt, including a switch to a standalone draft.
                if getattr(entity, "id", None) != peer:
                    return failed("TARGET_GROUP_CHANGED")
                stage = "MESSAGE_LOOKUP_FAILED"
                number = recheck_group_message.number
                message = await self._post_for_check(client, entity, number, True)
                message = await latest_group_entry(client, entity, peer, message, expected_id=number)
                if not message or getattr(message, "id", None) != number:
                    return failed("TARGET_NO_LONGER_LATEST" if message else "TARGET_NOT_FOUND")
                if GroupMessageSnapshot.from_message(message, entity, handle) != recheck_group_message:
                    return failed("TARGET_MESSAGE_CHANGED")
            elif require_message:
                if expected_group_message is not None and getattr(entity, "id", None) != peer:
                    return failed("TARGET_GROUP_CHANGED")
                stage = "MESSAGE_LOOKUP_FAILED"
                message = await self._post_for_check(client, entity, post_id, require_latest)
                if expected_group_message is not None:
                    # Skip a join notice, but keep the publisher's own post as a veto.
                    message = await latest_group_entry(client, entity, peer, message, expected_id=post_id)
                if message is None or int(getattr(message, "id", 0) or 0) != post_id:
                    if (
                        expected_group_message and type(getattr(message, "id", None)) is int
                        and message.id > post_id
                    ):
                        return TelegramOpportunityPreflightResult(
                            status="PRECHECK_FAILED", handle=handle, post_id=post_id, action_target_mode=mode,
                            reason="TARGET_NO_LONGER_LATEST",
                            newer_group_message=GroupMessageSnapshot.from_message(message, entity, handle),
                        )
                    return failed(
                        "TARGET_NO_LONGER_LATEST" if require_latest and message else "TARGET_NOT_FOUND"
                    )
                if expected_group_message is not None:
                    # Only the publisher's session can identify its own outgoing messages.
                    if getattr(message, "out", False):
                        return failed("TARGET_IS_OWN_MESSAGE")
                    actual = getattr(message, "message", None)
                    if not isinstance(actual, str) or actual.strip() != text.strip():
                        return failed("TARGET_MESSAGE_CHANGED")

            stage = "MEMBERSHIP_LOOKUP_FAILED"
            return await self._group_result(client, entity, handle, post_id, mode)
        except Exception as exc:
            return _check_error(exc, stage, handle, post_id, mode)
        finally:
            await self._disconnect_safely(client)

    async def _group_result(self, client, entity, handle, post_id=None, mode=None):
        status, detail = await self._group_write_status(client, entity)
        stars = star_amount(detail)
        return TelegramOpportunityPreflightResult(
            status=status, handle=handle, post_id=post_id, action_target_mode=mode,
            reason="PAID_MESSAGE_REQUIRED" if stars else detail, required_stars=stars,
            peer_id=getattr(entity, "id", None),
        )

    async def _group_write_status(self, client: Any, entity: Any) -> tuple[str, str | int | None]:
        """Second value is a failure code or the required number of Stars for this sender."""
        if type(entity).__name__ == "ChannelForbidden" or getattr(entity, "kicked", False):
            return "PRECHECK_FAILED", "COMMUNITY_UNAVAILABLE"
        if getattr(entity, "min", False):
            return "PRECHECK_FAILED", "MEMBERSHIP_LOOKUP_FAILED"
        try:
            participant_result = await client(GetParticipantRequest(entity, "me"))
        except Exception as exc:
            error_type = type(exc).__name__
            if error_type == "UserNotParticipantError":
                participant = None
            elif error_type in {"ChatWriteForbiddenError", "UserBannedInChannelError"}:
                return "NO_WRITE_ACCESS", error_type
            else:
                return "PRECHECK_FAILED", access_failure_code(error_type) or "MEMBERSHIP_LOOKUP_FAILED"
        else:
            participant = getattr(participant_result, "participant", None)
            if participant is None:
                return "PRECHECK_FAILED", "MEMBERSHIP_LOOKUP_FAILED"

        # Joining cannot resolve an explicit write restriction. A partial peer or
        # ambiguous participant cannot establish permission to write or to join.
        if _send_messages_blocked(entity, participant):
            return "NO_WRITE_ACCESS", "WRITE_ACCESS_RIGHTS_BLOCKED"
        if type(participant).__name__ == "ChannelParticipantBanned" or getattr(participant, "kicked", False):
            return "PRECHECK_FAILED", "MEMBERSHIP_RESTRICTED"
        outside = participant is None or type(participant).__name__ == "ChannelParticipantLeft"
        if outside and not public_join_aliases(entity):
            return "PRECHECK_FAILED", "PUBLIC_GROUP_UNVERIFIED"
        if not outside and getattr(participant, "left", False):
            return "PRECHECK_FAILED", "MEMBERSHIP_LOOKUP_FAILED"
        # This same check runs immediately before an automated join and for pool senders.
        price = await group_message_price(client, entity)
        if price != 0:
            return "PRECHECK_FAILED", price or "MESSAGE_PRICE_UNKNOWN"
        if outside:
            return "JOIN_REQUIRED", "USER_NOT_PARTICIPANT"
        return "READY", None

    async def _publisher_account_matches(self, project_id, client):
        expected = self._restriction_memory.account_key(project_id)
        get_me = getattr(client, "get_me", None)
        if not callable(get_me):
            return True  # Injected offline transports have no remote identity API.
        me = await get_me()
        return bool(
            expected
            and self._restriction_memory.account_key_from_user_id(getattr(me, "id", None)) == expected
        )

    def _client_for_project(
        self,
        project_id: UUID,
        handle: str,
        post_id: int | None,
        mode: str,
    ) -> tuple[Any | None, TelegramOpportunityPreflightResult | None]:
        try:
            session = self._session_provider(project_id)
            client = self._client_factory(session)
        except Exception as exc:
            return None, _check_error(exc, "SESSION_UNAVAILABLE", handle, post_id, mode)
        return client, None

    @staticmethod
    async def _disconnect_safely(client: Any) -> None:
        try:
            await client.disconnect()
        except Exception:
            pass

    @staticmethod
    def parse_comment_target(target_url: str) -> TelegramCommentTarget | None:
        parsed = TelegramOpportunityPreflightService._parse_public_target(
            target_url,
            require_message=True,
        )
        if parsed is None:
            return None
        handle, post_id = parsed
        if post_id is None:
            return None
        return TelegramCommentTarget(handle=handle, post_id=post_id)

    @staticmethod
    def _parse_public_target(
        target_url: str,
        *,
        require_message: bool,
    ) -> tuple[str, int | None] | None:
        parts = urlsplit(str(target_url or "").strip())
        host = parts.netloc.lower().removeprefix("www.")
        if host not in {"t.me", "telegram.me"}:
            return None
        segments = [segment for segment in parts.path.split("/") if segment]
        if segments and segments[0] == "s":
            segments = segments[1:]
        if not segments:
            return None
        handle = segments[0].strip().lstrip("@")
        if not handle or handle.startswith("+") or handle.casefold() == "joinchat":
            return None
        if require_message:
            if len(segments) != 2:
                return None
            try:
                post_id = int(segments[1])
            except (TypeError, ValueError):
                return None
            if post_id <= 0:
                return None
            return handle, post_id
        if len(segments) != 1:
            return None
        return handle, None

    @staticmethod
    def _default_client(session: str) -> TelegramClient:
        settings = get_settings()
        api_id = settings.telegram_client_publish_api_id
        api_hash = settings.telegram_client_publish_api_hash
        if api_id is None or api_hash is None:
            raise RuntimeError("Telegram client publishing credentials are not configured")
        return TelegramClient(
            StringSession(session),
            api_id,
            api_hash.get_secret_value(),
        )


telegram_opportunity_preflight_service = TelegramOpportunityPreflightService()
