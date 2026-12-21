from __future__ import annotations

import inspect
from types import SimpleNamespace
from uuid import uuid4

import pytest
from telethon.errors import UserNotParticipantError
from telethon.tl.functions.channels import (
    GetFullChannelRequest,
    GetParticipantRequest,
    JoinChannelRequest,
)
from telethon.tl.types import Channel, ChannelParticipantLeft, ChatPhotoEmpty, PeerUser

from app import telegram_client_publishing_impl
from app.telegram_comment_access import ensure_comment_access, preflight_comment_access
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService


class FakeClient:
    def __init__(
        self,
        *,
        member: bool,
        send_blocked: bool = False,
        join_error: Exception | None = None,
        participant_error: Exception | None = None,
        join_to_send: bool | None = True,
    ):
        self.member = member
        self.send_blocked = send_blocked
        self.join_error = join_error
        self.participant_error = participant_error
        self.join_calls = 0
        self.participant_checks = 0
        self.linked = SimpleNamespace(
            id=222,
            megagroup=True,
            min=False,
            join_to_send=join_to_send,
            default_banned_rights=SimpleNamespace(send_messages=send_blocked),
        )

    async def __call__(self, request):
        if isinstance(request, GetFullChannelRequest):
            return SimpleNamespace(
                full_chat=SimpleNamespace(linked_chat_id=222),
                chats=[self.linked],
            )
        if isinstance(request, GetParticipantRequest):
            assert request.channel is self.linked
            self.participant_checks += 1
            if self.participant_error is not None:
                raise self.participant_error
            if not self.member:
                raise UserNotParticipantError(request)
            return SimpleNamespace(
                participant=SimpleNamespace(banned_rights=None),
            )
        if isinstance(request, JoinChannelRequest):
            assert request.channel is self.linked
            self.join_calls += 1
            if self.join_error is not None:
                raise self.join_error
            self.member = True
            return SimpleNamespace()
        raise AssertionError(f"unexpected request: {type(request).__name__}")

    async def get_entity(self, entity_id):
        assert entity_id == 222
        return self.linked


@pytest.mark.asyncio
async def test_preflight_ready_does_not_join():
    client = FakeClient(member=True)

    access = await ensure_comment_access(client, SimpleNamespace(id=111), allow_join=True)

    assert access.status == "READY"
    assert access.linked_chat_id == 222
    assert access.joined is False
    assert client.join_calls == 0


@pytest.mark.asyncio
async def test_join_required_is_joined_once_and_rechecked():
    client = FakeClient(member=False)

    access = await ensure_comment_access(client, SimpleNamespace(id=111), allow_join=True)

    assert access.status == "READY"
    assert access.joined is True
    assert client.join_calls == 1
    assert client.participant_checks == 2


@pytest.mark.asyncio
async def test_join_required_without_authorization_has_no_side_effect():
    client = FakeClient(member=False)

    access = await ensure_comment_access(client, SimpleNamespace(id=111), allow_join=False)

    assert access.status == "JOIN_REQUIRED"
    assert access.joined is False
    assert client.join_calls == 0


@pytest.mark.asyncio
async def test_join_failure_blocks_publish_path():
    client = FakeClient(member=False, join_error=RuntimeError("private details must not leak"))

    access = await ensure_comment_access(client, SimpleNamespace(id=111), allow_join=True)

    assert access.status == "JOIN_FAILED"
    assert access.error_type == "RuntimeError"
    assert access.rpc_message is None
    assert client.join_calls == 1


@pytest.mark.asyncio
async def test_default_send_ban_is_no_write_access():
    client = FakeClient(member=True, send_blocked=True)

    access = await preflight_comment_access(client, SimpleNamespace(id=111))

    assert access.status == "NO_WRITE_ACCESS"


@pytest.mark.asyncio
async def test_telegram_account_ban_error_is_no_write_access():
    banned_error_type = type("UserBannedInChannelError", (Exception,), {})
    client = FakeClient(member=True, participant_error=banned_error_type("blocked"))

    access = await preflight_comment_access(client, SimpleNamespace(id=111))

    assert access.status == "NO_WRITE_ACCESS"
    assert access.error_type == "UserBannedInChannelError"


def test_generic_customer_transport_never_joins_groups_implicitly():
    source = inspect.getsource(telegram_client_publishing_impl)
    assert "JoinChannelRequest" not in source


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_join", [False, True])
@pytest.mark.parametrize("join_to_send", [False, None])
async def test_guest_comments_ready_without_join(allow_join, join_to_send):
    client = FakeClient(member=False, join_to_send=join_to_send)
    # TL optional true flags are None when absent, not necessarily False.
    client.linked = Channel(
        id=222, title="Discussion", photo=ChatPhotoEmpty(), date=None,
        megagroup=True, left=True, join_to_send=join_to_send,
    )

    access = await ensure_comment_access(client, SimpleNamespace(id=111, left=True), allow_join=allow_join)

    assert access.status == "READY"
    assert access.linked_chat_id == 222
    assert access.joined is False
    assert client.join_calls == 0
    assert client.participant_checks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("rights_field", ["banned_rights", "default_banned_rights"])
@pytest.mark.parametrize("flag", ["view_messages", "send_messages", "send_plain"])
@pytest.mark.parametrize("join_to_send", [True, False])
async def test_guest_write_restrictions_override_membership_setting(rights_field, flag, join_to_send):
    client = FakeClient(member=False, join_to_send=join_to_send)
    setattr(client.linked, rights_field, SimpleNamespace(**{flag: True}))

    access = await ensure_comment_access(client, SimpleNamespace(id=111), allow_join=True)

    assert access.status == "NO_WRITE_ACCESS"
    assert client.join_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("returned_id,expected", [(222, "READY"), (333, "PRECHECK_FAILED")])
