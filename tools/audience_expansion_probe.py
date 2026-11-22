"""One isolated audience call on the previously normalized card; no production reads/writes."""

import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))


async def probe(*, live=False, provider=None):
    from telegram_chain_snapshot import redact

    from app.config import get_settings
    from app.icp_agent import GENERATOR_PROMPT_VERSION, MAX_OUTPUT_TOKENS, ICPEngine
    from app.icp_service import InMemoryICPService
    from app.llm import get_llm_provider
    from app.openai_usage import openai_usage_context
    from app.product_revisions import product_revision
    from app.runtime_store import MemoryRuntimeStateStore, get_runtime_store
    from app.schemas import ProductProfileView
    from app.voice_profiles import VoiceProfileService, fingerprint

    if not get_runtime_store().ephemeral:
        raise RuntimeError("AUDIENCE_PROBE_MEMORY_REQUIRED")
    prior = json.loads((ROOT / "docs/context/audits/2026-11-21-full-chain/chain-full.json").read_text())
    data = dict(prior["stages"]["product_intake"]["output"]["product"])
    # Exact previous normalized facts, only test identity/confirmation metadata change.
    data.update(id=prior["product_control"]["id"], status="CONFIRMED", revision_id=None)
    product = ProductProfileView.model_validate(data)
    store = MemoryRuntimeStateStore()
    store.put("product_intake", str(product.id), {"product": product.model_dump(mode="json")})
    settings = get_settings()
    before = settings.model_copy(deep=True)
    result = {
        "status": "DRY_RUN",
        "created_at": datetime.now(UTC).isoformat(),
        "prompt_version": GENERATOR_PROMPT_VERSION,
        "input": product.model_dump(mode="json"),
        "input_note": "Same normalized facts as 21.11; isolated confirmation; original questions retained",
        "prior_open_questions": prior["stages"]["product_intake"]["output"]["clarifications"],
        "prior_audience": prior["stages"]["audience"]["output"],
        "production_writes": 0,
        "production_reads": 0,
        "telegram_calls": 0,
        "search_calls": 0,
        "model_calls": 0,
        "control_model_calls": 0,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "requests": [],
        "usage": [],
        "source_revision": product_revision(data),
    }

    class Once:
        async def parse(self, messages, response_model):
            if result["model_calls"]:
                raise RuntimeError("AUDIENCE_ONE_CALL_LIMIT")
            result["model_calls"] += 1
            result["requests"] = [{"role": m.role, "content": m.content} for m in messages]
            try:
                with openai_usage_context("icp_generation", product.id, collector=result["usage"]):
                    response = await model.parse(messages, response_model)
                result["raw_model_response"] = response.model_dump(mode="json")
                return response
            except BaseException as exc:
                result["provider_error_type"] = type(exc).__name__
                raise

    try:
        settings.voice_initial_reservation_enabled = settings.voice_generation_worker_enabled = False
        if not live:
            result["requests"] = [
                {"role": m.role, "content": m.content}
                for m in ICPEngine(None)._build_messages(product.model_dump(mode="json"))
            ]
            return redact(result)
        model = provider or get_llm_provider(max_output_tokens=MAX_OUTPUT_TOKENS, max_retries=0)
        if model is None:
            raise RuntimeError("REAL_PROVIDER_REQUIRED")
        with patch("app.icp_service.get_llm_provider", return_value=Once()):
            generated = await InMemoryICPService(store).generate(product)
        result["output"] = generated.model_dump(mode="json")
        result["status"] = (
            "GENERATED"
            if generated.generation_source == "llm" and not result.get("provider_error_type")
            else "FAILED_NO_RETRY_NO_LLM_SUCCESS"
        )
        result["active_for_search"] = [str(item.id) for item in generated.icps]
        result["reserved_for_validation"] = [item.title for item in generated.audience_expansions]
        profiles = VoiceProfileService(store)
        result["voice_audience_input"] = profiles.audience_portraits(data, product_id=product.id)
        source = profiles.source_snapshot(data, product_id=product.id)
        row = store.get("icp_generation", str(product.id))
        row["audience_expansions"] = []
        store.put("icp_generation", str(product.id), row)
        result["voice_source_unchanged_without_reserve"] = fingerprint(source) == fingerprint(
            profiles.source_snapshot(data, product_id=product.id)
        )
        result["automatic_discovery_records"] = len(store.list_namespace("audience_distribution_map"))
        result["voice_jobs"] = len(store.list_namespace("voice_profile_generation_jobs"))
        return redact(result)
    except Exception as exc:
        result.update(status="FAILED_NO_RETRY", error_type=type(exc).__name__)
        return redact(result)
    finally:
        for name in type(settings).model_fields:
            setattr(settings, name, getattr(before, name))


if __name__ == "__main__":
    print(json.dumps(asyncio.run(probe(live="--live" in sys.argv)), ensure_ascii=False))
