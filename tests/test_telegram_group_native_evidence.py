"""Bounded public group observations before writing access has been established."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import telethon
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.contacts import SearchRequest
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    MessageActionChatAddUser,
    MessageService,
    PeerChannel,
    PeerUser,
)

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_research import (
    TelegramFloodWaitError,
    TelegramResearchConnector,
    TelethonTelegramResearchTransport,
)


@pytest.mark.asyncio
async def test_native_group_evidence_survives_join_required_and_refresh_without_writes(monkeypatch):
    now = datetime.now(UTC)
    old = datetime(2023, 8, 12, tzinfo=UTC)
    entity = Channel(
        id=72, title="Public books", date=old, photo=ChatPhotoEmpty(), username="booksclub",
        megagroup=True, left=True, join_to_send=True, participants_count=200,
    )
    discussion = PeerChannel(entity.id)
    sample = "Що ви зараз читаєте і як вам ця книжка?"
    calls = []

    class Client:
        async def connect(self): pass
        async def disconnect(self): pass
        async def is_user_authorized(self): return True

        async def get_entity(self, handle):
            assert handle == "@booksclub"
            return entity

        async def get_input_entity(self, peer):
            assert peer is entity
            return peer

        async def __call__(self, request):
            if isinstance(request, SearchRequest):
                return SimpleNamespace(chats=[entity])
            assert isinstance(request, GetFullChannelRequest)
            return SimpleNamespace(
                full_chat=SimpleNamespace(id=72),
                chats=[
                    SimpleNamespace(id=95, participants_count=800),
                    SimpleNamespace(id=72, participants_count=5),
                ],
            )

        async def get_messages(self, peer, *, limit, offset_id=0):
            assert peer is entity
            calls.append((limit, offset_id))
            history = [
                MessageService(id=14, peer_id=discussion, date=now, action=MessageActionChatAddUser([123])),
                Message(id=13, peer_id=discussion, date=now, message="Our own message", out=True),
                Message(id=12, peer_id=PeerChannel(95), date=now, message="Another chat"),
                Message(id=11, peer_id=discussion, date=old, message=sample, from_id=PeerUser(9911)),
            ]
            if offset_id:
                # A new member may see nothing except their own entry and the join event.
                return history[1:2]
            return history[:limit]

    monkeypatch.setattr(telethon, "TelegramClient", lambda *args: Client())
    monkeypatch.setattr(telethon.sessions, "StringSession", lambda _: None)
    connector = TelegramResearchConnector(
        TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")
    )
    (found,) = await connector.discover(query="books club")
    (refreshed,) = await connector.inspect_known(["booksclub"])
    (latest,) = await connector.inspect_latest_known(["booksclub"])
    assert calls == [(4, 0), (4, 0), (1, 0), (3, 14)]
    assert refreshed.status == latest.status == "VERIFIED"
    assert not latest.snapshot.recent_context and latest.snapshot.last_activity_at is None
    assert latest.snapshot.group_event_only_id == 14

    store, product_id = MemoryRuntimeStateStore(), uuid4()
    registry = TelegramCommunityRegistry(store)
    adapter = CommunityFirstTelegramDiscoveryAdapter(store=store, research_connector=connector)
    request = SimpleNamespace(discovery_query=SimpleNamespace(query="books club"))
    for observation in (found, refreshed.snapshot):
        metadata = adapter._native_metadata(request, observation)
        metadata["group_language_evidence"] = {"language": "uk"}
        adapter._mark_publisher_blocked(metadata, "JOIN_REQUIRED")
        row = registry.upsert(
            product_id=product_id, canonical_key="telegram:72:community",
            title=entity.title, url=observation.url, kind="GROUP", metadata=metadata,
        )
        saved = registry.hydrate_metadata(row)
        assert saved["action_target_url"] is None
        assert saved["group_evidence_version"] == row["native_snapshot"]["group_evidence_version"] == 1
        assert saved["group_language_evidence"] == row["native_snapshot"]["group_language_evidence"]
        assert saved["member_count"] == 5 and saved["last_activity_at"] == old.isoformat()
        (message,) = saved["recent_context"]
        assert message["text"] == sample and message["published_at"] == old.isoformat()
        assert message["url"] == "https://t.me/booksclub/11"
        assert "from_id" not in message and "sender_id" not in message

    # Never mix evidence from different observations. Missing data stays unknown.
    newer = adapter._native_metadata(request, latest.snapshot)
    newer.pop("group_evidence_version")
    newer.pop("group_language_evidence", None)
    newer["member_count"] = None
    replacement = registry.upsert(
        product_id=product_id, canonical_key="telegram:72:community", title=entity.title,
        url=latest.snapshot.url, kind="GROUP", metadata=newer,
    )
    updated = registry.hydrate_metadata(replacement)
    assert "group_evidence_version" not in updated and "group_language_evidence" not in updated
    assert updated["member_count"] is None and updated["last_activity_at"] is None
    assert updated["recent_context"] == []


@pytest.mark.parametrize("case", [
    "join", "outgoing", "real_post", "channel", "all_events", "foreign", "reordered", "flood", "own_album",
])
async def test_latest_read_never_promotes_an_older_topic_or_unverified_history(monkeypatch, case):
    from unittest.mock import AsyncMock

    now = datetime.now(UTC)
    entity = Channel(
        id=72, title="Books", date=now, photo=ChatPhotoEmpty(), username="booksclub",
        megagroup=case != "channel", broadcast=case == "channel",
    )
    peer = PeerChannel(entity.id)
    notice = MessageService(id=20, peer_id=peer, date=now, action=MessageActionChatAddUser([123]))
    if case == "outgoing":
        notice = Message(id=20, peer_id=peer, date=now, message="My message", out=True)
    elif case == "own_album":
        notice = Message(id=20, peer_id=peer, date=now, message="", out=True, grouped_id=789)
    previous = now - timedelta(days=5)
    text = "https://example.org" if case == "real_post" else "Anyone here read this book?"
    reply = Message(id=18, peer_id=peer, date=previous, message=text)
    older = Message(id=17, peer_id=peer, date=previous, message="Obsolete question?")
    own = Message(id=19, peer_id=peer, date=now, message="Our message", out=True)
    calls = []

    async def history(group, *, limit, offset_id=0):
        assert group is entity
        calls.append((limit, offset_id))
        if not offset_id:
            return [reply if case == "real_post" else notice]
        if case == "flood":
            raise FloodWaitError(request=None, capture=123)
        if case == "own_album":
            return []
        if case == "foreign":
            reply.peer_id = PeerChannel(99)
        if case == "reordered":
            reply.id = 21
        if case == "all_events":
            return [MessageService(id=i, peer_id=peer, date=now, action=notice.action) for i in (19, 18, 17)]
        return [own, reply, older]

    client = AsyncMock(return_value=SimpleNamespace(full_chat=SimpleNamespace(id=72, participants_count=24)))
    client.is_user_authorized.return_value = True
    client.get_entity.return_value = client.get_input_entity.return_value = entity
    client.get_messages.side_effect = history
    monkeypatch.setattr(telethon, "TelegramClient", lambda *args: client)
    monkeypatch.setattr(telethon.sessions, "StringSession", lambda _: None)
    connector = TelegramResearchConnector(
        TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")
    )
    if case == "flood":
        with pytest.raises(TelegramFloodWaitError) as error:
            await connector.inspect_latest_known(["booksclub"])
        assert error.value.seconds == 123
        client.disconnect.assert_awaited_once()
        return
    result, = await connector.inspect_latest_known(["booksclub"])
    assert calls == ([(1, 0)] if case in {"real_post", "channel"} else [(1, 0), (3, 20)])
    if case in {"foreign", "reordered"}:
        assert result.status == "RETRYABLE_FAILED" and result.snapshot is None
        return
    assert result.status == "VERIFIED"
    if case in {"all_events", "own_album"}:
        assert not result.snapshot.recent_context and result.snapshot.last_activity_at is None
    elif case != "channel":
        latest, = result.snapshot.recent_context
        assert latest.message_id == 18 and latest.text == text
        assert latest.published_at == result.snapshot.last_activity_at == previous


@pytest.mark.parametrize("count,expected", [
    (0, 0), (5, 5), (None, 52), (True, None), (-1, None), ("500", None),
])
def test_group_size_uses_only_a_reported_integer_count(count, expected):
    group = SimpleNamespace(id=32, participants_count=52)
    full = SimpleNamespace(full_chat=SimpleNamespace(participants_count=count))
    assert TelethonTelegramResearchTransport._member_count(group, full) == expected


def test_invalid_group_observations_cannot_establish_recent_activity_or_membership():
    transport = TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")
    entity = SimpleNamespace(id=33, username="booksclub", megagroup=True)
    full = SimpleNamespace(full_chat=SimpleNamespace(id=33))
    future = datetime.now(UTC) + timedelta(days=1)
    observations = [
        SimpleNamespace(id=3, date=future, message="Book club"),
        SimpleNamespace(id=2, date=datetime.now(UTC), message=""),
        SimpleNamespace(id=-1, date=datetime.now(UTC), message="Invalid message"),
    ]
    snapshot = transport._snapshot(entity, full, observations, query="Book")
    assert snapshot.member_count is None and snapshot.last_activity_at is None
    assert snapshot.action_target_url is None
    assert snapshot.recent_context[0].published_at is None
    full.full_chat.id = 99
    with pytest.raises(ValueError, match="identity"):
        transport._snapshot(entity, full, observations, query="Book")
