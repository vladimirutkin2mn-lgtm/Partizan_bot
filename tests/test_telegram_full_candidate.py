import importlib.util
import json
import sys
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot():
    raw = json.loads((ROOT / "docs/context/audits/2026-11-21-frozen-control.json").read_text())
    raw["product"]["reference_links"] = ["https://example.com/femdom"]
    for row in raw["communities"]:
        handle = row["metadata"]["handle"]
        row["url"] = f"https://t.me/{handle}"
        if row["latest_saved_message"]:
            row["latest_saved_message"]["url"] = (
                f"https://t.me/{handle}/{row['latest_saved_message']['message_id']}"
            )
    return raw


class Provider:
    async def parse(self, messages, response_model):
        name = response_model.__name__
        if name == "ProductAnalysis":
            return response_model(
                name="FemDom",
                description="Telegram-канал для тех, кому интересен FemDom",
                product_type="Telegram channel",
                language="ru",
                known_audience=["Пользователи Telegram с интересом к FemDom"],
            )
        if name == "ICPGeneration":
            return response_model(
                candidates=[
                    {
                        "title": "Взрослые с интересом к FemDom",
                        "description": "Аудитория женского доминирования",
                        "audience_terms": ["FemDom", "женское доминирование"],
                        "communication_hypotheses": [],
                        "dimensions": {"product_fit": 8, "evidence_strength": 7, "ease_of_targeting": 8},
                        "rationale": ["Тема указана в описании продукта"],
                    }
                ]
            )
        if name == "VoiceProfileDraft":
            return response_model(
                character_summary="An observant, playful conversationalist.",
                default_tone="Calm and lightly teasing",
                speech_traits=["Short sentences", "Concrete details"],
                adaptation_rules=["React to the selected post", "Keep questions specific"],
                style_instruction="React to a concrete detail in the selected post with gentle humour. "
                "Keep the rhythm compact and the language plain. "
                "Avoid fictional personal experience and unsupported product claims.",
                derivation_summary="A thematic audience supports informal, attentive conversation.",
                fact_refs=["product.description"],
                examples=[
                    {
                        "surface": "CHANNEL_COMMENT",
                        "context": "Event invitation",
                        "message": "An event detail",
                    },
                    {
                        "surface": "STANDALONE_POST",
                        "context": "Group discussion",
                        "message": "A small observation",
                    },
                ],
            )
        if name == "ProfilePlanText":
            return response_model(
                display_name="FemDom",
                bio_text="FemDom ↓",
                story_caption="Тема FemDom",
                avatar_prompt="A centered abstract dark red geometric symbol, no text.",
                story_image_prompt="A tall abstract dark red composition with open margins, no text.",
            )
        if name == "AudienceFitJudgment":
            return response_model(
                verdict="DIRECT",
                confidence=0.95,
                rationale="Explicit thematic interest",
                evidence=["госпожу"],
                community_audience={
                    "description": "Thematic community",
                    "interests": ["FemDom"],
                    "evidence": ["госпожу"],
                    "confidence": 0.95,
                },
            )
        if name == "DistributionContentDraft":
            return response_model(
                context_text="A real saved context",
                content_text="Чай тут явно с характером",
                rationale="Specific observation",
                creative_plan={"intent": "Start a conversation", "attention_technique": "Gentle observation"},
            )
        raise AssertionError(name)


class Images:
    calls = 0

    async def generate(self, *, prompt, purpose):
        self.calls += 1
        out = BytesIO()
        Image.new("RGB", (64, 64) if purpose == "avatar" else (64, 112)).save(out, "PNG")
        return out.getvalue(), {"provider": "TEST"}


@pytest.mark.asyncio
async def test_full_candidate_finishes_without_calling_control_or_mutating_snapshot():
    from app.config import get_settings

    settings_before = get_settings().model_dump()
    raw = snapshot()
    original = json.dumps(raw, sort_keys=True)
    images = Images()
    result = await load("telegram_chain_full_candidate").run(
        raw, provider_factory=lambda cap, model: Provider(), image_generator=images
    )
    assert result["status"] == "CANDIDATE_COMPLETE_WITH_FROZEN_CONTROL", result
    assert result["provider_calls"] == 10 and images.calls == 2
    assert result["control_model_calls"] == result["production_writes"] == result["telegram_calls"] == 0
    assert json.dumps(raw, sort_keys=True) == original
    assert get_settings().model_dump() == settings_before
    assert len(result["cases"]) == 4
    for pair in result["cases"]:
        assert pair["candidate"]["creative_plan"]
        assert pair["candidate"]["voice_profile_version_id"]
        assert pair["candidate"]["profile_review_only"] is True
    assert result["stages"]["community_audience"]["findom_gospoja0"]["after_pain_change"] == "CACHED"


@pytest.mark.asyncio
async def test_failed_intake_is_not_fallback_success_or_automatically_retried():
    class Failure:
        calls = 0

        async def parse(self, messages, response_model):
            self.calls += 1
            raise TimeoutError("unknown paid outcome")

    failure = Failure()
    result = await load("telegram_chain_full_candidate").run(
        snapshot(), provider_factory=lambda cap, model: failure, image_generator=Images()
    )
    assert result["status"] == "CANDIDATE_INCOMPLETE"
    assert result["failed_stage"] == "product_intake"
    assert failure.calls == 1 and result["cases"] == []
    assert result["control_model_calls"] == 0


def test_control_reader_filters_other_products_and_excludes_profile_credentials():
    from app.runtime_store import MemoryRuntimeStateStore

    module = load("telegram_chain_control")
    store = MemoryRuntimeStateStore()
    store.put("distribution_experiment", "own", {"product_id": module.PRODUCT, "action_id": "own"})
    store.put("distribution_experiment", "other", {"product_id": "other", "action_id": "other"})
    for key in ("own", "other"):
        store.put("distribution_action", key, {"id": key, "platform": "TELEGRAM", "content_text": key})
    store.put(
        "customer_telegram_profile_snapshot",
        "profile",
        {
            "project_id": module.PROJECT,
            "profile": {"display_name": "Name", "avatar": {"access_hash": "SECRET"}},
        },
    )
    result = module.capture_control(store)
    assert [row["id"] for row in result["actions"]] == ["own"]
    assert "SECRET" not in json.dumps(result)
    assert result["profile_materials"][0]["avatar_present"] is True
