from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.audience_intelligence import AudienceIntelligenceEngine
from app.distribution_types import DistributionPlatform, OpportunityKind
from app.platform_discovery import TelegramDiscoveryAdapter
from app.search import DiscoveryQuery, SearchHit, SearchProvider, SourceClass
from app.telegram_research import (
    SAVED_TELEGRAM_POST_MAX_CHARS,
    PartialTelegramSnapshots,
    SurfaceAvailability,
    TelegramCommunitySnapshot,
    TelegramRecentContext,
    TelegramResearchConnector,
    TelegramResearchUnavailableError,
    TelegramSurfaceKind,
    TelethonTelegramResearchTransport,
)


class FakeTelegramResearchTransport:
    def __init__(self, snapshots: list[TelegramCommunitySnapshot]) -> None:
        self.snapshots = snapshots
        self.calls: list[dict] = []

    async def discover_public(
        self,
        query: str,
        known_handles: list[str],
        *,
        result_limit: int,
        recent_message_limit: int,
    ) -> list[TelegramCommunitySnapshot]:
        self.calls.append(
            {
                "query": query,
                "known_handles": known_handles,
                "result_limit": result_limit,
                "recent_message_limit": recent_message_limit,
            }
        )
        return list(self.snapshots)


class FailingTelegramResearchTransport:
    async def discover_public(
        self,
        query: str,
        known_handles: list[str],
        *,
        result_limit: int,
        recent_message_limit: int,
    ) -> list[TelegramCommunitySnapshot]:
        del query, known_handles, result_limit, recent_message_limit
        raise TelegramResearchUnavailableError("native Telegram session unavailable")


class EmptySearchProvider(SearchProvider):
    async def search(
        self,
        discovery_query: DiscoveryQuery,
        limit: int = 5,
    ) -> list[SearchHit]:
        del discovery_query, limit
        return []


class DuplicateTelegramWebProvider(SearchProvider):
    async def search(
        self,
        discovery_query: DiscoveryQuery,
        limit: int = 5,
    ) -> list[SearchHit]:
        if "site:t.me" not in discovery_query.query:
            return []
        return [
            SearchHit(
                title="Founders discussing bookkeeping automation",
                url="https://t.me/founder_books",
                snippet="Founders ask for bookkeeping automation and accounting help.",
                query=discovery_query.query,
                source_class=SourceClass.COMMUNITY,
            ),
            SearchHit(
                title="Same public community",
                url="https://t.me/s/founder_books/15",
                snippet="More bookkeeping questions from founders.",
                query=discovery_query.query,
                source_class=SourceClass.COMMUNITY,
            ),
        ][:limit]


def _snapshot(
    *,
    entity_id: int = 1001,
    username: str = "founder_books",
    checked_at: datetime | None = None,
    activity_at: datetime | None = None,
) -> TelegramCommunitySnapshot:
    checked = checked_at or datetime(2026, 9, 8, 8, 0, tzinfo=UTC)
    activity = activity_at or datetime(2026, 9, 8, 7, 55, tzinfo=UTC)
    return TelegramCommunitySnapshot(
        entity_id=entity_id,
        username=username,
        title="Founder Bookkeeping",
        kind=TelegramSurfaceKind.GROUP,
        url=f"https://t.me/{username}",
        about="Community for founders comparing bookkeeping and accounting tools.",
        member_count=4200,
        source_checked_at=checked,
        last_activity_at=activity,
        comment_surface=SurfaceAvailability.UNKNOWN,
        reply_surface=SurfaceAvailability.AVAILABLE,
        standalone_post_surface=SurfaceAvailability.AVAILABLE,
        action_target_url=f"https://t.me/{username}/77",
        recent_context=(
            TelegramRecentContext(
                message_id=77,
                text="Which bookkeeping automation works for a solo founder?",
                published_at=activity,
                url=f"https://t.me/{username}/77",
                matched_terms=("bookkeeping", "founder"),
            ),
        ),
    )


