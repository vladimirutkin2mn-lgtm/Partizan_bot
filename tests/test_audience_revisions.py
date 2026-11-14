import asyncio
from datetime import UTC, datetime

import pytest
from test_product_card_revisions import Provider, confirmation, facts, seed
from test_telegram_confirmed_latest_only import KnownPeerTransport
from test_telegram_saved_target_bridge import _candidate

from app.audience_intelligence_service import InMemoryAudienceIntelligenceService
from app.broad_research import BroadResearchService
from app.community_first_audience_engine import CommunityFirstAudienceIntelligenceEngine
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.customer_live_opportunities import CustomerLiveOpportunityService
from app.customer_product_card import ProductCardService
from app.distribution_schemas import DistributionOpportunitySeed
from app.distribution_types import DistributionPlatform, OpportunityKind
from app.icp_agent import ICPEngine, RankedICPCandidate
from app.icp_service import InMemoryICPService
from app.runtime_store import MemoryRuntimeStateStore
from app.search import MockSearchProvider
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_research import TelegramResearchConnector
from app.telegram_saved_target_bridge import sync_verified_telegram_opportunity


class Discovery:
    last_attempts = []

    def __init__(self):
        self.seen = []

    async def discover(self, *, product, icps):
        self.seen = list(icps)
        return [
            DistributionOpportunitySeed(
                icp_id=icps[0].id,
                platform=DistributionPlatform.TELEGRAM,
                kind=OpportunityKind.GROUP,
                canonical_key="telegram:224:community",
                title="Practice community",
                url="https://t.me/examplegroup",
                metadata={
                    "handle": "examplegroup",
                    "telegram_entity_id": 224,
                    "native_research_status": "VERIFIED",
                    "community_fit_pass": True,
                    "action_target_url": "https://t.me/examplegroup",
                    "action_target_mode": "STANDALONE_POST",
                    "action_target_specific": False,
                },
            )
        ]


