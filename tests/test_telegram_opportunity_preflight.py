from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService


class FakeClient:
    def __init__(self, *, message, authorized: bool = True) -> None:
        self.message = message
        self.authorized = authorized
        self.connected = False

    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def get_entity(self, handle: str):
        return SimpleNamespace(id=123, username=handle.lstrip("@"))

    async def get_messages(self, entity, *, ids: int):
        del entity, ids
        return self.message


@pytest.mark.asyncio
async def test_preflight_rejects_exact_post_without_discussion() -> None:
    client = FakeClient(message=SimpleNamespace(id=794, replies=None))
    service = TelegramOpportunityPreflightService(
        session_provider=lambda project_id: "session",
        client_factory=lambda session: client,
    )

    result = await service.check_comment_target(
        uuid4(),
        "https://t.me/Bizarre_afisha/794",
    )

    assert result.status == "NO_DISCUSSION"
    assert result.reason == "TARGET_HAS_NO_DISCUSSION"
    assert result.execution_ready is False
    assert client.connected is False


@pytest.mark.asyncio
async def test_preflight_keeps_join_required_visible_but_not_execution_ready() -> None:
    client = FakeClient(message=SimpleNamespace(id=523, replies=SimpleNamespace(replies=4)))

    async def access_checker(client_arg, entity):
        del client_arg, entity
        return SimpleNamespace(
            status="JOIN_REQUIRED",
            linked_chat_id=555,
            error_type=None,
        )

    service = TelegramOpportunityPreflightService(
        session_provider=lambda project_id: "session",
        client_factory=lambda session: client,
        access_checker=access_checker,
    )

    result = await service.check_comment_target(
        uuid4(),
        "https://t.me/freepeopleschedule/523",
    )

    assert result.status == "JOIN_REQUIRED"
    assert result.linked_chat_id == 555
    assert result.recoverable is True
    assert result.execution_ready is False


@pytest.mark.asyncio
async def test_preflight_known_ban_overrides_read_only_ready_signal() -> None:
    client = FakeClient(message=SimpleNamespace(id=2103, replies=SimpleNamespace(replies=8)))
    project_id = uuid4()
    service = TelegramOpportunityPreflightService(
        session_provider=lambda project_id: "session",
        client_factory=lambda session: client,
        restriction_checker=lambda candidate_project_id, handle: (
            {
                "reason": "ACCOUNT_BANNED_IN_COMMUNITY",
                "community_handle": handle.casefold(),
            }
            if candidate_project_id == project_id and handle.casefold() == "a_sfera"
            else None
        ),
    )

    result = await service.check_comment_target(
        project_id,
        "https://t.me/a_sfera/2103",
    )

    assert result.status == "NO_WRITE_ACCESS"
    assert result.reason == "ACCOUNT_BANNED_IN_COMMUNITY"
    assert result.execution_ready is False
    assert result.recoverable is False
    assert client.connected is False


def test_parse_requires_exact_message_target() -> None:
    service = TelegramOpportunityPreflightService(
        session_provider=lambda project_id: "session",
        client_factory=lambda session: None,
    )

    assert service.parse_comment_target("https://t.me/Bizarre_afisha/794") is not None
    assert service.parse_comment_target("https://t.me/Bizarre_afisha") is None
    assert service.parse_comment_target("https://example.com/Bizarre_afisha/794") is None


@pytest.mark.parametrize("mode", ["CHANNEL_COMMENT", "GROUP_REPLY"])
@pytest.mark.parametrize("latest", [794, 795])
async def test_live_draft_checks_the_actual_latest_message(mode, latest):
    from unittest.mock import AsyncMock

    client = FakeClient(message=None)
    client.get_entity = AsyncMock(return_value=SimpleNamespace(megagroup=mode == "GROUP_REPLY"))
    client.get_messages = AsyncMock(return_value=[SimpleNamespace(id=latest, replies=object())])
    service = TelegramOpportunityPreflightService(
        session_provider=lambda _: "test", client_factory=lambda _: client,
        access_checker=AsyncMock(return_value=SimpleNamespace(status="READY")),
    )
    service._group_write_status = AsyncMock(return_value=("READY", None))
    result = await service.check_target(uuid4(), "https://t.me/example_group/794", mode, require_latest=True)
    assert result.execution_ready is (latest == 794)
    assert result.reason == (None if latest == 794 else "TARGET_NO_LONGER_LATEST")
    assert client.get_messages.await_args.kwargs == {"limit": 1}
    assert not client.connected


