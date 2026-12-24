"""Offline checks for reusing public peers from a single Telegram response."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
import telethon
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.contacts import SearchRequest
from telethon.tl.types import Channel, ChatPhotoEmpty, Username

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_linked_community_leads import scan_linked_communities
from app.telegram_research import (
    SurfaceAvailability,
    TelegramResearchConnector,
    TelethonTelegramResearchTransport,
)


def peer(key, handle, *, group=False, linked=False):
    return Channel(
        id=key, title=f"Community {key}", date=datetime.now(UTC), photo=ChatPhotoEmpty(),
        username=handle, broadcast=not group, megagroup=group, has_link=linked,
    )


def transport():
    return TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")


@pytest.mark.parametrize(("priority", "expected"), [
    ("CHANNEL", [5, 7, 1]),
    ("GROUP", [2, 4, 1]),
    (None, [1, 2, 4]),
])
async def test_rank_already_returned_public_peers_before_inspection(monkeypatch, priority, expected):
    duplicate = peer(5, "books_reviews", linked=True)
    excluded = peer(3, "books_banned", linked=True)
    excluded.usernames = [Username(username="old_books", active=True)]
    peers = [
        peer(1, "books_news"), peer(2, "books_club", group=True), excluded, peer(4, "books_chat", group=True),
        duplicate, duplicate, peer(6, None, linked=True), peer(7, "books_events", linked=True),
        peer(8, "books_known", linked=True),
    ]
    searches, checked, reads = [], [], []

    class Client:
        async def connect(self): pass
        async def disconnect(self): pass
        async def is_user_authorized(self): return True
        async def get_input_entity(self, entity): return entity

        async def __call__(self, request):
            if isinstance(request, SearchRequest):
                searches.append((request.q, request.limit))
                return SimpleNamespace(chats=peers[:request.limit])
            assert isinstance(request, GetFullChannelRequest)
            checked.append(request.channel.id)
            return SimpleNamespace(full_chat=SimpleNamespace(id=request.channel.id))

        async def get_messages(self, entity, *, limit):
            reads.append((entity.id, limit))
            return []

    monkeypatch.setattr(telethon, "TelegramClient", lambda *args: Client())
    monkeypatch.setattr(telethon.sessions, "StringSession", lambda _: None)
    connector = TelegramResearchConnector(transport(), result_limit=3)
    results = await connector.discover(
        query="books", excluded_entity_ids={8, 9, 10, 11, 12},
        excluded_handles={"old_books"}, search_surface=priority,
    )
    assert searches == [("books", 9)]
    assert checked == expected
    assert reads == [(key, 4) for key in expected]
    assert {item.entity_id for item in results} == set(expected)
    # A search flag alone is never proof of an open discussion or a usable post.
    assert all(item.comment_surface != SurfaceAvailability.AVAILABLE for item in results)
    assert not any(item.action_target_url for item in results)


def test_linked_public_broadcast_is_a_lead_only_after_group_verification():
    store, product = MemoryRuntimeStateStore(), uuid4()
    registry = TelegramCommunityRegistry(store)
    reader = transport()
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        store=store, research_connector=TelegramResearchConnector(reader),
    )
    group = peer(34, "books_chat", group=True)
    broadcast = peer(47, None)
    broadcast.usernames = [Username(username="books_old", active=False),
                           Username(username="Books_Public", active=True)]
    full = SimpleNamespace(
        full_chat=SimpleNamespace(id=34, linked_chat_id=47),
        chats=[group, peer(45, "not_linked"), broadcast],
    )
    request = SimpleNamespace(discovery_query=SimpleNamespace(query="books"))

    def save(decision):
        snapshot = reader._snapshot(group, full, [], query="books")
        metadata = adapter._native_metadata(request, snapshot)
        row = registry.upsert(
            product_id=product, canonical_key="telegram:34:community", kind="GROUP",
            title=group.title, url=snapshot.url, metadata={**metadata, "audience_decision": decision},
        )
        return registry.hydrate_metadata(row)

    assert save("UNKNOWN")["linked_broadcast_handle"] == "books_public"
    assert not scan_linked_communities(store, product).handles
    assert save("CONFIRMED")["linked_broadcast_handle"] == "books_public"
    assert not scan_linked_communities(store, uuid4()).handles
    scan = scan_linked_communities(store, product)
    assert scan.handles == ("books_public",)
    assert scan.diagnostics["found"] == scan.diagnostics["added"] == 1
    assert not scan_linked_communities(store, product).handles
    lead, = [registry.hydrate_metadata(row) for row in registry.list_for_product(product)
             if row["metadata"]["handle"] == "books_public"]
    assert lead["linked_from_source"] == "LINKED_CHANNEL"
    assert lead["native_research_status"] == "NOT_CHECKED"
    assert lead["audience_decision"] == "UNKNOWN"
    assert not lead.get("action_target_url") and not lead.get("publisher_permission_verified")
    full.chats = [group]
    assert save("CONFIRMED")["linked_broadcast_handle"] is None


@pytest.mark.parametrize("other", [
    peer(47, None), peer(48, "wrong_id"), peer(47, "a_group", group=True),
    peer(47, "books_bot"), peer(47, "joinchat"), peer(47, "bad/link"),
    SimpleNamespace(id=47, username="not_a_channel", broadcast=True),
])
def test_no_parent_from_missing_private_or_unrelated_peers(other):
    group = peer(34, "books_chat", group=True)
    full = SimpleNamespace(full_chat=SimpleNamespace(id=34, linked_chat_id=47), chats=[other])
    assert transport()._snapshot(group, full, [], query="books").linked_broadcast_handle is None
