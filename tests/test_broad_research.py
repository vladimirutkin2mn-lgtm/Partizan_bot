from __future__ import annotations

from dataclasses import asdict
from uuid import UUID, uuid4

import pytest

from app.broad_research import (
    BROAD_WEB_QUERY_NAMESPACE,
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


class PreviewProvider(SearchProvider):
    def __init__(self, *batches):
        self.batches = iter(batches)
        self.queries = []

    async def search(self, discovery_query, limit=5):
        self.queries.append(discovery_query)
        assert limit == 2
        return [
            SearchHit(
                "Bookkeeping community", url, snippet, discovery_query.query, discovery_query.source_class,
            )
            for url, snippet in next(self.batches, [])
        ]


def _telegram_case():
    product, icps = _product(), _icp_result()
    product.product_type = "Telegram channel"
    product.reference_links = ["https://telegram.me/Ledger_Help"]
    product.market = "Русские и англоговорящие"
    for icp, title in zip(icps.icps, [
        "Бухгалтеры", "Consultants", "Аудиторы", "Contractors", "Фрилансеры", "Artists",
        "Юристы", "Teachers", "Программисты", "Photographers",
    ], strict=True):
        icp.title = title
    return product, icps


_NOTE = "Freelancers share bookkeeping tips and tax advice for contractors."
_POST = "https://t.me/s/independent_accounts/176"


async def test_telegram_preview_spreads_six_new_calls_across_ranked_segments_and_languages():
    product, icps = _telegram_case()
    titles = [row.title for row in icps.icps[:6]]
    icps.icps.reverse()
    provider = PreviewProvider()
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)
    assert await service.discover_preview(product, icps) is None
    assert product.telegram_search_languages == []
    assert len(set(provider.queries)) == len(provider.queries) == 6
    for i, query in enumerate(provider.queries):
        assert query.source_class == SourceClass.COMMUNITY
        assert "site:t.me" in query.query and titles[i] in query.query
        assert ("русский" if not i % 2 else "English") in query.query
    assert "чат" in provider.queries[0].query and "канал" in provider.queries[2].query
    assert "chat" in provider.queries[1].query and "channel" in provider.queries[3].query
    assert await service.discover_preview(product, icps) is None
    assert len(set(provider.queries)) == len(provider.queries) == 12


@pytest.mark.parametrize(("settings", "market", "first", "second"), [
    (["en"], "Русские и англоговорящие", "English", "English"),
    (["ru"], "English and Russian", "русский", "русский"),
    (["en", "ru"], "RU / EN", "English", "русский"),
    ([], "RU and EN", "русский", "English"),
    ([], "United Kingdom and Russia", "English", "English"),
    ([], "Russian only, not English", "English", "English"),
])
async def test_telegram_preview_language_selection_is_local_and_explicit_settings_win(
    settings, market, first, second,
):
    product, icps = _telegram_case()
    product.telegram_search_languages = settings
    product.market = market
    before = product.model_dump(mode="json")
    provider = PreviewProvider()
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)
    assert await service.discover_preview(product, icps) is None
    assert first in provider.queries[0].query and second in provider.queries[1].query
    assert product.model_dump(mode="json") == before


@pytest.mark.parametrize(("url", "snippet"), [
    ("https://t.me/+secret", _NOTE), ("https://t.me/joinchat/private", _NOTE),
    ("https://t.me/%2Bprivate", _NOTE), ("https://t.me/ledger_HELP/42", _NOTE),
    ("https://telegram.me/s/LEDGER_HELP", _NOTE), ("https://t.me/Test_BOT", _NOTE),
    ("https://t.me/another_bot/start", _NOTE), ("https://t.me/share/url", _NOTE),
    ("https://t.me/share", _NOTE), ("https://t.me/c/155001/42", _NOTE),
    ("https://example.org/ledger", _NOTE), ("https://t.me.example.org/ledger", _NOTE),
    ("https://somebody@t.me/ledger", _NOTE), ("https://t.me/ledger?start=test", _NOTE),
    ("https://t.me/ledger/0", _NOTE), ("https://t.me/ledger/start", _NOTE),
    (_POST, ""), (_POST, "   "), (_POST, _POST), (_POST, "Bookkeeping community"),
    (_POST, "Join Group Chat"), (_POST, "https://t.me/+private"),
    (_POST, "If you have Telegram, you can view and join Ledger Group right away."),
    (_POST, "You are invited to a group chat on Telegram. Click to join."),
    (_POST, "Accounting for independent contractors. Details at t.me/+secret"),
    (_POST, "Ми обговорюємо, як можна вести бухгалтерію для підприємців."),
])
async def test_telegram_preview_skips_invalid_result_and_uses_second_hit_in_same_call(url, snippet):
    product, icps = _telegram_case()
    provider = PreviewProvider([(url, snippet), ("https://telegram.me/ledger_group", _NOTE)])
    result = await BroadResearchService(MemoryRuntimeStateStore(), provider).discover_preview(product, icps)
    assert result.url == "https://telegram.me/ledger_group"
    assert result.surface == ResearchSurface.COMMUNITY and result.icp_id == icps.icps[0].id
    assert result.execution_status == ResearchExecutionStatus.MANUAL_HANDOFF
    assert len(provider.queries) == 1