def _product_and_icp() -> tuple[SimpleNamespace, SimpleNamespace]:
    product = SimpleNamespace(market="US", language="English")
    icp = SimpleNamespace(
        id=uuid4(),
        title="Solo founders",
        description="Founders running small internet businesses",
        pain="bookkeeping takes too much time",
        trigger="looking for accounting automation",
        alternatives=["spreadsheet", "accountant"],
    )
    return product, icp


def test_telegram_normalizer_rejects_encoded_private_invite_links() -> None:
    adapter = TelegramDiscoveryAdapter(use_default_research_connector=False)

    assert adapter._normalize(
        "https://t.me/+1lCgcudwvk9iODMy",
        OpportunityKind.CHANNEL,
    ) is None
    assert adapter._normalize(
        "https://t.me/%2B1lCgcudwvk9iODMy",
        OpportunityKind.CHANNEL,
    ) is None
    assert adapter._normalize(
        "https://t.me/founder_books",
        OpportunityKind.CHANNEL,
    ) == (
        "channel:founder_books",
        "https://t.me/founder_books",
        "founder_books",
    )


@pytest.mark.asyncio
async def test_connector_deduplicates_entity_and_keeps_freshest_snapshot() -> None:
    older = _snapshot(activity_at=datetime(2026, 9, 7, 8, 0, tzinfo=UTC))
    fresher = _snapshot(activity_at=datetime(2026, 9, 8, 8, 0, tzinfo=UTC))
    transport = FakeTelegramResearchTransport([older, fresher])
    connector = TelegramResearchConnector(
        transport,
        result_limit=5,
        known_handle_limit=2,
        recent_message_limit=3,
    )

    result = await connector.discover(
        query="  solo   founders bookkeeping  ",
        known_handles=["@Founder_Books", "founder_books", "other", "ignored"],
    )

    assert result == [fresher]
    assert transport.calls == [
        {
            "query": "solo founders bookkeeping",
            "known_handles": ["founder_books", "other"],
            "result_limit": 5,
            "recent_message_limit": 3,
        }
    ]


@pytest.mark.asyncio
async def test_search_filters_known_public_entities_before_spending_the_peer_inspection_limit(monkeypatch):
    import telethon
    from telethon.errors import ChannelPrivateError
    from telethon.tl.functions.contacts import SearchRequest
    from telethon.tl.types import Channel, ChatPhotoEmpty

    entities = [
        Channel(id=i, title=f"Peer {i}", photo=ChatPhotoEmpty(), date=datetime.now(UTC), username=f"group{i}")
        for i in range(1, 16)
    ]
    search_limits, inspected = [], []
    failed_ids = set()

    class Client:
        async def connect(self): pass
        async def disconnect(self): pass
        async def is_user_authorized(self): return True

        async def __call__(self, request):
            if isinstance(request, SearchRequest):
                search_limits.append(request.limit)
                return SimpleNamespace(chats=entities[:request.limit])
            return SimpleNamespace()

        async def get_input_entity(self, entity):
            inspected.append(entity.id)
            if entity.id in failed_ids:
                raise ChannelPrivateError(request=None)
            return entity

        async def get_messages(self, entity, *, limit):
            return []

    monkeypatch.setattr(telethon, "TelegramClient", lambda *args: Client())
    monkeypatch.setattr(telethon.sessions, "StringSession", lambda value: None)
    transport = TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")
    monkeypatch.setattr(transport, "_snapshot", lambda entity, *args, **kwargs: entity)
    snapshots = await transport.discover_public(
        "group", [], result_limit=5, recent_message_limit=1,
        excluded_handles={f"group{i}" for i in range(1, 6)},
    )
    assert search_limits == [10]
    assert [row.id for row in snapshots] == inspected == [6, 7, 8, 9, 10]
    failed_ids.update({1, 2})
    partial = await transport.discover_public("group", [], result_limit=3, recent_message_limit=1)
    assert isinstance(partial, PartialTelegramSnapshots)
    assert [row.id for row in partial] == [3]
    failed_ids.clear()
    failed_ids.add(2)
    partial = await transport.discover_public("group", [], result_limit=3, recent_message_limit=1)
    assert isinstance(partial, PartialTelegramSnapshots)
    assert [row.id for row in partial] == [1, 3]
    failed_ids.update({1, 2})
    with pytest.raises(TelegramResearchUnavailableError, match="could not be inspected"):
        await transport.discover_public("group", [], result_limit=2, recent_message_limit=1)


