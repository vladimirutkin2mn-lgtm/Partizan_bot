"""Follow the native origin of a repost using only the entities Telegram already returned."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from telethon import utils
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    MessageEntityTextUrl,
    MessageFwdHeader,
    PeerChannel,
    PeerUser,
    User,
    Username,
)

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_linked_community_leads import scan_linked_communities
from app.telegram_public_post_links import message_references
from app.telegram_research import TelegramResearchConnector, TelethonTelegramResearchTransport


def channel(name="Book_Reviews", **options):
    fields = dict(id=34, title="Reviews", broadcast=True, username=name)
    return Channel(date=datetime.now(UTC), photo=ChatPhotoEmpty(), **{**fields, **options})


def repost(origin, *, sender=None, post=7, imported=False):
    now = datetime.now(UTC)
    header = MessageFwdHeader(
        date=now, from_id=sender or PeerChannel(34), channel_post=post, imported=imported,
    )
    message = Message(id=15, peer_id=PeerChannel(47), date=now, fwd_from=header, message="Books @a_reader")
    # Use the real Forward wrapper, with no connected client or entity resolution methods.
    entities = {} if origin is None else {utils.get_peer_id(header.from_id): origin}
    message._finish_init(SimpleNamespace(_self_id=99, _mb_entity_cache={}), entities, None)
    return message


def test_native_forward_stages_only_an_unverified_public_address_after_source_qualification():
    store, product = MemoryRuntimeStateStore(), uuid4()
    reader = TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        store=store, research_connector=TelegramResearchConnector(reader),
    )
    registry = TelegramCommunityRegistry(store)
    source = channel("book_club", id=47)
    original = channel(None, usernames=[
        Username("hidden_name", active=False), Username("Book_Reviews", active=True),
    ])
    message = repost(original)
    assert message.forward.chat is original
    snapshot = reader._snapshot(source, None, [message], query="books")
    request = SimpleNamespace(discovery_query=SimpleNamespace(query="books"))
    metadata = adapter._native_metadata(request, snapshot)
    for decision in ("UNKNOWN", "CONFIRMED"):
        registry.upsert(
            product_id=product, canonical_key="telegram:47:community", kind="CHANNEL", title=source.title,
            url=snapshot.url, metadata={**metadata, "audience_decision": decision},
        )
        scan = scan_linked_communities(store, product)
        assert scan.handles == (("book_reviews",) if decision == "CONFIRMED" else ())
    assert not scan_linked_communities(store, product).handles
    assert not scan_linked_communities(store, uuid4()).handles
    assert metadata["recent_context"][0]["linked_community_urls"] == ["https://t.me/book_reviews"]
    assert not metadata["recent_context"][0]["linked_post_urls"]
    lead, = [registry.hydrate_metadata(row) for row in registry.list_for_product(product)
             if row["metadata"]["handle"] == "book_reviews"]
    assert lead["actionability"] == "RESEARCH_ONLY"
    assert lead["audience_decision"] == "UNKNOWN" and lead["native_research_status"] == "NOT_CHECKED"
    assert not lead["publisher_permission_verified"] and not lead["action_target_url"]
    assert not lead.get("telegram_entity_id")


@pytest.mark.parametrize("message", [
    repost(None), repost(channel(None)), repost(channel("joinchat")), repost(channel("ad_bot")),
    repost(channel(id=99)), repost(channel(broadcast=False, megagroup=True)), repost(channel(forum=True)),
    repost(channel(noforwards=True)), repost(channel(scam=True)), repost(channel(restricted=True)),
    repost(channel("bad/path")), repost(channel(), post=None),
    repost(channel(), imported=True), repost(User(id=34, username="a_reader"), sender=PeerUser(34)),
    repost(channel(None, usernames=[Username("old_name", active=False)])),
    repost(channel(id=47), sender=PeerChannel(47)),
])
def test_never_guess_a_forward_address_from_partial_private_or_non_channel_evidence(message):
    assert message_references(message, own_handle="book_club") == ((), (), {})


def test_forward_shares_public_link_cap_and_deduplication_without_replacing_existing_links():
    message = repost(channel())
    assert message_references(message, own_handle="book_club") == ((), ("https://t.me/book_reviews",), {})
    message.entities = [MessageEntityTextUrl(offset=0, length=5, url="https://t.me/book_reviews")]
    assert message_references(message, own_handle="book_club")[2] == {"duplicate": 1}
    message.entities[0].url = "https://t.me/older_link"
    assert message_references(message, own_handle="book_club", max_refs=1) == (
        (), ("https://t.me/older_link",), {"deferred": 1},
    )