async def test_telegram_preview_rechecks_cache_and_charges_only_new_requests():
    product, icps = _telegram_case()
    store = MemoryRuntimeStateStore()
    provider = PreviewProvider(
        [("https://t.me/+private", _NOTE)], [("https://t.me/s/ledger_help", _NOTE)], [(_POST, _NOTE)],
    )
    service = BroadResearchService(store, provider)
    found = await service.discover_preview(product, icps)
    assert found.icp_id == icps.icps[2].id and found.url == _POST
    assert await service.discover_preview(product, icps) == found
    assert len(provider.queries) == 3
    history = store.get(BROAD_WEB_QUERY_NAMESPACE, str(product.id))
    assert "+private" not in str(history)
    # Simulate invalid historical hits in a cache built before validation.
    for row in history["queries"].values():
        row["hits"] = [asdict(SearchHit(
            "Old evidence", "https://t.me/+secret", _NOTE, "private group", SourceClass.COMMUNITY,
        ))]
    store.put(BROAD_WEB_QUERY_NAMESPACE, str(product.id), history)
    assert await service.discover_preview(product, icps) is None
    assert len(set(provider.queries)) == len(provider.queries) == 9


async def test_telegram_preview_rechecks_language_when_settings_change_without_a_new_revision():
    product, icps = _telegram_case()
    provider = PreviewProvider([(_POST, _NOTE)])
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)
    assert (await service.discover_preview(product, icps)).url == _POST
    product.telegram_search_languages = ["ru"]
    assert await service.discover_preview(product, icps) is None
    assert all("русский" in q.query for q in provider.queries)


async def test_telegram_preview_never_sends_sensitive_fields_or_falls_back_to_other_sites():
    product, icps = _telegram_case()
    product.name = "Product"
    product.product_type = "Telegram bot"
    product.problem_or_desire = "support email user@example.org"
    for icp in icps.icps:
        icp.title = "Contact @private_person"
        icp.pain = "api token: abc123"
    provider = PreviewProvider()
    assert await BroadResearchService(MemoryRuntimeStateStore(), provider).discover_preview(
        product, icps,
    ) is None
    assert not provider.queries


async def test_only_free_telegram_preview_is_scoped_and_ordinary_products_keep_broad_queries():
    product, icps = _telegram_case()
    provider = PreviewProvider()
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)
    assert (await service.discover(product, icps)).successful_query_count > 0
    assert {q.source_class for q in provider.queries} == set(SourceClass)
    provider.queries.clear()
    service.reset()
    product.product_type = "SaaS for Telegram admins"
    product.allowed_channels = ["Telegram"]
    assert await service.discover_preview(product, icps) is None
    assert {q.source_class for q in provider.queries} == set(SourceClass)


async def test_numbered_copy_with_a_short_brief_and_fallback_ranking_can_search_the_public_subject():
    from app.icp_service import InMemoryICPService

    product, _ = _telegram_case()
    product.name = "Orchard_2"
    product.description = product.input_brief = product.problem_or_desire = "Для тех кому нравится Orchard"
    store = MemoryRuntimeStateStore()
    icps = await InMemoryICPService(store).generate(product)
    provider = PreviewProvider()
    assert await BroadResearchService(store, provider).discover_preview(product, icps) is None
    assert len(set(provider.queries)) == 6
    assert all('site:t.me "Orchard" ' in request.query for request in provider.queries)
    assert sum("русский" in request.query for request in provider.queries) == 3
    assert sum("English" in request.query for request in provider.queries) == 3
    assert product.name == "Orchard_2"
    for unsafe in ("Unmentioned_2", "secret_2", "@Orchard_2", "https://t.me/Orchard_2"):
        product.name = unsafe
        provider = PreviewProvider()
        assert await BroadResearchService(store, provider).discover_preview(product, icps) is None
        assert provider.queries == []