async def test_minimal_discussion_requires_full_data_for_the_same_group(returned_id, expected):
    class PartialClient(FakeClient):
        reads = 0

        async def get_entity(self, entity_id):
            assert entity_id == 222
            self.reads += 1
            self.linked = SimpleNamespace(id=returned_id, min=False, megagroup=True, join_to_send=False)
            return self.linked

    client = PartialClient(member=False)
    client.linked.min = True
    result = await preflight_comment_access(client, SimpleNamespace(id=111))
    assert result.status == expected
    assert client.reads == 1 and not client.join_calls
    assert client.participant_checks == int(returned_id == 222)


@pytest.mark.asyncio
@pytest.mark.parametrize("incomplete", ["min", "join_to_send", "megagroup"])
async def test_unknown_guest_access_is_not_ready_or_a_join_instruction(incomplete):
    client = FakeClient(member=False, join_to_send=False)
    if incomplete == "min":
        client.linked.min = True
    else:
        delattr(client.linked, incomplete)

    access = await ensure_comment_access(client, SimpleNamespace(id=111), allow_join=True)

    assert access.status == "PRECHECK_FAILED"
    assert access.error_type == "DISCUSSION_ACCESS_FLAGS_UNKNOWN"
    assert client.join_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("join_to_send, expected", [(True, "JOIN_REQUIRED"), (False, "READY")])
async def test_participant_left_uses_guest_access_rules(join_to_send, expected):
    class LeftClient(FakeClient):
        async def __call__(self, request):
            if isinstance(request, GetParticipantRequest):
                return SimpleNamespace(participant=ChannelParticipantLeft(peer=PeerUser(42)))
            return await super().__call__(request)

    client = LeftClient(member=False, join_to_send=join_to_send)

    access = await preflight_comment_access(client, SimpleNamespace(id=111))

    assert access.status == expected
    assert client.join_calls == 0


@pytest.mark.asyncio
async def test_guest_rpc_errors_are_not_treated_as_write_access():
    client = FakeClient(member=False, join_to_send=False, participant_error=RuntimeError("private detail"))

    access = await preflight_comment_access(client, SimpleNamespace(id=111))

    assert access.status == "PRECHECK_FAILED"
    assert access.error_type == "RuntimeError"
    assert access.rpc_message is None
    assert client.join_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("join_to_send, expected", [(False, "READY"), (True, "JOIN_REQUIRED")])
async def test_exact_post_guest_access_flows_through_opportunity_preflight(join_to_send, expected):
    class OpportunityClient(FakeClient):
        connected = False

        async def connect(self):
            self.connected = True

        async def disconnect(self):
            self.connected = False

        async def is_user_authorized(self):
            return True

        async def get_entity(self, handle):
            assert handle == "@bizarreclubmsk"
            # Source channel flags must not substitute for discussion flags.
            return SimpleNamespace(id=111, left=True, join_to_send=not join_to_send)

        async def get_messages(self, entity, *, ids):
            assert entity.id == 111
            assert ids == 8706
            return SimpleNamespace(id=8706, replies=SimpleNamespace(replies=1))

    client = OpportunityClient(member=False, join_to_send=join_to_send)
    service = TelegramOpportunityPreflightService(
        session_provider=lambda project_id: "synthetic-session",
        client_factory=lambda session: client,
        restriction_checker=lambda project_id, handle: None,
    )

    result = await service.check_comment_target(uuid4(), "https://t.me/bizarreclubmsk/8706")

    assert result.status == expected
    assert result.execution_ready is (expected == "READY")
    assert result.linked_chat_id == 222
    assert result.post_id == 8706
    assert client.connected is False
    assert client.join_calls == 0


@pytest.mark.parametrize("join_to_send", [True, False])
@pytest.mark.parametrize("case,reason", [
    ("banned", "MEMBERSHIP_RESTRICTED"),
    ("banned_left", "MEMBERSHIP_RESTRICTED"),
    ("kicked", "MEMBERSHIP_RESTRICTED"),
    ("peer_kicked", "COMMUNITY_UNAVAILABLE"),
    ("wrong_peer", "COMMUNITY_UNAVAILABLE"),
    ("ambiguous", "MEMBERSHIP_LOOKUP_FAILED"),
    ("missing", "MEMBERSHIP_LOOKUP_FAILED"),
])
async def test_restricted_or_unknown_participant_cannot_be_treated_as_a_guest(case, reason, join_to_send):
    from telethon.tl.types import ChannelParticipantBanned

    class Unavailable(FakeClient):
        async def __call__(self, request):
            if not isinstance(request, GetParticipantRequest):
                return await super().__call__(request)
            if case.startswith("banned"):
                return SimpleNamespace(participant=ChannelParticipantBanned(
                    peer=PeerUser(42), kicked_by=43, date=None, banned_rights=SimpleNamespace(),
                    left=case.endswith("left"),
                ))
            if case == "kicked":
                return SimpleNamespace(participant=SimpleNamespace(kicked=True))
            if case == "ambiguous":
                return SimpleNamespace(participant=SimpleNamespace(left=True))
            return SimpleNamespace()

    client = Unavailable(member=False, join_to_send=join_to_send)
    if case == "peer_kicked":
        client.linked.kicked = True
    if case == "wrong_peer":
        client.linked.id += 1
    access = await ensure_comment_access(client, SimpleNamespace(id=111), allow_join=True)
    assert access.status == "PRECHECK_FAILED" and access.error_type == reason
    assert access.linked_chat_id == 222 and access._linked_entity is None
    assert not access.ready and client.join_calls == 0
