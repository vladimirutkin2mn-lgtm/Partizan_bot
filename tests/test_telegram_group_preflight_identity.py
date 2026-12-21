"""Only the verified publisher may establish that the candidate is still someone else's question."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call
from uuid import uuid4

import pytest

from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService

GROUP = "https://t.me/fixture_group"
TARGET = f"{GROUP}/42"
PEER = 991042
TEXT = "Какие форматы встреч вы предпочитаете и почему?"


@pytest.fixture
def publisher():
    entity = SimpleNamespace(id=PEER, megagroup=True)
    message = SimpleNamespace(id=42, message=f"  {TEXT}\n", out=False)
    client = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
        get_entity=AsyncMock(return_value=entity), get_messages=AsyncMock(return_value=[message]),
    )
    memory = SimpleNamespace(
        account_key=lambda _: "publisher", observe_preflight=Mock(), get=lambda *_: None,
    )
    service = TelegramOpportunityPreflightService(
        session_provider=lambda _: "fixture", client_factory=lambda _: client, restriction_memory=memory,
    )
    service._group_write_status = AsyncMock(return_value=("READY", None))
    return service, client, entity, message


@pytest.mark.parametrize(("changes", "reason"), [
    ({}, None),
    ({"out": True}, "TARGET_IS_OWN_MESSAGE"),
    ({"message": TEXT.lower()}, "TARGET_MESSAGE_CHANGED"),
    ({"message": None}, "TARGET_MESSAGE_CHANGED"),
    ({"id": 43}, "TARGET_NO_LONGER_LATEST"),
    ({"peer_id": SimpleNamespace(channel_id=PEER + 1)}, "MESSAGE_LOOKUP_FAILED"),
])
async def test_contextual_reply_verifies_current_publisher_view(publisher, changes, reason):
    service, client, entity, message = publisher
    vars(message).update(changes)
    result = await service.check_target(
        uuid4(), TARGET, "GROUP_REPLY", require_latest=True, expected_group_message=(PEER, TEXT),
    )
    assert result.status == ("PRECHECK_FAILED" if reason else "READY")
    assert result.reason == reason
    assert (result.handle, result.post_id, result.action_target_mode) == ("fixture_group", 42, "GROUP_REPLY")
    assert TEXT not in str(result.public_dict())
    client.get_messages.assert_awaited_once_with(entity, limit=1)
    client.disconnect.assert_awaited_once()
    if reason:
        service._group_write_status.assert_not_awaited()
    else:
        service._group_write_status.assert_awaited_once_with(client, entity)


@pytest.mark.parametrize("current_peer", [PEER + 1, None])
async def test_reassigned_handle_fails_before_fetching_the_other_groups_messages(publisher, current_peer):
    service, client, entity, _ = publisher
    entity.id = current_peer
    result = await service.check_target(
        uuid4(), TARGET, "GROUP_REPLY", require_latest=True, expected_group_message=(PEER, TEXT),
    )
    assert (result.status, result.reason) == ("PRECHECK_FAILED", "TARGET_GROUP_CHANGED")
    client.get_messages.assert_not_awaited()
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize(("changes", "reason"), [
    ({}, None),
    ({"id": 43}, "TARGET_NO_LONGER_LATEST"),
    ({"out": True}, "TARGET_IS_OWN_MESSAGE"),
    ({"message": "Edited after discovery"}, "TARGET_MESSAGE_CHANGED"),
    ({"peer_id": SimpleNamespace(channel_id=PEER + 1)}, "MESSAGE_LOOKUP_FAILED"),
])
async def test_join_notice_does_not_bypass_exact_reply_checks(publisher, changes, reason):
    service, client, entity, message = publisher
    notice = SimpleNamespace(id=44, peer_id=SimpleNamespace(channel_id=PEER), action=object())
    message.peer_id = notice.peer_id
    vars(message).update(changes)
    client.get_messages.side_effect = [[notice], [message]]
    result = await service.check_target(
        uuid4(), TARGET, "GROUP_REPLY", require_latest=True, expected_group_message=(PEER, TEXT),
    )
    assert result.status == ("PRECHECK_FAILED" if reason else "READY")
    assert result.reason == reason
    assert client.get_messages.await_args_list == [call(entity, limit=1), call(entity, limit=3, offset_id=44)]
    assert service._group_write_status.await_count == (0 if reason else 1)
    client.disconnect.assert_awaited_once()


@pytest.mark.parametrize(("latest", "context"), [
    (False, (PEER, TEXT)), (True, (None, TEXT)), (True, (True, TEXT)), (True, (PEER, " ")),
    (True, (PEER, None)),
])
async def test_partial_research_evidence_cannot_become_an_unbound_check(publisher, latest, context):
    service, client, _, _ = publisher
    result = await service.check_target(
        uuid4(), TARGET, "GROUP_REPLY", require_latest=latest, expected_group_message=context,
    )
    assert (result.status, result.reason) == ("PRECHECK_FAILED", "INVALID_GROUP_MESSAGE_CONTEXT")
    client.connect.assert_not_awaited()


async def test_ordinary_group_checks_do_not_require_contextual_draft_evidence(publisher):
    service, client, entity, message = publisher
    project = uuid4()
    standalone = await service.check_target(project, GROUP, "STANDALONE_POST")
    assert standalone.execution_ready
    client.get_messages.assert_not_awaited()
    client.get_messages.return_value = message
    reply = await service.check_target(project, TARGET, "GROUP_REPLY")
    assert reply.execution_ready
    client.get_messages.assert_awaited_once_with(entity, ids=42)