@pytest.mark.asyncio
async def test_active_additional_username_works_in_search_and_direct_inspection(monkeypatch):
    import telethon
    from telethon.tl.functions.contacts import SearchRequest
    from telethon.tl.types import Channel, ChatPhotoEmpty, Username

    entity = Channel(
        id=72, title="Local history", date=datetime.now(UTC), photo=ChatPhotoEmpty(),
        megagroup=True, usernames=[Username("closedname"), Username("historyclub", active=True)],
    )

    class Client:
        async def connect(self): pass
        async def disconnect(self): pass
        async def is_user_authorized(self): return True

        async def get_entity(self, handle):
            assert handle == "@historyclub"
            return entity

        async def get_input_entity(self, peer):
            return peer

        async def get_messages(self, peer, *, limit):
            return []

        async def __call__(self, request):
            if isinstance(request, SearchRequest):
                return SimpleNamespace(chats=[entity])
            return SimpleNamespace()

    monkeypatch.setattr(telethon, "TelegramClient", lambda *args: Client())
    monkeypatch.setattr(telethon.sessions, "StringSession", lambda value: None)
    transport = TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")
    snapshots = await transport.discover_public("history", [], result_limit=5, recent_message_limit=1)
    inspected = await transport.inspect_known(["historyclub"], recent_message_limit=1)
    assert [(row.entity_id, row.username) for row in snapshots] == [(72, "historyclub")]
    assert inspected[0].status == "VERIFIED"
    assert inspected[0].snapshot.url == "https://t.me/historyclub"
    assert await transport.discover_public(
        "history", [], result_limit=5, recent_message_limit=1, excluded_handles={"historyclub"},
    ) == []


@pytest.mark.asyncio
async def test_native_telegram_can_create_community_opportunity_without_web_hit() -> None:
    transport = FakeTelegramResearchTransport([_snapshot()])
    connector = TelegramResearchConnector(transport)
    adapter = TelegramDiscoveryAdapter(
        research_connector=connector,
        use_default_research_connector=False,
    )
    engine = AudienceIntelligenceEngine(EmptySearchProvider(), adapters=[adapter])
    product, icp = _product_and_icp()

    opportunities = await engine.discover(product, [icp])

    assert len(opportunities) == 1
    opportunity = opportunities[0]
    assert opportunity.platform == DistributionPlatform.TELEGRAM
    assert opportunity.kind == OpportunityKind.GROUP
    assert opportunity.canonical_key == "telegram:1001"
    assert str(opportunity.url).rstrip("/") == "https://t.me/founder_books"
    assert opportunity.metadata["native_research_status"] == "VERIFIED"
    assert opportunity.metadata["telegram_entity_id"] == 1001
    assert opportunity.metadata["member_count"] == 4200
    assert opportunity.metadata["action_target_url"] == "https://t.me/founder_books/77"
    assert opportunity.metadata["action_target_specific"] is True
    assert opportunity.metadata["surface_capabilities"] == {
        "comment": "UNKNOWN",
        "reply": "AVAILABLE",
        "standalone_post": "AVAILABLE",
        "publisher_permission_verified": False,
    }
    native_evidence = next(
        item
        for item in opportunity.evidence
        if item.get("source_metadata", {}).get("evidence_type") == "telegram_native"
    )
    assert native_evidence["source_metadata"]["last_activity_at"].startswith("2026-09-08")


