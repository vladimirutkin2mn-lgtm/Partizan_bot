"""Three bounded semantic checks reusing the already generated candidate portrait."""

import asyncio
import json
import sys
from pathlib import Path

HANDLES = ("bizarreclubmsk", "poiskfanfikov", "findom_gospoja0")


async def compare(raw, generated, provider=None):
    from app.config import get_settings
    from app.llm import LLMMessage, OpenAIResponsesProvider
    from app.openai_usage import openai_usage_context
    from app.product_revisions import product_revision
    from app.runtime_store import MemoryRuntimeStateStore, get_runtime_store
    from app.schemas import ICPGenerationResponse, ProductProfileView
    from app.telegram_audience_catalog import TelegramAudienceCatalog
    from app.telegram_audience_semantic_fit import AudienceFitJudgment, TelegramAudienceSemanticFit

    if not get_runtime_store().ephemeral:
        raise RuntimeError("COMPARISON_MEMORY_RUNTIME_REQUIRED")
    product = ProductProfileView.model_validate(raw["product"])
    audience = ICPGenerationResponse.model_validate(generated)
    if audience.product_revision_id != product_revision(product.model_dump(mode="json")):
        raise RuntimeError("CANDIDATE_AUDIENCE_PRODUCT_CHANGED")
    portrait = audience.icps[0]
    settings = get_settings()
    real_provider = provider is None
    provider = provider or OpenAIResponsesProvider(
        api_key=settings.openai_api_key,
        model=settings.telegram_audience_semantic_model,
        max_output_tokens=900,
        max_retries=0,
    )
    store = MemoryRuntimeStateStore()
    calls, usage, requests = [], [], []

    async def judge(system, prompt):
        if len(calls) >= 3:
            raise RuntimeError("SEMANTIC_THREE_CALL_CAP")
        calls.append(len(calls) + 1)
        requests.append({"system": system, "user": prompt})
        with openai_usage_context("telegram_audience_fit", product.id, collector=usage):
            return await provider.parse(
                [LLMMessage(role="system", content=system), LLMMessage(role="user", content=prompt)],
                AudienceFitJudgment,
            )

    semantic = TelegramAudienceSemanticFit(store=store, judge=judge, enabled=True, daily_max=3)
    results = []
    for handle in HANDLES:
        community = next(
            (row for row in raw["communities"] if str(row["metadata"].get("handle") or "").lower() == handle),
            None,
        )
        if not community:
            results.append({"handle": handle, "status": "NO_SAVED_COMMUNITY"})
            continue
        metadata = dict(community["metadata"])
        metadata["recent_context"] = (
            [community["latest_saved_message"]] if community.get("latest_saved_message") else []
        )
        kwargs = dict(
            product=product, icp=portrait, handle=handle, title=community["title"], metadata=metadata
        )
        result = await semantic.evaluate(**kwargs)
        if result.get("status") == "PROVIDER_ERROR":
            results.append({"handle": handle, **result})
            break
        changed = portrait.model_copy(deep=True, update={"pain": "Another communication hypothesis"})
        reused = await semantic.evaluate(**{**kwargs, "icp": changed})
        catalog = TelegramAudienceCatalog(store).get(product.id, handle)
        results.append(
            {
                "handle": handle,
                "assessment": result,
                "after_pain_change": reused["status"],
                "neutral_catalog_audience": (catalog or {}).get("audience"),
                "native_checked_at": metadata.get("source_checked_at"),
            }
        )
    return {
        "status": "SEMANTIC_SAVED_SNAPSHOT_COMPARISON",
        "real_provider": real_provider,
        "provider_calls": len(calls),
        "maximum_calls": 3,
        "max_output_tokens_per_call": 900,
        "results": results,
        "usage": usage,
        "requests": requests,
        "adapter_model_label": "TEST_JUDGE (injected bounded real provider)",
        "actual_model_source": "usage[].model",
        "production_flag_changed": False,
        "production_writes": 0,
        "telegram_calls": 0,
        "new_audience_generation_calls": 0,
        "fresh_native_read": False,
    }


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    raw = json.load(sys.stdin)
    previous = json.loads((root / "docs/context/audits/2026-11-20-chain-comparison.json").read_text())
    audience = next(arm["audience"] for arm in previous["arms"] if arm["arm"] == "candidate")
    print(json.dumps(asyncio.run(compare(raw, audience)), ensure_ascii=False))


if __name__ == "__main__":
    main()
