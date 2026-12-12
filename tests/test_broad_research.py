from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from app.broad_research import (
    BroadResearchService,
    BroadResearchUnavailableError,
    PreviewResearchUnavailableError,
    ResearchExecutionStatus,
    ResearchSurface,
)
from app.config import get_settings
from app.distribution_types import DistributionPlatform
from app.models import ProductProfileStatus
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import (
    ICPGenerationResponse,
    ICPScoreBreakdownView,
    ICPView,
    ProductProfileView,
)
from app.search import (
    DiscoveryQuery,
    MockSearchProvider,
    OpenAIWebSearchProvider,
    SearchHit,
    SearchProvider,
    SourceClass,
)

PRODUCT_ID = UUID("11111111-1111-4111-8111-111111111111")


def _product() -> ProductProfileView:
    return ProductProfileView(
        id=PRODUCT_ID,
        input_brief="AI bookkeeping assistant for freelancers.",
        name="Ledger helper",
        description="AI bookkeeping assistant for freelancers.",
        problem_or_desire="Freelancers lose time managing bookkeeping and tax records.",
        value_proposition="Keep books organized with less manual work.",
        usp=None,
        use_cases=["bookkeeping"],
        market="United States",
        language="English",
        price=49,
        pricing_model="monthly",
        goal="Acquire paying customers",
        budget=1000,
        max_cac=25,
        allowed_channels=[],
        constraints=[],
        known_audience=[],
        known_competitors=[],
        reference_links=[],
        assumptions=[],
        contradictions=[],
        status=ProductProfileStatus.CONFIRMED,
    )


def _icp(rank: int, score: float) -> ICPView:
    return ICPView(
        id=uuid4(),
        product_id=PRODUCT_ID,
        rank=rank,
        title=f"Independent consultant segment {rank}",
        description="Independent professionals managing their own business admin.",
        pain="manual bookkeeping tax admin",
        desired_outcome="simple accurate books with less admin",
        trigger="tax deadline or growing client volume",
        willingness_to_pay="Pays for software that saves admin time",
        alternatives=["spreadsheet", "accountant"],
        message_hook="Spend less time on bookkeeping",
        score=score,
        score_breakdown=ICPScoreBreakdownView(
            pain_intensity=8,
            purchase_intent=8,
            willingness_to_pay=8,
            ease_of_targeting=8,
            market_size=8,
            competitive_headroom=7,
            speed_of_validation=8,
        ),
        score_explanation="Strong fit",
        rationale=["Clear pain"],
    )


def _icp_result() -> ICPGenerationResponse:
    icps = [_icp(index, 90 - index) for index in range(1, 11)]
    return ICPGenerationResponse(
        product_id=PRODUCT_ID,
        generated_count=10,
        ranked_count=10,
        icps=icps,
    )


class RecordingProvider(SearchProvider):
    def __init__(self) -> None:
        self.source_classes: list[SourceClass] = []
        self._fallback = MockSearchProvider()

    async def search(self, discovery_query: DiscoveryQuery, limit: int = 5) -> list[SearchHit]:
        self.source_classes.append(discovery_query.source_class)
        return await self._fallback.search(discovery_query, limit)


@pytest.mark.asyncio
async def test_broad_research_routes_specialized_surfaces_to_matching_search_instructions() -> None:
    provider = RecordingProvider()
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)

    await service.discover(_product(), _icp_result())

    assert SourceClass.COMMUNITY in provider.source_classes
    assert SourceClass.CREATOR in provider.source_classes
    assert SourceClass.NEWSLETTER_SITE in provider.source_classes
    assert SourceClass.DIRECTORY in provider.source_classes
    assert SourceClass.PARTNERSHIP in provider.source_classes
    assert SourceClass.SEARCH in provider.source_classes


class EmptyProvider(SearchProvider):
    async def search(self, discovery_query: DiscoveryQuery, limit: int = 5) -> list[SearchHit]:
        del discovery_query, limit
        return []


class FailingProvider(SearchProvider):
    async def search(self, discovery_query: DiscoveryQuery, limit: int = 5) -> list[SearchHit]:
        del discovery_query, limit
        raise RuntimeError("search unavailable")


@pytest.mark.asyncio
async def test_preview_research_distinguishes_weak_evidence_from_provider_outage() -> None:
    empty = BroadResearchService(MemoryRuntimeStateStore(), EmptyProvider())
    failing = BroadResearchService(MemoryRuntimeStateStore(), FailingProvider())

    assert await empty.discover_preview(_product(), _icp_result()) is None
    with pytest.raises(PreviewResearchUnavailableError, match="temporarily unavailable"):
        await failing.discover_preview(_product(), _icp_result())


@pytest.mark.asyncio
async def test_existing_web_queries_are_shared_by_preview_retry_and_full_research():
    class Empty(EmptyProvider):
        def __init__(self):
            self.queries = []

        async def search(self, discovery_query, limit=5):
            self.queries.append(discovery_query)
            return []

    product, icps = _product(), _icp_result()
    icps.icps[1].pain = "Different bookkeeping pain"
    provider = Empty()
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)
    assert await service.discover_preview(product, icps) is None
    preview_queries = set(provider.queries)
    assert len(preview_queries) == 6
    report = await service.discover(product, icps)
    assert report.opportunity_count == 0 and report.successful_query_count == 12
    assert len(provider.queries) == len(set(provider.queries)) == 12
    assert not preview_queries.intersection(provider.queries[6:])

    provider.queries.clear()
    service.reset()
    assert await service.discover_preview(product, icps) is None
    assert await service.discover_preview(product, icps) is None
    assert len(provider.queries) == len(set(provider.queries)) == 12
    assert "segment 2" in provider.queries[6].query


