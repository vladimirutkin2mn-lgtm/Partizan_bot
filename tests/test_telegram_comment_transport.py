from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon.tl import types as telegram_types

from app.action_preparation_basis import content_fingerprint
from app.distribution_types import DistributionActionType
from app.telegram_client_publishing import (
    TelegramClientPublishTransportError,
    TelegramPublishTarget,
    TelethonClientPublishTransport,
)
from app.telegram_participation_target import channel_post_fingerprint


@pytest.mark.asyncio
async def test_restored_comment_rechecks_post_body_and_comments_on_the_same_read() -> None:
    post = SimpleNamespace(
        id=321, message="Original post", date=datetime.now(UTC), replies=SimpleNamespace(comments=True),
    )
    client = SimpleNamespace(get_messages=AsyncMock(return_value=[post]))
    channel = SimpleNamespace(id=123, megagroup=False)
    target = TelegramPublishTarget(
        "example_channel", post.id, expected_source_community_id=channel.id, expected_sender_id=456,
        expected_comment_post=channel_post_fingerprint(channel.id, post.id, post.message, post.date),
    )
    check = TelethonClientPublishTransport()._require_latest_reply_target
    await check(client, channel, DistributionActionType.COMMENT, target)
    client.get_messages.assert_awaited_once_with(channel, limit=1)
    for post.message, post.replies.comments in (("Edited", True), ("Original post", False)):
        with pytest.raises(TelegramClientPublishTransportError, match="^TARGET_MESSAGE_CHANGED$"):
            await check(client, channel, DistributionActionType.COMMENT, target)


def test_telethon_transport_uses_comment_to_for_channel_comments() -> None:
    transport = TelethonClientPublishTransport()
    target = TelegramPublishTarget(
        username="relationship_channel",
        reply_to_message_id=321,
    )

    assert transport._send_message_thread_kwargs(
        DistributionActionType.COMMENT,
        target,
    ) == {"comment_to": 321}
    assert (
        transport._executed_url(DistributionActionType.COMMENT, target, 88)
        == "https://t.me/relationship_channel/321?comment=88"
    )


def test_telethon_transport_keeps_reply_to_for_group_replies() -> None:
    transport = TelethonClientPublishTransport()
    target = TelegramPublishTarget(
        username="relationship_group",
        reply_to_message_id=654,
    )

    assert transport._send_message_thread_kwargs(
        DistributionActionType.REPLY,
        target,
    ) == {"reply_to": 654}
    assert (
        transport._executed_url(DistributionActionType.REPLY, target, 99)
        == "https://t.me/relationship_group/99"
    )


def _post(message_id: int, album: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=message_id, grouped_id=album)


@pytest.mark.asyncio
async def test_channel_spacing_counts_intervening_posts_instead_of_message_id_distance() -> None:
    service = telegram_types.MessageService(
        id=390,
        peer_id=telegram_types.PeerChannel(123),
        date=datetime.now(UTC),
        action=telegram_types.MessageActionPinMessage(),
    )
    empty = telegram_types.MessageEmpty(id=350, peer_id=None)
    history = [_post(500), service, empty, _post(300), _post(100)]
    client = SimpleNamespace(get_messages=AsyncMock(return_value=history))
    target = TelegramPublishTarget("relationship_channel", 500, previous_channel_post_id=100)
    transport = TelethonClientPublishTransport()

    with pytest.raises(TelegramClientPublishTransportError, match="^CHANNEL_POST_GAP$"):
        await transport._require_latest_reply_target(client, object(), DistributionActionType.COMMENT, target)

    history.insert(4, _post(280))
    await transport._require_latest_reply_target(client, object(), DistributionActionType.COMMENT, target)
    assert client.get_messages.await_count == 2


