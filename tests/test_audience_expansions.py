"""Reserved audience ideas must not become search/voice inputs or invented fallback facts."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.audience_intelligence_service import InMemoryAudienceIntelligenceService
from app.customer_funnel import CustomerFunnelService
from app.icp_agent import GENERATOR_PROMPT_VERSION, ICPCandidate, ICPEngine, ICPGeneration
from app.icp_service import InMemoryICPService
from app.models import ProductProfileStatus
from app.product_revisions import product_revision
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import (
    AudienceExpansionHypothesis,
    AudiencePriorityScores,
    ICPGenerationResponse,
    ProductProfileView,
)
from app.voice_profiles import VoiceProfileService, fingerprint


def product():
    return ProductProfileView(
        id=uuid4(),
        status=ProductProfileStatus.CONFIRMED,
        input_brief="Synthetic design approval product",
        name="ReviewFlow",
        description="Collect client feedback and organize design approvals",
        product_type="Software",
        problem_or_desire="Scattered design feedback",
        value_proposition="Design approvals",
        usp=None,
        use_cases=[],
        market="US",
        language="English",
        price=None,
        pricing_model=None,
        goal="Acquire customers",
        budget=50,
        max_cac=None,
        allowed_channels=[],
        constraints=[],
        known_audience=["Freelance designers"],
        known_competitors=[],
        reference_links=[],
        assumptions=[],
        contradictions=[],
    )


def core(title="Freelance designers", description="Designers collecting client feedback on their work"):
    return ICPCandidate(
        title=title,
        description=description,
        audience_terms=["design client feedback"],
        dimensions=AudiencePriorityScores(product_fit=9, evidence_strength=8, ease_of_targeting=8),
    )


def expansion(**updates):
    return AudienceExpansionHypothesis(
        **{
            "title": "Marketing content teams",
            "description": "Teams coordinating visual content reviews",
            "audience_terms": ["marketing content approval"],
            "interest_reason": "They may need a shared process for reviewing visual assets.",
            "evidence_basis": ["Input: product collects feedback; inference: teams may share that need"],
            "validation_condition": "Verify their reviews fit the product without inventing features.",
            **updates,
        }
    )


@pytest.mark.asyncio
async def test_one_call_saves_reserve_separately_without_model_padding(monkeypatch):
    p = product()
    store = MemoryRuntimeStateStore()
    store.put("product_intake", str(p.id), {"product": p.model_dump(mode="json")})
    calls, options = [], []

    class Provider:
        async def parse(self, messages, response_model):
            calls.append(messages)
            return response_model(
                candidates=[core()],
                audience_expansions=[expansion()],
                expansion_summary="One plausible extension needs validation.",
            )

    def factory(**kwargs):
        options.append(kwargs)
        return Provider()

    monkeypatch.setattr("app.icp_service.get_llm_provider", factory)
    result = await InMemoryICPService(store).generate(p)
    assert len(calls) == 1 and options == [{"max_output_tokens": 4000, "max_retries": 0}]
    assert result.ranked_count == result.generated_count == 1  # only core ICPs, not reserve
    assert result.generator_prompt_version == GENERATOR_PROMPT_VERSION
    assert len(result.audience_expansions) == 1
    assert InMemoryICPService(store).get(p.id) == result
    assert result.icps[0].title == "Freelance designers"
    assert not store.list_namespace("audience_distribution_map")
    assert not store.list_namespace("voice_profile_generation_jobs")

    discovered = []

    class Engine:
        last_attempts = []

        async def discover(self, *, product, icps):
            discovered.extend(icps)
            return []

    async def no_enrich(rows, icps):
        return rows

    monkeypatch.setattr(
        "app.audience_intelligence_service.telegram_participant_research_service.enrich", no_enrich
    )
    intelligence = InMemoryAudienceIntelligenceService(store)
    await intelligence._discover_with_engine(
        p, result, engine=Engine(), top_icp_count=20, merge_existing=False
    )
    assert discovered == result.icps
    assert all(item.title != expansion().title for item in discovered)

    # Changing a reserve hypothesis does not invalidate voice or leak into its source.
    profiles = VoiceProfileService(store)
    before = profiles.source_snapshot(p.model_dump(mode="json"), product_id=p.id)
    row = store.get("icp_generation", str(p.id))
    row["audience_expansions"][0]["title"] = "Another audience hypothesis"
    store.put("icp_generation", str(p.id), row)
    assert fingerprint(profiles.source_snapshot(p.model_dump(mode="json"), product_id=p.id)) == fingerprint(
        before
    )
    assert "Marketing content teams" not in str(before)


@pytest.mark.asyncio
async def test_sparse_product_may_have_one_core_and_no_credible_extensions():
    class Provider:
        calls = 0

        async def parse(self, messages, response_model):
            self.calls += 1
            return response_model(
                candidates=[core()],
                audience_expansions=[],
                expansion_summary="No extension grounded in the supplied offer.",
            )

    provider = Provider()
    result = await ICPEngine(provider).generate(product().model_dump(mode="json"))
    assert provider.calls == 1 and len(result.ranked) == 1
    assert result.audience_expansions == [] and result.expansion_summary


def test_several_supported_core_audiences_are_not_forced_into_one():
    result = ICPEngine(None).rank(
        [core(), core("Event organizers", "Organizers reviewing venues and suppliers")]
    )
    assert len(result.ranked) == 2


def test_reserve_cannot_duplicate_core_or_another_reserve():
    result = ICPEngine(None).rank(
        [core()],
        audience_expansions=[
            expansion(title=core().title, description=core().description),
            expansion(),
            expansion(),
        ],
    )
    assert result.audience_expansions == [expansion()]


@pytest.mark.parametrize(
    "field", ["interest_reason", "evidence_basis", "validation_condition", "audience_terms"]
)
def test_expansion_requires_interest_grounding_findability_and_validation(field):
    data = expansion().model_dump()
    del data[field]
    with pytest.raises(ValidationError):
        AudienceExpansionHypothesis.model_validate(data)


@pytest.mark.asyncio
async def test_provider_failure_is_one_call_and_does_not_invent_expansions():
    class Failure:
        calls = 0

        async def parse(self, messages, response_model):
            self.calls += 1
            raise TimeoutError("unknown outcome")

    provider = Failure()
    result = await ICPEngine(provider).generate(product().model_dump(mode="json"))
    assert provider.calls == 1 and result.generation_source == "local_fallback"
    assert not result.audience_expansions and "unavailable" in result.expansion_summary


@pytest.mark.asyncio
async def test_cached_customer_research_keeps_reserve_and_legacy_payloads_work(monkeypatch):
    p = product()
    store = MemoryRuntimeStateStore()
    store.put("product_intake", str(p.id), {"product": p.model_dump(mode="json")})
    service = CustomerFunnelService(store)
    project = {
        "id": str(uuid4()),
        "product_id": str(p.id),
        "research_product_revision_id": product_revision(p.model_dump(mode="json")),
        "research": {
            "icps": [],
            "audience_expansions": [expansion().model_dump()],
            "expansion_summary": "Reserved, not an active plan",
            "opportunities": [],
        },
    }
    result = service._cached_research(project)
    assert result.audience_expansions == [expansion()]
    del project["research"]["audience_expansions"]
    del project["research"]["expansion_summary"]
    assert service._cached_research(project).audience_expansions == []
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda **kwargs: None)
    generated = (await InMemoryICPService(store).generate(p)).model_dump(mode="json")
    for key in ("audience_expansions", "expansion_summary", "generator_prompt_version"):
        del generated[key]
    restored = ICPGenerationResponse.model_validate(generated)
    assert restored.audience_expansions == [] and restored.generator_prompt_version == "legacy"


def test_model_schema_caps_reserve_without_imposing_a_minimum():
    assert ICPGeneration(candidates=[core()]).audience_expansions == []
    with pytest.raises(ValidationError):
        ICPGeneration(candidates=[core()], audience_expansions=[expansion()] * 5)


@pytest.mark.asyncio
async def test_audience_only_probe_has_one_call_and_restores_settings():
    import importlib.util
    from pathlib import Path

    from app.config import get_settings

    path = Path(__file__).resolve().parents[1] / "tools/audience_expansion_probe.py"
    spec = importlib.util.spec_from_file_location("audience_expansion_probe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    before = get_settings().model_dump()

    class Provider:
        async def parse(self, messages, response_model):
            return response_model(
                candidates=[core()],
                audience_expansions=[expansion()],
                expansion_summary="A distinct related audience to validate",
            )

    result = await module.probe(live=True, provider=Provider())
    assert result["status"] == "GENERATED"
    assert result["model_calls"] == 1 and result["control_model_calls"] == 0
    assert result["production_reads"] == result["production_writes"] == result["search_calls"] == 0
    assert result["automatic_discovery_records"] == result["voice_jobs"] == 0
    assert result["voice_source_unchanged_without_reserve"] is True
    assert get_settings().model_dump() == before