@pytest.mark.asyncio
async def test_native_enrichment_deduplicates_web_channel_group_guesses_by_entity() -> None:
    connector = TelegramResearchConnector(FakeTelegramResearchTransport([_snapshot()]))
    adapter = TelegramDiscoveryAdapter(
        research_connector=connector,
        use_default_research_connector=False,
    )
    engine = AudienceIntelligenceEngine(DuplicateTelegramWebProvider(), adapters=[adapter])
    product, icp = _product_and_icp()

    opportunities = await engine.discover(product, [icp])

    matching = [item for item in opportunities if item.canonical_key == "telegram:1001"]
    assert len(matching) == 1
    assert matching[0].kind == OpportunityKind.GROUP
    assert matching[0].metadata["surface_kind"] == "GROUP"
    assert matching[0].metadata["native_research_status"] == "VERIFIED"


@pytest.mark.asyncio
async def test_native_failure_keeps_public_web_evidence_but_never_claims_native_verification() -> None:
    connector = TelegramResearchConnector(FailingTelegramResearchTransport())
    adapter = TelegramDiscoveryAdapter(
        research_connector=connector,
        use_default_research_connector=False,
    )
    engine = AudienceIntelligenceEngine(DuplicateTelegramWebProvider(), adapters=[adapter])
    product, icp = _product_and_icp()

    opportunities = await engine.discover(product, [icp])

    assert opportunities
    assert all(item.metadata["native_research_status"] == "NOT_CHECKED" for item in opportunities)
    assert any("native_enrichment" in item.message for item in engine.last_failures)


def test_snapshot_freshness_is_source_timestamp_not_an_invented_activity_signal() -> None:
    activity = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    snapshot = _snapshot(
        checked_at=activity + timedelta(days=7),
        activity_at=activity,
    )

    assert snapshot.source_checked_at > snapshot.last_activity_at
    assert snapshot.recent_context[0].published_at == activity


def test_telegram_native_snapshot_preserves_full_text_and_truncation_signal() -> None:
    """A 1200-character clipping bug used to drop prices/late event rules."""
    msg_text = (
        "Halloween, program details. " + "Read the venue announcement. " * 75
        + "Взнос 4311 рублей. До встречи!"
    )
    transport = TelethonTelegramResearchTransport(
        api_id=1, api_hash="mock-hash", session_string="mock-session"
    )
    entity = SimpleNamespace(
        id=101, username="testasfera", megagroup=False,
        broadcast=True, title="A Sfera",
    )
    full = SimpleNamespace(
        full_chat=SimpleNamespace(linked_chat_id=123, about="", participants_count=55)
    )
    message = SimpleNamespace(
        id=2117, message=msg_text, date=datetime(2026, 10, 24, tzinfo=UTC)
    )
    snapshot = transport._snapshot(entity, full, [message], query="")
    latest = snapshot.recent_context[0]
    assert latest.text == msg_text
    assert latest.source_text_chars == len(msg_text)
    assert latest.text_truncated is False
    assert "Взнос 4311" in latest.text

    long_text = "x" * (SAVED_TELEGRAM_POST_MAX_CHARS + 37)
    oversized = transport._snapshot(
        entity, full,
        [SimpleNamespace(id=2118, message=long_text, date=message.date)],
        query="",
    ).recent_context[0]
    assert len(oversized.text) == SAVED_TELEGRAM_POST_MAX_CHARS
    assert oversized.source_text_chars == len(long_text)
    assert oversized.text_truncated is True