@pytest.mark.asyncio
async def test_channel_spacing_counts_an_album_once_and_excludes_target_and_previous_albums() -> None:
    history = [
        _post(500, album=3),
        _post(490, album=3),
        _post(400, album=2),
        _post(390, album=2),
        _post(140, album=1),
        _post(100, album=1),
    ]
    client = SimpleNamespace(get_messages=AsyncMock(return_value=history))
    target = TelegramPublishTarget("relationship_channel", 500, previous_channel_post_id=100)
    transport = TelethonClientPublishTransport()

    with pytest.raises(TelegramClientPublishTransportError, match="^CHANNEL_POST_GAP$"):
        await transport._require_latest_reply_target(client, object(), DistributionActionType.COMMENT, target)

    history.insert(4, _post(250))
    await transport._require_latest_reply_target(client, object(), DistributionActionType.COMMENT, target)


@pytest.mark.asyncio
async def test_channel_spacing_fails_closed_when_history_cannot_be_read() -> None:
    client = SimpleNamespace(get_messages=AsyncMock(side_effect=RuntimeError("provider read failed")))
    target = TelegramPublishTarget("relationship_channel", 500, previous_channel_post_id=100)
    transport = TelethonClientPublishTransport()

    with pytest.raises(TelegramClientPublishTransportError, match="^CHANNEL_POST_GAP_CHECK_FAILED$"):
        await transport._require_latest_reply_target(client, object(), DistributionActionType.COMMENT, target)

    client.get_messages.side_effect = None
    client.get_messages.return_value = [_post(501), _post(500), _post(400), _post(300), _post(100)]
    with pytest.raises(TelegramClientPublishTransportError, match="^TARGET_NO_LONGER_LATEST$"):
        await transport._require_latest_reply_target(client, object(), DistributionActionType.COMMENT, target)


@pytest.mark.parametrize("action_type, previous_channel_post_id", [
    (DistributionActionType.COMMENT, None),
    (DistributionActionType.REPLY, 100),
])
@pytest.mark.asyncio
async def test_first_channel_comment_and_group_reply_only_check_the_latest_message(
    action_type: DistributionActionType, previous_channel_post_id: int | None,
) -> None:
    entity = SimpleNamespace(id=123, megagroup=True)
    message = SimpleNamespace(
        id=500, peer_id=telegram_types.PeerChannel(123), out=False,
        message="Question?", date=datetime.now(UTC),
    )
    client = SimpleNamespace(get_messages=AsyncMock(return_value=[message]))
    target = TelegramPublishTarget(
        "relationship_channel", 500, previous_channel_post_id, expected_source_community_id=123,
        expected_reply_text_sha256=content_fingerprint(message.message),
    )

    await TelethonClientPublishTransport()._require_latest_reply_target(client, entity, action_type, target)

    client.get_messages.assert_awaited_once_with(entity, limit=1)


@pytest.mark.asyncio
async def test_channel_post_spacing_precedes_send_and_receipt_separates_channel_from_discussion(
    monkeypatch,
) -> None:
    class Channel:
        id = 123

    history = [_post(500), _post(300), _post(100)]
    client = SimpleNamespace(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        is_user_authorized=AsyncMock(return_value=True),
        get_entity=AsyncMock(return_value=Channel()),
        get_messages=AsyncMock(return_value=history),
        send_message=AsyncMock(
            return_value=SimpleNamespace(
                id=600, date=datetime.now(UTC), peer_id=telegram_types.PeerChannel(456),
            )
        ),
    )
    monkeypatch.setattr(telegram_types, "Channel", Channel)
    transport = TelethonClientPublishTransport()
    monkeypatch.setattr(transport, "_client", lambda _session: client)
    target = TelegramPublishTarget("relationship_channel", 500, previous_channel_post_id=100)
    request = {
        "session": "unused",
        "target": target,
        "action_type": DistributionActionType.COMMENT,
        "text": "prepared message",
    }

    with pytest.raises(TelegramClientPublishTransportError, match="^CHANNEL_POST_GAP$"):
        await transport.publish(**request)
    client.send_message.assert_not_awaited()

    history.insert(2, _post(200))
    result = await transport.publish(**request)

    client.send_message.assert_awaited_once_with(
        client.get_entity.return_value, "prepared message", comment_to=500,
    )
    assert result.source_community_id == 123
    assert result.peer_id == 456