async def test_language_edit_during_a_telegram_preview_stops_before_a_second_call():
    from app.product_revisions import product_revision

    product, icps = _telegram_case()
    key = str(product.id)
    data = product.model_dump(mode="json")
    data["revision_id"] = icps.product_revision_id = product_revision(data)
    store = MemoryRuntimeStateStore()
    store.put("product_intake", key, {"product": data})

    class LanguageEdit(PreviewProvider):
        async def search(self, query, limit=5):
            store.put("product_intake", key, {"product": {**data, "telegram_search_languages": ["en"]}})
            return await super().search(query, limit)

    provider = LanguageEdit()
    with pytest.raises(ValueError, match="PRODUCT_CHANGED_DURING_ANALYSIS"):
        await BroadResearchService(store, provider).discover_preview(product, icps)
    assert len(provider.queries) == 1


@pytest.mark.parametrize("base", [_POST, "https://telegram.me/ledger_group", "https://t.me/Ledger_Group/1"])
async def test_telegram_attribution_is_stripped_before_cache_evidence_and_audit(base):
    product, icps = _telegram_case()
    store = MemoryRuntimeStateStore()
    url = base + "?utm_source=openai&utm_medium=web&utm_campaign=campaign_value"
    provider = PreviewProvider([
        ("https://t.me/+invite_marker", _NOTE), (url, _NOTE + f" ([t.me]({url}))"),
    ])
    service = BroadResearchService(store, provider)
    attempts = []
    found = await service.discover_preview(product, icps, attempts=attempts)
    assert found.url == found.provenance[0].url == base
    assert len(provider.queries) == 1
    [row] = attempts
    assert row["query"] == provider.queries[0].query and row["rank"] == 1
    assert row["language"] == "ru" and row["surface"] == "chat"
    assert row["outcome"] == "results" and not row["cached"]
    assert [candidate["reason"] for candidate in row["results"]] == ["invite", "accepted"]
    assert row["results"][1]["tracking_removed"] and row["results"][1]["language"] == "en"
    for forbidden in ("utm_", "campaign_value", "invite_marker"):
        assert forbidden not in str([found, attempts, store.get(BROAD_WEB_QUERY_NAMESPACE, str(product.id))])
    replay = []
    assert await service.discover_preview(product, icps, attempts=replay) == found
    assert len(provider.queries) == 1 and replay[0]["cached"]
    assert not replay[0]["results"][0]["tracking_removed"]


@pytest.mark.parametrize(("url", "reason"), [
    (_POST + "?utm_source=openai&start=private_marker", "parameters"),
    (_POST + "?utm_source=one&utm_source=two", "parameters"),
    (_POST + "?utm_term=private_marker%26start%3D1", "parameters"),
    (_POST + "?utm_source=https://example.com", "parameters"),
    (_POST + "?utm_source=openai#private_marker", "parameters"),
    (_POST + "?utm_content=", "parameters"),
    ("https://t.me/+private_marker?utm_source=openai", "invite"),
    ("https://t.me/c/123456/4?utm_source=openai", "invite"),
    ("https://t.me/ledger_help?utm_source=openai", "own_product"),
    ("https://t.me/contact_bot?utm_source=openai", "bot"),
    ("https://t.me/share?utm_source=openai", "service"),
    ("https://t.me.example.com/ledger_group?utm_source=openai", "unsupported_address"),
])
async def test_telegram_attribution_cannot_bypass_address_rules(url, reason):
    product, icps = _telegram_case()
    provider = PreviewProvider([(url, _NOTE), (_POST, _NOTE)])
    attempts = []
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)
    assert (await service.discover_preview(product, icps, attempts=attempts)).url == _POST
    assert attempts[0]["results"][0]["reason"] == reason
    assert attempts[0]["results"][0]["target"] is None
    assert "private_marker" not in str(attempts)


async def test_telegram_trace_distinguishes_no_hits_filters_and_provider_failure():
    product, icps = _telegram_case()
    product.telegram_search_languages = ["ru"]
    provider = PreviewProvider([], [(_POST, _NOTE), (_POST, "Join Group Chat")], [
        (_POST, "Bookkeeping community"), (_POST, "123"),
    ])
    service = BroadResearchService(MemoryRuntimeStateStore(), provider)
    attempts = []
    assert await service.discover_preview(product, icps, attempts=attempts) is None
    assert [row["query"] for row in attempts] == [q.query for q in provider.queries]
    assert [row["outcome"] for row in attempts] == ["empty", "results", "results", "empty", "empty", "empty"]
    assert [hit["reason"] for row in attempts for hit in row["results"]] == [
        "language_mismatch", "boilerplate", "missing_evidence", "language_unknown",
    ]

    class FailedSearch(PreviewProvider):
        async def search(self, discovery_query, limit=5):
            raise RuntimeError("private_marker")

    failing = BroadResearchService(MemoryRuntimeStateStore(), FailedSearch())
    attempts = []
    with pytest.raises(PreviewResearchUnavailableError):
        await failing.discover_preview(product, icps, attempts=attempts)
    assert [row["outcome"] for row in attempts] == ["error"] * 6
    assert "private_marker" not in str(attempts)
