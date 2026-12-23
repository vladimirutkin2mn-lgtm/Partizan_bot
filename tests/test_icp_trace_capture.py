"""Future audience evidence uses the actual generation, never a second model call."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.icp_agent import ICPEngine, ICPGeneration
from app.icp_service import ICP_NAMESPACE, InMemoryICPService
from app.models import ProductProfileStatus
from app.openai_usage import log_openai_usage
from app.product_agent import ProductAnalysis
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import ProductProfileView


@pytest.fixture
def product():
    facts = ProductAnalysis(name="Orchard", description="Growing apples in small gardens")
    return ProductProfileView(
        id=uuid4(), input_brief=facts.description, reference_links=[], status=ProductProfileStatus.CONFIRMED,
        telegram_search_languages=["ru", "en"], **facts.model_dump(exclude={"clarifications"}),
    )


class Provider:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.sent = []
        candidate = ICPEngine(None)._fallback_generation({}).candidates[0]
        self.candidates = [
            candidate.model_copy(update={"title": "Orchard enthusiasts", "rationale": [str(i)]})
            for i in range(12)
        ]

    async def parse(self, messages, response_model):
        assert response_model is ICPGeneration
        self.sent.append([m.response_input() for m in messages])
        response = SimpleNamespace(
            id="resp_internal", model="returned-model", service_tier="default", output=[],
            usage=SimpleNamespace(input_tokens=128, output_tokens=56),
        )
        log_openai_usage(response, options={"model": "requested-model"}, duration_seconds=0.5)
        if self.fail:
            raise RuntimeError("sensitive provider failure")
        return ICPGeneration(candidates=self.candidates)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr("app.icp_service.audience_capture_enabled", lambda *_: True)
    provider = Provider()
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: provider)
    return provider


async def test_capture_keeps_original_candidates_and_prompt_only_in_private_snapshot(
    monkeypatch, product, enabled,
):
    store = MemoryRuntimeStateStore()
    service = InMemoryICPService(store)
    renders = []

    def guidance(_task):
        renders.append("unique guidance")
        return renders[0]

    monkeypatch.setattr("app.icp_agent.render_marketing_guidance", guidance)
    result = await service.generate(product)
    saved = store.get(ICP_NAMESPACE, str(product.id))
    trace = saved.pop("generation_diagnostics")
    assert len(enabled.sent) == len(renders) == 1
    assert trace["messages"] == enabled.sent[0]
    assert "telegram_search_languages" not in trace["messages"][1]["content"]
    assert trace["source"] == "MODEL"
    assert trace["candidates"] == [item.model_dump(mode="json") for item in enabled.candidates]
    assert result.generated_count == 12 and result.ranked_count == 10
    assert result.duplicate_clusters
    assert datetime.fromisoformat(trace["created_at"]).tzinfo == UTC
    assert trace["duration_ms"] >= 0
    [usage] = trace["calls"]
    assert usage["model"] == "returned-model"
    assert usage["duration_ms"] == 500 and usage["input_tokens"] == 128
    assert "resp_internal" not in json.dumps(trace)
    assert saved == result.model_dump(mode="json")
    assert service.get(product.id) == InMemoryICPService(store).get(product.id) == result
    assert "generation_diagnostics" not in result.model_dump()


@pytest.mark.parametrize("failure", [False, True])
async def test_capture_distinguishes_fallback_sources_without_leaking_errors(
    monkeypatch, product, enabled, failure,
):
    store = MemoryRuntimeStateStore()
    if failure:
        enabled.fail = True
    else:
        monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: None)
    await InMemoryICPService(store).generate(product)
    trace = store.get(ICP_NAMESPACE, str(product.id))["generation_diagnostics"]
    assert trace["source"] == ("PROVIDER_ERROR" if failure else "NO_PROVIDER")
    assert trace["messages"] == (enabled.sent[0] if failure else [])
    assert len(trace["calls"]) == int(failure)
    assert len(trace["candidates"]) == 12
    assert "sensitive provider failure" not in json.dumps(trace)


async def test_redacts_private_links_in_both_directions(product, enabled):
    invite = "https://t.me/+syntheticPrivateInvite"
    product.reference_links = [invite]
    enabled.candidates[-1].alternatives.append(invite)
    store = MemoryRuntimeStateStore()
    await InMemoryICPService(store).generate(product)
    trace = store.get(ICP_NAMESPACE, str(product.id))["generation_diagnostics"]
    assert invite in enabled.sent[0][-1]["content"]
    assert "syntheticPrivateInvite" not in json.dumps(trace)
    assert len(trace["messages"]) == 2 and len(trace["candidates"]) == 12


async def test_capture_failure_keeps_ranked_result_but_omits_text(monkeypatch, product, enabled):
    def fail(_):
        raise ValueError("unsafe")

    monkeypatch.setattr("app.icp_agent.redact_audience_data", fail)
    store = MemoryRuntimeStateStore()
    result = await InMemoryICPService(store).generate(product)
    trace = store.get(ICP_NAMESPACE, str(product.id))["generation_diagnostics"]
    assert trace["messages"] == trace["candidates"] == []
    assert trace["source"] == "MODEL" and result.ranked_count == 10
    assert len(enabled.sent) == 1


@pytest.mark.parametrize("initial", [False, True])
async def test_owner_absent_or_changed_during_generation(monkeypatch, product, enabled, initial):
    checks = iter([initial, False])
    monkeypatch.setattr("app.icp_service.audience_capture_enabled", lambda *_: next(checks))
    store = MemoryRuntimeStateStore()
    response = await InMemoryICPService(store).generate(product)
    assert len(enabled.sent) == 1
    assert store.get(ICP_NAMESPACE, str(product.id)) == response.model_dump(mode="json")