@pytest.mark.parametrize(("where", "error", "expected"), [
    ("connect", "TimeoutError", "TELEGRAM_TIMEOUT"),
    ("get_entity", "ChannelPrivateError", "COMMUNITY_UNAVAILABLE"),
    ("get_entity", "ValueError", "COMMUNITY_LOOKUP_FAILED"),
    ("get_messages", "FloodWaitError", "TELEGRAM_WAIT"),
    ("get_messages", "PrivateError", "MESSAGE_LOOKUP_FAILED"),
    ("discussion", "DISCUSSION_ACCESS_FLAGS_UNKNOWN", "DISCUSSION_ACCESS_FLAGS_UNKNOWN"),
    ("discussion", "PrivateError", "DISCUSSION_LOOKUP_FAILED"),
])
async def test_incomplete_preflight_reports_only_known_failure_or_step(where, error, expected):
    from unittest.mock import AsyncMock

    from app.telegram_target_selection import selection_row

    target = "https://t.me/public_post/42"
    client = FakeClient(message=SimpleNamespace(id=42, replies=object()))
    if where != "discussion":
        setattr(client, where, AsyncMock(side_effect=type(error, (Exception,), {})("private message")))
    service = TelegramOpportunityPreflightService(
        session_provider=lambda _: "session", client_factory=lambda _: client,
        access_checker=AsyncMock(return_value=SimpleNamespace(
            status="PRECHECK_FAILED", error_type=error, linked_chat_id=1234567,
        )),
    )
    result = await service.check_target(uuid4(), target, "CHANNEL_COMMENT")
    row = selection_row("CHANNEL_COMMENT", target, result)
    assert row.access == row.reason == "PRECHECK_FAILED"
    assert row.access_failure == expected
    assert not any(text in row.model_dump_json() for text in ("PrivateError", "private message", "1234567"))
    assert not client.connected


@pytest.mark.parametrize("mode", ["GROUP_REPLY", "CHANNEL_COMMENT"])
@pytest.mark.parametrize("error", ["UserBannedInChannelError", "ChatWriteForbiddenError"])
async def test_exact_target_write_denial_is_no_longer_a_retryable_failure(mode, error):
    from unittest.mock import AsyncMock

    from app.runtime_store import MemoryRuntimeStateStore
    from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory

    project = uuid4()
    store = MemoryRuntimeStateStore()
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 41})
    memory = TelegramCommunityRestrictionMemory(store)
    client = FakeClient(message=None)
    client.get_entity = AsyncMock(side_effect=type(error, (Exception,), {})("private"))
    service = TelegramOpportunityPreflightService(
        session_provider=lambda _: "session", client_factory=lambda _: client, restriction_memory=memory,
    )
    result = await service.check_target(project, "https://t.me/public_peer/42", mode)
    assert (result.status, result.reason) == ("NO_WRITE_ACCESS", error)
    assert memory.get(project, "public_peer") is not None
    assert not client.connected


@pytest.mark.parametrize("participant,changes,expected", [
    ("left", {}, "JOIN_REQUIRED"),
    ("left", {"username": None}, "PRECHECK_FAILED"),
    ("left", {"username": None, "usernames": [SimpleNamespace(active=True, username="alias")]},
     "JOIN_REQUIRED"),
    ("left", {"username": None, "usernames": [SimpleNamespace(active=False, username="alias")]},
     "PRECHECK_FAILED"),
    ("left", {"min": True}, "PRECHECK_FAILED"),
    ("left", {"kicked": True}, "PRECHECK_FAILED"),
    ("left", {"default_banned_rights": SimpleNamespace(send_plain=True)}, "NO_WRITE_ACCESS"),
    ("not_joined", {"default_banned_rights": SimpleNamespace(send_messages=True)}, "NO_WRITE_ACCESS"),
    ("not_joined", {"banned_rights": SimpleNamespace(view_messages=True)}, "NO_WRITE_ACCESS"),
    ("banned", {}, "PRECHECK_FAILED"),
    ("banned_left", {}, "PRECHECK_FAILED"),
    ("unknown", {}, "PRECHECK_FAILED"),
    ("missing", {}, "PRECHECK_FAILED"),
])
async def test_left_or_unknown_participant_never_grants_group_write_access(participant, changes, expected):
    from unittest.mock import AsyncMock

    from telethon.errors import UserNotParticipantError
    from telethon.tl.functions.channels import GetParticipantRequest
    from telethon.tl.types import ChannelParticipantBanned, ChannelParticipantLeft, PeerUser

    entity = SimpleNamespace(**{"megagroup": True, "username": "public_group", **changes})
    if participant == "not_joined":
        client = AsyncMock(side_effect=UserNotParticipantError(request=None))
    else:
        if participant == "left":
            member = ChannelParticipantLeft(peer=PeerUser(41))
        elif participant.startswith("banned"):
            member = ChannelParticipantBanned(
                peer=PeerUser(41), left=participant.endswith("left"), date=None, kicked_by=42,
                banned_rights=SimpleNamespace(),
            )
        else:
            member = None if participant == "missing" else SimpleNamespace(left=True)
        client = AsyncMock(return_value=SimpleNamespace(participant=member))
    status, reason = await TelegramOpportunityPreflightService()._group_write_status(client, entity)
    assert status == expected
    assert reason
    assert all(isinstance(call.args[0], GetParticipantRequest) for call in client.await_args_list)
