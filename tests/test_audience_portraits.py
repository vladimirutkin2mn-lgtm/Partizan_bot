import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.audience_intelligence import AudienceIntelligenceEngine
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.discovery_relevance_learning import DiscoveryRelevanceLearningService
from app.distribution_types import DistributionPlatform
from app.icp_agent import ICPCandidate, ICPEngine, ICPGeneration
from app.icp_service import ICP_HISTORY_NAMESPACE, ICP_NAMESPACE, InMemoryICPService
from app.platform_discovery import PlatformCandidate, TelegramDiscoveryAdapter
from app.product_intake import product_intake_service
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import AudiencePriorityScores, CommunicationHypothesis, ProductCreateRequest
from app.search import SearchHit, SourceClass
from app.telegram_audience_semantic_fit import AudienceFitJudgment, TelegramAudienceSemanticFit
from app.telegram_discovery_strategy import ExpandedTelegramDiscoveryAdapter
from app.telegram_participant_research import TelegramParticipantResearchService


def hypothesis(title="Lost access"):
    return CommunicationHypothesis(
        title=title, pain="PAIN_SENTINEL", trigger="TRIGGER_SENTINEL",
        desired_outcome="OUTCOME_SENTINEL", willingness_to_pay="PAY_SENTINEL",
        alternatives=["ALTERNATIVE_SENTINEL"], message_hook="HOOK_SENTINEL",
    )


def candidate():
    return ICPCandidate(
        title="Adults interested in FemDom",
        description="Adults who enjoy FemDom themed entertainment and discussion.",
        audience_terms=["FemDom"],
        communication_hypotheses=[hypothesis(), hypothesis("Exploring another resource")],
        dimensions=AudiencePriorityScores(product_fit=8, evidence_strength=6, ease_of_targeting=8),
        rationale=["Interest is specified in the product facts; motives are hypotheses."],
    )


def portrait():
    result = candidate().model_dump()
    return SimpleNamespace(
        **result, id=uuid4(), portrait_version="audience_portrait_v2",
        pain="PAIN_SENTINEL", trigger="TRIGGER_SENTINEL", alternatives=["ALTERNATIVE_SENTINEL"],
    )


def product():
    return SimpleNamespace(
        id=uuid4(), name="FemDom", description="A Telegram resource for people interested in FemDom",
        problem_or_desire=None, known_audience=[], language="English", market="any",
    )


@pytest.mark.asyncio
async def test_one_model_response_persists_one_portrait_with_two_hypotheses_and_history(monkeypatch):
    intake = await product_intake_service.create_draft(ProductCreateRequest(
        brief=("Product: FemDom\nDescription: A Telegram resource for adults interested in FemDom\n"
               "Problem: Find relevant themed content\nValue proposition: FemDom entertainment\n"
               "Market: RU\nGoal: Acquire users"),
    ))
    confirmed = product_intake_service.confirm(intake.product.id).product
    store = MemoryRuntimeStateStore()
    service = InMemoryICPService(store)
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda **kwargs: None)
    previous = await service.generate(confirmed)
    reader = InMemoryICPService(store)
    assert reader.get(confirmed.id) == previous
    calls = []

    class Provider:
        async def parse(self, *, messages, response_model):
            calls.append(messages)
            return response_model(candidates=[candidate()])

    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda **kwargs: Provider())
    generated = await service.generate(confirmed)
    assert len(calls) == 1
    assert generated.ranked_count == generated.generated_count == 1
    assert generated.generation_source == "llm"
    assert len(generated.icps[0].communication_hypotheses) == 2
    assert "PAIN_SENTINEL" not in generated.icps[0].description
    assert InMemoryICPService(store).get(confirmed.id) == generated
    assert reader.get(confirmed.id) == generated
    assert store.list_namespace(ICP_HISTORY_NAMESPACE) == [previous.model_dump(mode="json")]
    assert store.get(ICP_NAMESPACE, str(confirmed.id)) == generated.model_dump(mode="json")


def test_duplicate_portraits_merge_hypotheses_without_padding():
    first = candidate()
    second = first.model_copy(deep=True)
    second.title = "FemDom interested adults"
    second.communication_hypotheses = [hypothesis("A third situation")]
    result = ICPEngine(None).rank([first, second])
    assert result.generated_count == 2
    assert len(result.ranked) == 1
    assert len(result.ranked[0].candidate.communication_hypotheses) == 3
    assert len(first.communication_hypotheses) == 2


