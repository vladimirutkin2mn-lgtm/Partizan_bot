import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def inputs():
    saved = json.loads((ROOT / "docs/context/audits/2026-11-20-chain-preflight.json").read_text())
    cases = json.loads((ROOT / "benchmarks/telegram_comments/2026-11-04/cases.json").read_text())["cases"]
    chosen = [cases[0], next(case for case in cases if case["surface"] == "STANDALONE_POST")]
    return {
        "product": saved["product"],
        "existing_audience": saved["existing_audience"],
        "project_id": "124cdd70-49b0-48b3-aee0-a037dda4bcd0",
        "project_confirmed": True,
        "release": saved["release"],
        "settings": saved["settings"],
        "communities": [
            {
                "title": "FemDom community",
                "url": case["community_url"],
                "canonical_key": f"telegram:test:{case['number']}",
                "kind": "GROUP" if case["surface"] == "STANDALONE_POST" else "CHANNEL",
                "metadata": {
                    "handle": case["community_url"].split("/")[-1],
                    "about": "Сообщество FemDom",
                    "native_research_status": "VERIFIED",
                    "community_fit_pass": True,
                    "surface_capabilities": {"comment": "AVAILABLE", "standalone_post": "AVAILABLE"},
                    "action_target_url": case["target_url"],
                    "action_target_specific": case["surface"] != "STANDALONE_POST",
                    "source_checked_at": "2026-11-04T10:00:00+00:00",
                },
                "latest_saved_message": {
                    "message_id": case["post_id"],
                    "text": case["source_text"],
                    "url": case["source_url"],
                },
            }
            for case in chosen
        ],
    }


class AudienceProvider:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    async def parse(self, messages, response_model):
        self.calls += 1
        if self.fail:
            raise TimeoutError("test outcome")
        return response_model(
            candidates=[
                {
                    "title": "Взрослые, которым интересен FemDom",
                    "description": "Взрослые с интересом к женскому доминированию и тематическим каналам.",
                    "audience_terms": ["FemDom", "женское доминирование"],
                    "communication_hypotheses": [],
                    "dimensions": {"product_fit": 8, "evidence_strength": 7, "ease_of_targeting": 8},
                    "rationale": ["Тема прямо указана в продукте; формат и платное предложение неизвестны."],
                }
            ]
        )


@pytest.mark.asyncio
async def test_candidate_one_provider_call_does_not_bypass_bad_product_or_generate_comments():
    report = await load("telegram_chain_replay").replay(
        inputs(), arm="candidate", live=True, provider=AudienceProvider()
    )
    assert report["provider_calls"] == 1
    assert report["audience_source"] == "INJECTED_TEST_PROVIDER"
    assert report["audience"]["ranked_count"] == 1
    assert report["voice"]["readiness_issues"] == ["PRODUCT_VALUE_NOT_DISTINGUISHED_FROM_CAMPAIGN_BRIEF"]
    assert report["writer_status"] == "BLOCKED_BY_VOICE"
    assert report["writer_requests"] == []
    assert report["catalog"]["same_after_pain_change"] is True
    assert report["production_writes"] == report["telegram_calls"] == 0


@pytest.mark.asyncio
async def test_model_error_is_not_reported_as_successful_fallback():
    provider = AudienceProvider(fail=True)
    report = await load("telegram_chain_replay").replay(
        inputs(), arm="candidate", live=True, provider=provider
    )
    assert provider.calls == 1
    assert report["status"] == "INCOMPLETE_PROVIDER_OUTCOME"
    assert report["audience"] is None


def test_probe_redacts_secrets_and_urls_without_hiding_usage():
    redact = load("telegram_chain_snapshot").redact
    redacted = redact(
        {
            "description": "See https://t.me/+private for details",
            "session": "SECRET",
            "input_tokens": 50,
            "usage": {"output_tokens": 12},
        }
    )
    assert "private" not in json.dumps(redacted) and "SECRET" not in json.dumps(redacted)
    assert redacted["usage"]["output_tokens"] == 12


def test_bundle_contains_only_source_files_and_baseline_code_can_be_selected():
    bundle = load("build_telegram_chain_bundle").build(ROOT)
    assert "__PARTIZAN_SOURCE_BUNDLE__" not in bundle
    assert "DATABASE_URL" in bundle and "RUNTIME_STORAGE" in bundle
    assert "OPENAI_API_KEY=" not in bundle
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools/telegram_chain_replay.py"), "--help"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "--root" in result.stdout