@pytest.mark.asyncio
async def test_failed_public_web_queries_can_recover_while_successful_empty_queries_are_reused():
    class Intermittent(EmptyProvider):
        def __init__(self):
            self.fail = True
            self.queries = []

        async def search(self, discovery_query, limit=5):
            self.queries.append(discovery_query)
            if self.fail and discovery_query.source_class is SourceClass.COMMUNITY:
                raise TimeoutError("public search timed out")
            return []

    product, icps = _product(), _icp_result()
    provider = Intermittent()
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)
    with pytest.raises(BroadResearchUnavailableError, match="temporarily unavailable"):
        await service.discover(product, icps)
    assert service.get(product.id) is None
    missing = [query for query in provider.queries if query.source_class is SourceClass.COMMUNITY]
    provider.fail = False
    provider.queries.clear()
    assert (await service.discover(product, icps)).opportunity_count == 0
    assert provider.queries == missing and len(missing) == 2
    assert service.get(product.id) is not None


@pytest.mark.asyncio
async def test_public_web_cache_distinguishes_different_effective_provider_options(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "openai_task_models", "preview_scan=fast,broad_research=deep")
    monkeypatch.setattr("openai.OpenAI", lambda **_: object())
    provider = OpenAIWebSearchProvider(api_key="test-key", model="base")
    calls = []

    async def search(query, *, limit):
        calls.append((provider.request_options()["model"], query))
        return []

    monkeypatch.setattr(provider, "search", search)
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)
    product, icps = _product(), _icp_result()
    await service.discover_preview(product, icps)
    await service.discover(product, icps)
    preview = {query for model, query in calls if model == "fast"}
    full = {query for model, query in calls if model == "deep"}
    assert len(preview) == 6 and preview <= full


@pytest.mark.asyncio
async def test_broad_research_discovers_all_first_class_surfaces_without_distribution_platforms() -> None:
    store = MemoryRuntimeStateStore()
    service = BroadResearchService(store, MockSearchProvider())

    result = await service.discover(_product(), _icp_result())

    surfaces = {item.surface for item in result.opportunities}
    execution_platform_values = {platform.value for platform in DistributionPlatform}
    assert surfaces == set(ResearchSurface)
    assert result.opportunity_count == len(result.opportunities)
    assert result.opportunity_count >= 12
    assert all(item.provenance for item in result.opportunities)
    assert all(item.execution_status != "PARTIZAN_CONTROL_PLANE" for item in result.opportunities)
    assert all(surface.value not in execution_platform_values for surface in ResearchSurface)

    search_clusters = [item for item in result.opportunities if item.surface == ResearchSurface.SEARCH]
    assert search_clusters
    assert all(item.kind == "QUERY_CLUSTER" for item in search_clusters)
    assert all(item.url is None for item in search_clusters)
    assert all(len(item.provenance) >= 1 for item in search_clusters)


@pytest.mark.asyncio
async def test_broad_research_persists_and_can_be_reloaded_after_service_restart() -> None:
    store = MemoryRuntimeStateStore()
    first = BroadResearchService(store, MockSearchProvider())
    discovered = await first.discover(_product(), _icp_result())

    restarted = BroadResearchService(store, MockSearchProvider())
    loaded = restarted.get(PRODUCT_ID)

    assert loaded is not None
    assert loaded == discovered


class PartiallyFailingProvider(SearchProvider):
    def __init__(self) -> None:
        self._fallback = MockSearchProvider()

    async def search(self, discovery_query: DiscoveryQuery, limit: int = 5) -> list[SearchHit]:
        if "podcast publication media" in discovery_query.query:
            raise RuntimeError("one research surface is temporarily unavailable")
        return await self._fallback.search(discovery_query, limit)


@pytest.mark.asyncio
async def test_one_failed_public_web_surface_does_not_fabricate_or_abort_other_research() -> None:
    service = BroadResearchService(MemoryRuntimeStateStore(), PartiallyFailingProvider())

    result = await service.discover(_product(), _icp_result())

    assert ResearchSurface.MEDIA not in {item.surface for item in result.opportunities}
    assert ResearchSurface.CREATOR in {item.surface for item in result.opportunities}
    assert ResearchSurface.SEARCH in {item.surface for item in result.opportunities}
    assert all(item.provenance for item in result.opportunities)


def test_execution_requirements_are_explicit_and_never_claim_live_connection() -> None:
    assert ResearchExecutionStatus.OUTREACH_POSSIBLE.value == "OUTREACH_POSSIBLE"
    assert ResearchExecutionStatus.MANUAL_HANDOFF.value == "MANUAL_HANDOFF"
    assert ResearchExecutionStatus.RESEARCH_ONLY.value == "RESEARCH_ONLY"