async def test_saved_distinct_selection_drives_both_search_paths_and_is_read_without_llm(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, _, product = await seed(store)
    ranking = await ICPEngine(None).generate(product.model_dump(mode="json"))
    duplicate = RankedICPCandidate(
        ranking.ranked[1].candidate, 99, "Duplicate with a high score",
        duplicate_of=ranking.ranked[0].candidate.title,
    )
    ranking.ranked.insert(1, duplicate)
    calls = 0

    class Engine:
        async def generate(self, _product):
            nonlocal calls
            calls += 1
            return ranking

    monkeypatch.setattr("app.icp_service.ICPEngine", lambda _provider: Engine())
    selection = await InMemoryICPService(store).generate(product)
    restored = InMemoryICPService(store)
    assert restored.get(product.id) == await restored.generate(product) == selection
    assert calls == 1
    assert [item.rank for item in selection.prioritized_icps] == [1, 3, 4]
    assert selection.selection_reason

    discovery = Discovery()
    audience = InMemoryAudienceIntelligenceService(store)
    monkeypatch.setattr(audience, "_build_engine", lambda *_args, **_kwargs: discovery)
    mapping = await audience.discover(product, restored.get(product.id))
    broad = await BroadResearchService(store, MockSearchProvider()).discover(product, selection)
    assert [item.id for item in discovery.seen] == selection.selected_icp_ids
    assert {item.icp_id for item in broad.opportunities} == set(selection.selected_icp_ids[:2])
    assert mapping.audience_revision_id == broad.audience_revision_id == selection.audience_revision_id
    assert mapping.opportunities[0].icp_id == selection.selected_icp_ids[0]


async def test_late_icp_generation_cannot_replace_selection_of_new_product(monkeypatch):
    store = MemoryRuntimeStateStore()
    intake, project_id, old = await seed(store)
    started = asyncio.Event()
    resume = asyncio.Event()

    class Engine:
        async def generate(self, product):
            if product["name"] == old.name:
                started.set()
                await resume.wait()
            return await ICPEngine(None).generate(product)

    monkeypatch.setattr("app.icp_service.ICPEngine", lambda _provider: Engine())
    old_service = InMemoryICPService(store)
    late = asyncio.create_task(old_service.generate(old))
    await started.wait()
    monkeypatch.setattr(
        "app.customer_product_card.get_llm_provider", lambda: Provider(facts("SalesCoach")),
    )
    cards = ProductCardService(store)
    draft = await cards.draft(project_id, "owner")
    await cards.save(project_id, "owner", confirmation(draft, facts("SalesCoach")))
    current = intake.get_product(old.id)
    fresh = await InMemoryICPService(store).generate(current)
    resume.set()
    with pytest.raises(ValueError, match="PRODUCT_CHANGED_DURING_ANALYSIS"):
        await late
    assert old_service.get(old.id) == fresh
    assert fresh.product_revision_id == current.revision_id
    assert "negotiation" in fresh.prioritized_icps[0].description


async def test_late_discovery_cannot_replace_new_map_or_revalidate_an_old_target(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, project_id, product = await seed(store)
    icps = InMemoryICPService(store)
    old = await icps.generate(product)
    audience = InMemoryAudienceIntelligenceService(store)
    discovery = Discovery()
    monkeypatch.setattr(audience, "_build_engine", lambda *_args, **_kwargs: discovery)
    live = CustomerLiveOpportunityService(store)
    monkeypatch.setattr(
        "app.community_first_live_opportunities.customer_live_opportunity_service", live,
    )
    old_map = await audience.discover(product, old)
    assert live.list_for_project(project_id)[0].status == "ACTIVE"

    started, resume = asyncio.Event(), asyncio.Event()

    class SlowDiscovery(Discovery):
        async def discover(self, *, product, icps):
            started.set()
            await resume.wait()
            return await super().discover(product=product, icps=icps)

    slow = InMemoryAudienceIntelligenceService(store)
    monkeypatch.setattr(slow, "_build_engine", lambda *_args, **_kwargs: SlowDiscovery())
    late = asyncio.create_task(slow.discover(product, old))
    await started.wait()
    fresh = await icps.generate(product, refresh=True)
    assert live.list_for_project(project_id)[0].status == "STALE"
    with pytest.raises(KeyError, match="AUDIENCE_DEPENDENCY_STALE"):
        audience.find_opportunity(old_map.opportunities[0].id)
    new_map = await audience.discover(product, fresh)
    resume.set()
    with pytest.raises(ValueError, match="AUDIENCE_DEPENDENCY_STALE"):
        await late
    assert audience.get(product.id) == new_map
    assert live.list_for_project(project_id)[0].status == "ACTIVE"
    observation = _candidate(datetime.now(UTC))
    observation.metadata.update({
        "handle": "examplegroup",
        "product_revision_id": old.product_revision_id,
        "audience_revision_id": str(old.audience_revision_id),
        "fit_icp_id": str(old.selected_icp_ids[0]),
    })
    assert sync_verified_telegram_opportunity(store, product.id, observation) == {
        "status": "STALE_AUDIENCE_OBSERVATION",
    }
    assert audience.get(product.id) == new_map


async def test_registry_uses_one_post_for_current_fit_and_rechecks_earlier_audience():
    store = MemoryRuntimeStateStore()
    _, _, product = await seed(store)
    icps = InMemoryICPService(store)
    first = await icps.generate(product)
    matched = first.prioritized_icps[1]
    registry = TelegramCommunityRegistry(store)
    row = registry.upsert(
        product_id=product.id,
        canonical_key="telegram:224:community",
        title="Practice community",
        url="https://t.me/examplegroup",
        kind="GROUP",
        metadata={
            "handle": "examplegroup",
            "telegram_entity_id": 224,
            "native_research_status": "VERIFIED",
            "community_fit_pass": True,
            "product_revision_id": first.product_revision_id,
            "audience_revision_id": str(first.audience_revision_id),
            "fit_icp_id": str(matched.id),
        },
    )
    transport = KnownPeerTransport()
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=TelegramResearchConnector(transport, recent_message_limit=4), store=store,
    )
    [candidate] = await adapter.refresh_registered(product, first.prioritized_icps)
    engine = CommunityFirstAudienceIntelligenceEngine(MockSearchProvider(), store=store)
    [opportunity] = engine._registry_seeds(first.prioritized_icps, [candidate])
    assert candidate.metadata["community_fit_pass"] is True
    assert opportunity.icp_id == matched.id
    assert transport.calls == [(("examplegroup",), 1)]

    next_set = await icps.generate(product, refresh=True)
    [stale] = await adapter.refresh_registered(product, next_set.prioritized_icps)
    assert stale.metadata["community_fit_pass"] is False
    assert stale.metadata["actionability"] == "RESEARCH_ONLY"
    assert transport.calls[-1] == (("examplegroup",), 4)
    assert registry.list_for_product(product.id) == [row]
    assert transport.discover_calls == 0
