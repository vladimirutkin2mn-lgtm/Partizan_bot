"""First public search gets one concise audience pass and shares the existing ranking."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.audience_audit import _generation
from app.config import get_settings
from app.icp_agent import ICPEngine, ICPGeneration
from app.icp_service import ICP_NAMESPACE, InMemoryICPService
from app.llm import OpenAIResponsesProvider
from app.models import ProductProfileStatus
from app.openai_usage import openai_task_options, openai_usage_context
from app.product_agent import ProductAnalysis
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import ProductProfileView


@pytest.fixture
def product():
    facts = ProductAnalysis(
        name="Orchard", description="A gardening community for urban apple growers.",
        language="Russian and English",
    )
    return ProductProfileView(
        id=uuid4(), status=ProductProfileStatus.CONFIRMED, input_brief=facts.description,
        reference_links=[], telegram_search_languages=["ru", "en"],
        **facts.model_dump(exclude={"clarifications"}),
    )


@pytest.mark.parametrize("preview", [True, False])
async def test_one_call_keeps_model_schema_audit_and_shared_cache(monkeypatch, product, preview):
    import openai

    sent = []
    profile = product.model_dump(mode="json")
    generation = ICPEngine(None)._fallback_generation(profile)

    def parse(**kwargs):
        sent.append(kwargs)
        return SimpleNamespace(
            id="resp_synthetic", model=kwargs["model"], output=[], output_parsed=generation,
            usage=SimpleNamespace(input_tokens=60, output_tokens=210),
        )

    monkeypatch.setattr(get_settings(), "openai_task_models", "icp_generation=gpt-6.1-sol")
    monkeypatch.setattr(get_settings(), "openai_task_reasoning_effort", "icp_generation=high")
    monkeypatch.setattr(openai, "OpenAI", lambda **_: SimpleNamespace(responses=SimpleNamespace(parse=parse)))
    provider = OpenAIResponsesProvider(api_key="unused", model="base-model")
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: provider)
    monkeypatch.setattr("app.icp_service.audience_capture_enabled", lambda *_: True)
    store = MemoryRuntimeStateStore()
    service = InMemoryICPService(store)
    result = await service.get_or_generate(product, preview=preview)
    for mode in (True, False):
        assert await InMemoryICPService(store).get_or_generate(product, preview=mode) == result

    [request] = sent
    assert request["model"] == "gpt-6.1-sol"
    assert request["text_format"] is ICPGeneration
    assert request["reasoning"] == {"effort": "low" if preview else "high"}
    assert result.generated_count == 12
    assert [x.score for x in result.icps] == [
        x.total_score for x in ICPEngine(None).rank(generation.candidates).ranked
    ]
    system, facts = request["input"]
    full_system, full_facts = ICPEngine(None)._build_messages(profile)
    assert facts == full_facts.response_input()
    assert "telegram_search_languages" not in facts["content"]
    if preview:
        assert len(system["content"]) < len(full_system.content)
        assert "exactly 12" in system["content"] and "one phrase in each language" in system["content"]
        assert "Skill: prospecting" in system["content"]
    else:
        assert system == full_system.response_input()
    trace = store.get(ICP_NAMESPACE, str(product.id))["generation_diagnostics"]
    assert trace["source"] == "MODEL" and trace["messages"] == request["input"]
    [call] = trace["calls"]
    assert call["reasoning_effort"] == request["reasoning"]["effort"]
    assert call["model"] == request["model"] and call["output_tokens"] == 210


@pytest.mark.parametrize("preview", [True, False])
async def test_untraced_input_reconstruction_uses_only_the_prompt_variant(monkeypatch, product, preview):
    sent = []

    async def parse(*, messages, response_model):
        sent.append([item.response_input() for item in messages])
        output = ICPEngine(None)._fallback_generation({})
        for item in output.candidates:
            item.rationale = ["Seasonal demand is unverified."]
        return output

    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: SimpleNamespace(parse=parse))
    monkeypatch.setattr("app.icp_service.audience_capture_enabled", lambda *_: False)
    store = MemoryRuntimeStateStore()
    service = InMemoryICPService(store)
    result = await service.get_or_generate(product, preview=preview)
    saved = store.get(ICP_NAMESPACE, str(product.id))
    expected = result.model_dump(mode="json")
    if preview:
        expected["preview_prompt"] = True
    assert saved == expected and service.get(product.id) == result
    report = _generation(saved, product, result)
    assert report["prompt_kind"] == "RECONSTRUCTED" and report["source"] == "UNKNOWN"
    assert report["calls"] == [] and report["duration_ms"] is None
    assert sent == [report["messages"]]


@pytest.mark.parametrize(("model", "configured", "expected"), [
    ("gpt-6.1-sol", "high", "low"),
    ("gpt-6-luna", "xhigh", "low"),
    ("gpt-5.6-luna", "medium", "low"),
    ("gpt-6.1-sol", "low", "low"),
    ("gpt-6.1-sol", "minimal", "minimal"),
    ("gpt-6.1-sol", "none", "none"),
    ("gpt-6.1-sol", "", "low"),
    ("unknown-model", "", None),
    ("unknown-model", "high", "high"),
])
def test_preview_effort_is_scoped_to_supported_models(monkeypatch, model, configured, expected):
    settings = get_settings()
    monkeypatch.setattr(settings, "openai_task_models", "")
    monkeypatch.setattr(
        settings, "openai_task_reasoning_effort", f"icp_generation={configured},preview_scan=high",
    )
    with openai_usage_context("icp_generation"):
        regular = openai_task_options(model)
        assert regular.get("reasoning", {}).get("effort") == (configured or None)
        with openai_usage_context("icp_generation", preview=True):
            observed = openai_task_options(model)
            assert observed["model"] == model
            assert observed.get("reasoning", {}).get("effort") == expected
            assert openai_task_options(model, task="preview_scan")["reasoning"] == {"effort": "high"}
            with openai_usage_context("icp_generation"):
                assert openai_task_options(model) == regular
        assert openai_task_options(model) == regular