@pytest.mark.asyncio
async def test_three_semantic_checks_reuse_cache_after_pain_change_without_more_calls():
    import copy

    from app.product_revisions import product_revision
    from app.schemas import ProductProfileView

    raw = inputs()
    prototype = raw["communities"][0]
    raw["communities"] = [copy.deepcopy(prototype) for _ in range(3)]
    module = load("telegram_chain_semantic_replay")
    for row, handle in zip(raw["communities"], module.HANDLES, strict=True):
        row["metadata"]["handle"] = handle
    saved = json.loads((ROOT / "docs/context/audits/2026-11-20-chain-comparison.json").read_text())
    audience = next(arm["audience"] for arm in saved["arms"] if arm["arm"] == "candidate")
    audience["product_revision_id"] = product_revision(
        ProductProfileView.model_validate(raw["product"]).model_dump()
    )

    class Judge:
        calls = 0

        async def parse(self, messages, response_model):
            self.calls += 1
            return response_model(
                verdict="DIRECT",
                confidence=0.95,
                rationale="Explicit FemDom interest.",
                evidence=["FemDom"],
                community_audience={
                    "description": "Adults interested in FemDom",
                    "interests": ["FemDom"],
                    "evidence": ["FemDom"],
                    "confidence": 0.95,
                },
            )

    judge = Judge()
    result = await module.compare(raw, audience, provider=judge)
    assert judge.calls == result["provider_calls"] == 3
    assert result["real_provider"] is False
    assert all(row["after_pain_change"] == "CACHED" for row in result["results"])
    assert all(row["neutral_catalog_audience"]["description"] for row in result["results"])
    raw["product"]["description"] += " changed source"
    with pytest.raises(RuntimeError, match="PRODUCT_CHANGED"):
        await module.compare(raw, audience, provider=judge)
    assert judge.calls == 3


@pytest.mark.parametrize("index", [0, 1, 2])
def test_real_semantic_quotes_keep_neutral_catalog_description(index):
    from app.runtime_store import MemoryRuntimeStateStore
    from app.telegram_audience_catalog import TelegramAudienceCatalog

    report = json.loads((ROOT / "docs/context/audits/2026-11-20-chain-semantic.json").read_text())
    # The first audit masked URLs inside a serialized JSON string. Its outer
    # product fragment lost delimiters; this preserved community fragment is
    # still valid and sufficient for literal grounding, without restoring URLs.
    prompt = report["requests"][index]["user"]
    source = json.loads("{" + prompt[prompt.index('"telegram_community"') :])["telegram_community"]
    observed = report["results"][index]
    store = MemoryRuntimeStateStore()
    row = TelegramAudienceCatalog(store).record(
        "product",
        observed["handle"],
        source["title"],
        {
            "about": source["description"],
            "native_research_status": "VERIFIED",
            "recent_context": [{"text": text} for text in source["example_messages"]],
        },
        audience=observed["assessment"]["community_audience"],
    )
    assert row["audience"]["description"] == observed["assessment"]["community_audience"]["description"]
    assert row["audience"]["evidence"]
    assert all(
        clue.casefold()
        in " ".join([source["title"], source["description"], *source["example_messages"]]).casefold()
        for clue in row["audience"]["evidence"]
    )


def test_quoted_fabricated_evidence_cannot_create_catalog_description():
    from app.runtime_store import MemoryRuntimeStateStore
    from app.telegram_audience_catalog import TelegramAudienceCatalog

    row = TelegramAudienceCatalog(MemoryRuntimeStateStore()).record(
        "product",
        "community",
        "Fanfiction",
        {
            "native_research_status": "VERIFIED",
            "about": "A place to discuss books",
        },
        {"description": "FemDom audience", "evidence": ["Title: «FemDom»"]},
    )
    assert row["audience"]["description"] == ""


def test_redacting_nested_json_prompt_keeps_valid_json_and_usage():
    redact = load("telegram_chain_snapshot").redact
    raw = json.dumps(
        {
            "product": {"description": "See https://t.me/+private"},
            "input_tokens": 10,
            "community": "Actual source",
        }
    )
    result = json.loads(redact(raw))
    assert result["input_tokens"] == 10
    assert result["product"]["description"] == "See [URL_REDACTED]"
    assert result["community"] == "Actual source"