@pytest.mark.parametrize("adapter_class", [
    TelegramDiscoveryAdapter, ExpandedTelegramDiscoveryAdapter, CommunityFirstTelegramDiscoveryAdapter,
])
def test_telegram_queries_use_audience_and_ignore_communication_fields(adapter_class):
    adapter = adapter_class(use_default_research_connector=False)
    p, audience = product(), portrait()
    before = adapter.build_requests(p, audience)
    text = " ".join(str(request) for request in before)
    assert "FemDom" in text
    assert "SENTINEL" not in text
    audience.pain = "A different pain"
    audience.trigger = "Another trigger"
    audience.communication_hypotheses = [hypothesis("Different hypothesis")]
    assert adapter.build_requests(p, audience) == before


@pytest.mark.asyncio
async def test_semantic_input_and_cache_depend_on_audience_not_hypothesis():
    calls = []

    async def judge(system, prompt):
        calls.append((system, json.loads(prompt)))
        return AudienceFitJudgment(
            verdict="DIRECT", confidence=0.95,
            rationale="Native audience evidence", evidence=["FemDom"],
        )

    p, audience = product(), portrait()
    fit = TelegramAudienceSemanticFit(MemoryRuntimeStateStore(), enabled=True, judge=judge)
    arguments = dict(product=p, icp=audience, handle="example", title="FemDom community",
                     metadata={"native_research_status": "VERIFIED", "about": "FemDom discussion"})
    assert (await fit.evaluate(**arguments))["direct_fit"] is True
    assert "SENTINEL" not in json.dumps(calls)
    audience.pain = "Changed pain"
    audience.communication_hypotheses = [hypothesis("Changed situation")]
    assert (await fit.evaluate(**arguments))["status"] == "CACHED"
    assert len(calls) == 1
    audience.description = "An audience with different interests"
    assert (await fit.evaluate(**arguments))["status"] == "EVALUATED"
    assert len(calls) == 2


def test_participant_matching_uses_only_audience_terms():
    terms = TelegramParticipantResearchService._icp_terms(portrait())
    assert "femdom" in terms
    assert not any("sentinel" in term for term in terms)


def test_telegram_ranking_ignores_purchase_situations():
    engine = AudienceIntelligenceEngine(provider=None)
    audience = portrait()
    hits = [SearchHit(
        query="FemDom", title="FemDom discussion", url="https://t.me/example",
        snippet="Adults who enjoy FemDom themed entertainment and discussion.",
        source_class=SourceClass.COMMUNITY,
    )]
    before = engine._score(audience, hits, DistributionPlatform.TELEGRAM)
    audience.pain = hits[0].snippet
    audience.trigger = hits[0].title
    assert engine._score(audience, hits, DistributionPlatform.TELEGRAM) == before


def test_thematic_community_is_retained_without_purchase_signals():
    from app.distribution_types import OpportunityKind

    audience = portrait()
    engine = AudienceIntelligenceEngine(provider=None)
    hit = SearchHit(
        query="FemDom", title="FemDom discussion", url="https://t.me/example",
        snippet="Adults who enjoy FemDom themed entertainment and discussion.",
        source_class=SourceClass.COMMUNITY,
    )
    seed = engine._candidate_to_seed(audience, PlatformCandidate(
        platform=DistributionPlatform.TELEGRAM, kind=OpportunityKind.CHANNEL,
        canonical_key="telegram:example", title=hit.title, url=hit.url, hits=[hit],
    ))
    accepted, rejected = DiscoveryRelevanceLearningService(MemoryRuntimeStateStore()).filter(
        product=product(), opportunities=[seed],
    )
    assert accepted and not rejected
    assert accepted[0].metadata["relevance_guard"]["reason"] == "AUDIENCE_PORTRAIT_OVERLAP"


@pytest.mark.asyncio
async def test_generation_rejects_a_concurrent_overwrite_and_keeps_current_data(monkeypatch):
    intake = await product_intake_service.create_draft(ProductCreateRequest(
        brief=("Product: ReviewFlow\nDescription: Design approval software for freelance designers\n"
               "Problem: Organize client feedback\nValue proposition: Design approvals in one place\n"
               "Market: US\nGoal: Acquire users"),
    ))
    confirmed = product_intake_service.confirm(intake.product.id).product
    store = MemoryRuntimeStateStore()
    competing = {"concurrent_result": "keep"}

    class Provider:
        async def parse(self, **kwargs):
            store.put(ICP_NAMESPACE, str(confirmed.id), competing)
            return ICPGeneration(candidates=[candidate()])

    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda **kwargs: Provider())
    with pytest.raises(ValueError, match="Audience changed"):
        await InMemoryICPService(store).generate(confirmed)
    assert store.get(ICP_NAMESPACE, str(confirmed.id)) == competing
