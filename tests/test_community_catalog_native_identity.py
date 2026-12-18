"""Future Telethon observations carry a peer type, never a publishing grant."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import telethon
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.functions.contacts import SearchRequest
from telethon.tl.types import Channel, ChatPhotoEmpty
from test_telegram_writer_v18 import Recorder, case

from app.action_drafting import ActionTargetSelector, DistributionActionComposer
from app.community_catalog_legacy_audit import audit_legacy_coverage
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.community_targets import ACCESS_NAMESPACE
from app.config import get_settings
from app.distribution_types import DistributionActionType, DistributionPlatform, OpportunityKind
from app.platform_discovery import PlatformDiscoveryRequest
from app.runtime_store import MemoryRuntimeStateStore
from app.search import DiscoveryQuery, SourceClass
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_research import TelegramResearchConnector, TelethonTelegramResearchTransport
from app.voice_draft_cache import VoiceDraftCache


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("path", ["search", "resolved_handle", "latest"])
async def test_future_observations_keep_the_native_type_in_the_same_snapshot(monkeypatch, group, path):
    entity = Channel(
        id=42, date=datetime.now(UTC), title="Synthetic history", photo=ChatPhotoEmpty(),
        username="historyclub", megagroup=group, broadcast=not group,
    )
    calls = []

    class Client:
        async def connect(self): pass
        async def disconnect(self): pass
        async def is_user_authorized(self): return True

        async def get_entity(self, handle):
            assert handle == "@historyclub"
            calls.append("resolve")
            return entity

        async def get_input_entity(self, source):
            assert source is entity
            return entity

        async def get_messages(self, source, *, limit):
            assert source is entity and limit == 1
            calls.append("messages")
            return [SimpleNamespace(id=71, message="The latest post", date=datetime.now(UTC))]

        async def __call__(self, request):
            if isinstance(request, SearchRequest):
                calls.append("search")
                return SimpleNamespace(chats=[entity] if path == "search" else [])
            assert isinstance(request, GetFullChannelRequest)
            calls.append("full")
            return SimpleNamespace()

    monkeypatch.setattr(telethon, "TelegramClient", lambda *args: Client())
    monkeypatch.setattr(telethon.sessions, "StringSession", lambda value: None)
    transport = TelethonTelegramResearchTransport(api_id=1, api_hash="fixture", session_string="fixture")
    connector = TelegramResearchConnector(transport, recent_message_limit=1)
    if path == "latest":
        [inspection] = await connector.inspect_latest_known(["historyclub"])
        assert inspection.status == "VERIFIED"
        snapshot = inspection.snapshot
    else:
        handles = ["historyclub"] if path == "resolved_handle" else []
        [snapshot] = await connector.discover(query="history", known_handles=handles)
    expected = {"search": ["search"], "resolved_handle": ["search", "resolve"], "latest": ["resolve"]}
    assert calls == [*expected[path], "full", "messages"]
    assert snapshot.telegram_peer_type == "CHANNEL"

    store = MemoryRuntimeStateStore()
    project, product = uuid4(), uuid4()
    store.put("customer_acquisition_projects", str(project), {"id": str(project), "product_id": str(product)})
    adapter = CommunityFirstTelegramDiscoveryAdapter(research_connector=connector, store=store)
    adapter._product_id = product
    request = PlatformDiscoveryRequest(
        DistributionPlatform.TELEGRAM, OpportunityKind.CHANNEL,
        DiscoveryQuery(SourceClass.COMMUNITY, "history"),
    )
    registry = TelegramCommunityRegistry(store)

    def remember(observation):
        [candidate] = adapter._merge_native_snapshots(request, [], [observation])
        adapter._remember_community(candidate)
        [row] = registry.list_for_product(product)
        return row, audit_legacy_coverage(store, project_id=project)

    row, report = remember(snapshot)
    native = row["native_snapshot"]
    assert native["telegram_peer_type"] == "CHANNEL"
    assert native["surface_kind"] == ("GROUP" if group else "CHANNEL")
    assert native["telegram_entity_id"] == 42 and native["recent_context"][0]["message_id"] == 71
    assert native["surface_capabilities"]["publisher_permission_verified"] is False
    assert report["identity_rows"]["verified_typed"] == 1
    assert report["global_reuse_ready_peers"] == report["legacy_rows_auto_migrated"] == 0
    assert not store.list_namespace(ACCESS_NAMESPACE)

    # The refresh path merges into old metadata. A newer, untyped observation
    # must clear the old protocol type even for the very same public name.
    newer = replace(snapshot, telegram_peer_type=None,
                    source_checked_at=snapshot.source_checked_at + timedelta(seconds=1))
    metadata = registry.hydrate_metadata(row)
    metadata.update(adapter._native_metadata(request, newer))
    refreshed = registry.upsert(
        product_id=product, canonical_key=row["canonical_key"], kind=row["kind"],
        title=row["title"], url=row["url"], metadata=metadata,
    )
    assert refreshed["native_snapshot"].get("telegram_peer_type") is None
    assert registry.hydrate_metadata(refreshed).get("telegram_peer_type") is None
    assert audit_legacy_coverage(store, project_id=project)["identity_rows"]["verified_untyped"] == 1
    assert calls == [*expected[path], "full", "messages"]


def test_flags_and_a_numeric_id_alone_do_not_prove_native_type():
    transport = TelethonTelegramResearchTransport(api_id=1, api_hash="fixture", session_string="fixture")
    lookalike = SimpleNamespace(id=42, username="historyclub", broadcast=True, telegram_peer_type="CHANNEL")
    snapshot = transport._snapshot(lookalike, SimpleNamespace(), [], query="")
    assert snapshot.telegram_peer_type is None


async def test_peer_type_does_not_change_writer_input(monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    play, opportunity, original_target = case(DistributionActionType.COMMENT, "Local history")
    product = SimpleNamespace(id=uuid4(), model_dump=lambda mode: {"name": "Example"})
    provider = Recorder()
    for extra in ({}, {"telegram_peer_type": "CHANNEL"}):
        composer = DistributionActionComposer(
            provider=provider, voice_cache=VoiceDraftCache(store=MemoryRuntimeStateStore()),
        )
        opportunity.metadata.update(extra)
        target = ActionTargetSelector().select(play, opportunity)
        assert target == original_target
        await composer.compose(
            product=product, play=play, opportunity=opportunity, target=target, policy=None,
        )
    before, after = provider.calls
    assert before == after