@pytest.mark.asyncio
async def test_last_photo_of_latest_album_reads_only_its_own_caption():
    """A Play.Hard-style multi-photo publication has one logical post."""
    checked = datetime.now(UTC) - timedelta(minutes=5)
    media = SimpleNamespace(kind="photo")
    newest = SimpleNamespace(
        id=406, grouped_id=99188, message="", media=media, date=checked
    )
    second = SimpleNamespace(
        id=405, grouped_id=99188, message="", media=media, date=checked
    )
    caption = SimpleNamespace(
        id=404, grouped_id=99188,
        message=(
            "BDSM-connect+ снова превзошёл все ожидания! "
            "Прошедший Connect+ собрал под 40 человек. "
            "Участники обсуждали и знакомились."
        ),
        media=media, date=checked,
    )
    unrelated = SimpleNamespace(
        id=403, grouped_id=None,
        message="Older unrelated post: not part of this album.",
        date=checked - timedelta(days=1), media=None,
    )

    class RecordingClient:
        def __init__(self):
            self.calls = []

        async def get_messages(self, peer, **kwargs):
            self.calls.append((peer, kwargs))
            return [second, caption, unrelated]

    transport = TelethonTelegramResearchTransport(
        api_id=1, api_hash="fake", session_string="fake"
    )
    client = RecordingClient()
    siblings = await transport._latest_album_companions(
        client, "peer", [newest], latest_only=True
    )
    assert [item.id for item in siblings] == [405, 404]
    assert client.calls == [
        ("peer", {"limit": 9, "offset_id": 406})
    ]
    entity = SimpleNamespace(
        id=1003, username="play_hard_community", title="Play.Hard",
        broadcast=True, megagroup=False,
    )
    full = SimpleNamespace(
        full_chat=SimpleNamespace(
            about="Adult event community", linked_chat_id=888,
            participants_count=3014,
        )
    )
    snapshot = transport._snapshot(
        entity, full, [newest], query="Connect",
        album_companions=siblings,
    )
    assert len(snapshot.recent_context) == 1
    last = snapshot.recent_context[0]
    assert last.message_id == 406
    assert last.url == "https://t.me/play_hard_community/406"
    assert "собрал под 40 человек" in last.text
    assert "Older unrelated" not in last.text
    assert last.source_text_chars == len(caption.message)
    assert last.media_present is True
    assert last.album_group_id == 99188
    assert last.album_caption_source_id == 404
    assert last.album_members_inspected == 3
    assert snapshot.action_target_url == "https://t.me/play_hard_community/406"


@pytest.mark.asyncio
async def test_no_extra_reads_for_normal_latest_post_or_unqualified_sample():
    transport = TelethonTelegramResearchTransport(
        api_id=1, api_hash="fake", session_string="fake"
    )

    class NoReadClient:
        async def get_messages(self, *_args, **_kwargs):
            raise AssertionError("Only the latest album merits the extra read")

    no_read = NoReadClient()
    for newest, latest_only in [
        (SimpleNamespace(id=500, grouped_id=None), True),
        (SimpleNamespace(id=501, grouped_id=44), False),
    ]:
        assert await transport._latest_album_companions(
            no_read, "peer", [newest], latest_only=latest_only,
        ) == []


def test_album_caption_cannot_be_inferred_from_different_group_or_old_post():
    transport = TelethonTelegramResearchTransport(
        api_id=1, api_hash="fake", session_string="fake"
    )
    now = datetime(2026, 10, 22, tzinfo=UTC)
    newest = SimpleNamespace(
        id=406, grouped_id=888, message="", media=object(), date=now
    )
    unrelated = SimpleNamespace(
        id=405, grouped_id=999, message="Wrong album caption",
        date=now, media=object(),
    )
    stale_same_group = SimpleNamespace(
        id=404, grouped_id=888, message="Caption from last year",
        date=now - timedelta(days=400), media=object(),
    )
    entity = SimpleNamespace(
        id=101, username="play_hard_community", megagroup=False,
        broadcast=True, title="Play.Hard",
    )
    full = SimpleNamespace(full_chat=SimpleNamespace(linked_chat_id=12))
    snapshot = transport._snapshot(
        entity, full, [newest], query="",
        album_companions=[unrelated, stale_same_group],
    )
    latest = snapshot.recent_context[0]
    assert latest.text == ""
    assert latest.album_caption_source_id is None
    assert latest.album_members_inspected == 1
