from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

from telethon.errors import UserNotParticipantError
from telethon.tl.functions.channels import (
    GetFullChannelRequest,
    GetParticipantRequest,
    JoinChannelRequest,
)

from app.telegram_paid_messages import group_message_price

_READY = "READY"
_JOIN_REQUIRED = "JOIN_REQUIRED"
_NO_WRITE_ACCESS = "NO_WRITE_ACCESS"
_NO_DISCUSSION = "NO_DISCUSSION"
_PRECHECK_FAILED = "PRECHECK_FAILED"
_JOIN_FAILED = "JOIN_FAILED"
_SAFE_RPC_MESSAGE = re.compile(r"^[A-Z0-9_]{2,120}$")
_WRITE_RESTRICTION_ERROR_TYPES = {
    "ChatWriteForbiddenError",
    "UserBannedInChannelError",
}


@dataclass(frozen=True)
class TelegramCommentAccess:
    status: str
    linked_chat_id: int | None = None
    joined: bool = False
    error_type: str | None = None
    rpc_code: int | None = None
    rpc_message: str | None = None
    _linked_entity: Any | None = None
    required_stars: int | None = None

    @property
    def ready(self) -> bool:
        return self.status == _READY

    def public_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "linked_chat_id": self.linked_chat_id,
            "joined": self.joined,
        }
        if self.required_stars:
            payload["required_stars"] = self.required_stars
        if self.error_type:
            payload["error_type"] = self.error_type
        if self.rpc_code is not None:
            payload["rpc_code"] = self.rpc_code
        if self.rpc_message:
            payload["rpc_message"] = self.rpc_message
        return payload


def safe_telegram_rpc_error(exc: Exception) -> dict[str, object]:
    payload: dict[str, object] = {"error_type": type(exc).__name__}
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        payload["rpc_code"] = code
    message = getattr(exc, "message", None)
    if isinstance(message, str) and _SAFE_RPC_MESSAGE.fullmatch(message):
        payload["rpc_message"] = message
    return payload


def _error_access(
    status: str,
    exc: Exception,
    *,
    linked_chat_id: int | None = None,
) -> TelegramCommentAccess:
    safe = safe_telegram_rpc_error(exc)
    return TelegramCommentAccess(
        status=status,
        linked_chat_id=linked_chat_id,
        error_type=str(safe.get("error_type") or "TelegramError"),
        rpc_code=safe.get("rpc_code") if isinstance(safe.get("rpc_code"), int) else None,
        rpc_message=str(safe["rpc_message"]) if safe.get("rpc_message") else None,
    )


def _preflight_error_status(exc: Exception) -> str:
    if type(exc).__name__ in _WRITE_RESTRICTION_ERROR_TYPES:
        return _NO_WRITE_ACCESS
    return _PRECHECK_FAILED


def _send_messages_blocked(entity: Any, participant: Any) -> bool:
    participant_name = type(participant).__name__
    if participant_name in {"ChannelParticipantCreator", "ChannelParticipantAdmin"}:
        return False
    rights = (
        getattr(participant, "banned_rights", None),
        getattr(entity, "banned_rights", None),
        getattr(entity, "default_banned_rights", None),
    )
    return any(
        bool(getattr(restriction, flag, False))
        for restriction in rights
        for flag in ("view_messages", "send_messages", "send_plain")
    )


def _nonmember_comment_access(entity: Any, linked_chat_id: int) -> TelegramCommentAccess:
    # Discussion groups can allow guests to comment. Non-membership alone does
    # not require a join: Telegram controls that with channel.join_to_send.
    # Missing/partial entity data cannot establish guest write access.
    if _send_messages_blocked(entity, None):
        status, reason = _NO_WRITE_ACCESS, None
    elif (
        not bool(getattr(entity, "megagroup", False))
        or bool(getattr(entity, "min", False))
        or not hasattr(entity, "join_to_send")
    ):
        status, reason = _PRECHECK_FAILED, "DISCUSSION_ACCESS_FLAGS_UNKNOWN"
    else:
        status = _JOIN_REQUIRED if bool(entity.join_to_send) else _READY
        reason = None
    return TelegramCommentAccess(
        status=status,
        linked_chat_id=linked_chat_id,
        error_type=reason,
        _linked_entity=entity,
    )


async def preflight_comment_access(client: Any, channel: Any) -> TelegramCommentAccess:
    """Read-only linked-discussion write check, including guest comments."""
    try:
        full = await client(GetFullChannelRequest(channel))
    except Exception as exc:
        return _error_access(_preflight_error_status(exc), exc)

    linked_chat_id = int(getattr(getattr(full, "full_chat", None), "linked_chat_id", 0) or 0)
    if linked_chat_id <= 0:
        return TelegramCommentAccess(status=_NO_DISCUSSION)

    linked_entity = next(
        (
            chat
            for chat in (getattr(full, "chats", None) or [])
            if int(getattr(chat, "id", 0) or 0) == linked_chat_id
        ),
        None,
    )
    # Telegram may supply only a minimal discussion in the channel response.
    # Resolve that exact group once. Never refresh away a denial or trust the
    # source channel's flags as a substitute for the group's own rights.
    if linked_entity is None or (
        getattr(linked_entity, "min", False)
        and type(linked_entity).__name__ != "ChannelForbidden"
        and not getattr(linked_entity, "kicked", False)
        and not _send_messages_blocked(linked_entity, None)
    ):
        try:
            linked_entity = await client.get_entity(linked_chat_id)
        except Exception as exc:
            return _error_access(
                _preflight_error_status(exc),
                exc,
                linked_chat_id=linked_chat_id,
            )

    def incomplete(reason: str) -> TelegramCommentAccess:
        return TelegramCommentAccess(
            status=_PRECHECK_FAILED, linked_chat_id=linked_chat_id, error_type=reason,
        )

    if (
        type(linked_entity).__name__ == "ChannelForbidden" or getattr(linked_entity, "kicked", False)
        or getattr(linked_entity, "id", None) != linked_chat_id
    ):
        return incomplete("COMMUNITY_UNAVAILABLE")
    if not getattr(linked_entity, "megagroup", False) or getattr(linked_entity, "min", False):
        return incomplete("DISCUSSION_ACCESS_FLAGS_UNKNOWN")

    # A linked discussion is itself a group, including when a guest can comment.
    price = await group_message_price(client, linked_entity)
    if price != 0:
        return TelegramCommentAccess(
            status=_PRECHECK_FAILED, linked_chat_id=linked_chat_id, required_stars=price,
            error_type="PAID_MESSAGE_REQUIRED" if price else "MESSAGE_PRICE_UNKNOWN",
        )

    try:
        participant_result = await client(GetParticipantRequest(linked_entity, "me"))
    except UserNotParticipantError:
        return _nonmember_comment_access(linked_entity, linked_chat_id)
    except Exception as exc:
        return _error_access(
            _preflight_error_status(exc),
            exc,
            linked_chat_id=linked_chat_id,
        )

    participant = getattr(participant_result, "participant", None)
    if participant is None:
        return incomplete("MEMBERSHIP_LOOKUP_FAILED")
    if _send_messages_blocked(linked_entity, participant):
        return TelegramCommentAccess(
            status=_NO_WRITE_ACCESS,
            linked_chat_id=linked_chat_id,
            _linked_entity=linked_entity,
        )
    # A restricted participant can carry left=True too. Only an explicit
    # non-member result may use guest rights or lead to a membership request.
    if type(participant).__name__ == "ChannelParticipantBanned" or getattr(participant, "kicked", False):
        return incomplete("MEMBERSHIP_RESTRICTED")
    if type(participant).__name__ == "ChannelParticipantLeft":
        return _nonmember_comment_access(linked_entity, linked_chat_id)
    if getattr(participant, "left", False):
        return incomplete("MEMBERSHIP_LOOKUP_FAILED")
    return TelegramCommentAccess(
        status=_READY,
        linked_chat_id=linked_chat_id,
        _linked_entity=linked_entity,
    )


async def ensure_comment_access(
    client: Any,
    channel: Any,
    *,
    allow_join: bool,
) -> TelegramCommentAccess:
    """Preflight access and, only when explicitly allowed, join the linked discussion once."""
    access = await preflight_comment_access(client, channel)
    if access.status != _JOIN_REQUIRED or not allow_join:
        return access

    try:
        await client(JoinChannelRequest(access._linked_entity))
    except Exception as exc:
        status = _NO_WRITE_ACCESS if type(exc).__name__ in _WRITE_RESTRICTION_ERROR_TYPES else _JOIN_FAILED
        return _error_access(status, exc, linked_chat_id=access.linked_chat_id)

    rechecked = await preflight_comment_access(client, channel)
    return replace(rechecked, joined=True)
