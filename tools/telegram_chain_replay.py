"""Bounded comparison of saved baseline inputs and a fresh candidate audience.

Runs in separate processes against exact baseline/candidate module trees. Only
candidate ICP generation may call a model (once, max 4000 output tokens).
Writer requests are captured, never generated or published. Blocked stages
remain blocked; this is not a content-quality acceptance test.
"""

import argparse
import asyncio
import copy
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID


class CaptureOnly(BaseException):
    pass


class WriterCapture:
    def __init__(self):
        self.request = None

    async def parse(self, messages, response_model):
        self.request = [dict(role=item.role, content=item.content) for item in messages]
        raise CaptureOnly()


class OnceProvider:
    def __init__(self, provider):
        self.provider = provider
        self.calls = 0
        self.error = None
        self.requests = []
        self.usage = []

    async def parse(self, messages, response_model):
        from app.openai_usage import openai_usage_context

        if self.calls:
            raise RuntimeError("COMPARISON_ONE_CALL_CAP")
        self.calls += 1
        self.requests = [dict(role=item.role, content=item.content) for item in messages]
        try:
            with openai_usage_context("icp_generation", collector=self.usage):
                return await self.provider.parse(messages, response_model)
        except BaseException as exc:
            self.error = type(exc).__name__
            raise


async def replay(raw, *, arm, live=False, provider=None):
    from app.action_drafting import ActionTargetSelector, DistributionActionComposer
    from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
    from app.config import get_settings
    from app.discovery_relevance_learning import DiscoveryRelevanceLearningService
    from app.distribution_execution_service import InMemoryDistributionExecutionService
    from app.distribution_types import DistributionActionType, DistributionPlatform
    from app.icp_service import InMemoryICPService
    from app.llm import get_llm_provider
    from app.project_marketing_memory import ProjectMarketingMemoryService
    from app.runtime_store import MemoryRuntimeStateStore, get_runtime_store
    from app.schemas import ProductProfileView
    from app.voice_profiles import (
        VoiceProfileService,
        fingerprint,
        source_snapshot,
        voice_source_readiness_issues,
    )

    if not get_runtime_store().ephemeral:
        raise RuntimeError("COMPARISON_MEMORY_RUNTIME_REQUIRED")
    store = MemoryRuntimeStateStore()
    product = ProductProfileView.model_validate(raw["product"])
    project_id = UUID(raw["project_id"])
    settings = get_settings()
    # Only safe, explicit settings are copied. Never import credentials from the snapshot.
    for key, value in raw["settings"].items():
        setattr(settings, key, value)
    settings.voice_initial_reservation_enabled = False
    settings.voice_generation_worker_enabled = False
    settings.persisted_voice_writer_enabled = False  # No unseeded legacy voice may be invented.
    store.put("product_intake", str(product.id), {"product": product.model_dump(mode="json")})
    store.put(
        "customer_acquisition_projects",
        str(project_id),
        {
            "id": str(project_id),
            "product_id": str(product.id),
            "understanding_confirmed": raw["project_confirmed"],
        },
    )
    if raw.get("existing_audience"):
        store.put("icp_generation", str(product.id), raw["existing_audience"])
    result = {
        "arm": arm,
        "input_product_hash": fingerprint(raw["product"]),
        "mode": "SAVED_BASELINE_VS_REGENERATED_CANDIDATE",
        "production_release": raw["release"],
        "audience": None,
        "communities": [],
        "writer_requests": [],
        "provider_calls": 0,
        "production_writes": 0,
        "telegram_calls": 0,
        "search_calls": 0,
        "observed_production_settings": raw["settings"],
        "local_overrides": {
            "persisted_voice_writer_enabled": False,
            "voice_initial_reservation_enabled": False,
            "voice_generation_worker_enabled": False,
        },
        "product_intake": {"status": "SHARED_SAVED_CARD", "fresh_url_analysis": False},
    }
    audience = InMemoryICPService(store)
    if arm == "candidate" and live:
        model = provider or get_llm_provider(max_output_tokens=4000, max_retries=0)
        if model is None:
            raise RuntimeError("COMPARISON_REAL_PROVIDER_REQUIRED")
        bounded = OnceProvider(model)
        with patch("app.icp_service.get_llm_provider", return_value=bounded):
            generated = await audience.generate(product)
        result.update(
            provider_calls=bounded.calls, audience_usage=bounded.usage, audience_request=bounded.requests
        )
        if bounded.error or generated.generation_source != "llm":
            return {**result, "status": "INCOMPLETE_PROVIDER_OUTCOME", "error": bounded.error}
        current = generated
        result["audience_source"] = (
            "ONE_REAL_CANDIDATE_CALL" if provider is None else "INJECTED_TEST_PROVIDER"
        )
    else:
        current = audience.get(product.id)
        result["audience_source"] = "SAVED_RECORD_NO_MODEL_CALL"
    result["audience"] = current.model_dump(mode="json")
    profiles = VoiceProfileService(store)
    voice_source = (
        profiles.source_snapshot(product.model_dump(mode="json"), product_id=product.id)
        if arm == "candidate"
        else source_snapshot(product.model_dump(mode="json"))
    )
    issues = voice_source_readiness_issues(voice_source)
    result["voice"] = {
        "source": voice_source,
        "readiness_issues": issues,
        "status": "BLOCKED_INPUT" if issues else "NOT_GENERATED_IN_THIS_BOUNDED_RUN",
    }
    result["profile"] = {
        "status": "BLOCKED_BY_VOICE" if issues else "NOT_GENERATED_IN_THIS_BOUNDED_RUN",
        "actual_readback": "NOT_PERFORMED",
        "images_generated": 0,
        "saved_materials": raw.get("saved_profile_materials", []),
        "saved_stories": raw.get("saved_stories", []),
    }
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        use_default_research_connector=False,
        store=store,
        relevance_learning_service=DiscoveryRelevanceLearningService(store),
    )
    catalog = None
    if arm == "candidate":
        from app.telegram_audience_catalog import TelegramAudienceCatalog

        catalog = TelegramAudienceCatalog(store)
    for community in raw["communities"]:
        meta = copy.deepcopy(community["metadata"])
        latest = community.get("latest_saved_message")
        meta["recent_context"] = [latest] if latest else []
        candidate = SimpleNamespace(title=community["title"], metadata=meta, hits=[])
        judgments = []
        for icp in current.icps[:3]:
            matches = [
                adapter._community_fit(request, candidate) for request in adapter.build_requests(product, icp)
            ]
            judgments.append(
                {
                    "audience": icp.title,
                    "matched": any(item[0] for item in matches),
                    "terms": sorted({term for item in matches for term in item[2]}),
                }
            )
        result["communities"].append(
            {
                "handle": meta.get("handle"),
                "kind": community["kind"],
                "judgments": judgments,
                "assessment": "PRODUCTION_LEXICAL_HELPER_ONLY",
                "semantic_judgment": "NOT_PERFORMED",
                "posting_permission": "NOT_RECHECKED",
                "saved_checked_at": meta.get("source_checked_at"),
            }
        )
        if catalog and meta.get("handle"):
            catalog.record(product.id, meta["handle"], community["title"] or "", meta)
    if catalog and current.icps:
        shortlist = catalog.search(product.id, current.icps[0])
        changed = current.icps[0].model_copy(deep=True, update={"pain": "Another communication pain"})
        second = catalog.search(product.id, changed)
        result["catalog"] = {
            "source_only": True,
            "descriptions_generated": 0,
            "handles": [row["handle"] for row in shortlist],
            "same_after_pain_change": shortlist == second,
            "catalog_match_is_approval": False,
        }
    # Capture one channel and one group using the ordinary target selector/composer.
    # These are diagnostic baseline requests, not paid comment generations.
    selected = []
    for kind in ("CHANNEL", "GROUP"):
        ordered = sorted(
            raw["communities"],
            key=lambda item: (
                item["metadata"].get("handle", "").lower() not in {"a_sfera", "findom_gospoja0"},
                item["metadata"].get("handle", "").lower(),
            ),
        )
        found = next(
            (
                item
                for item in ordered
                if item["kind"] == kind
                and item.get("latest_saved_message")
                and item["metadata"].get("native_research_status") == "VERIFIED"
            ),
            None,
        )
        if found:
            selected.append(found)
    if arm == "candidate":
        result["writer_status"] = "BLOCKED_BY_VOICE" if issues else "NOT_RUN_IN_THIS_BOUNDED_MODE"
    elif raw["settings"].get("persisted_voice_writer_enabled"):
        result["writer_status"] = "NEEDS_EXISTING_VOICE_SNAPSHOT"
    else:
        for community in selected:
            meta = copy.deepcopy(community["metadata"])
            meta["recent_context"] = [community["latest_saved_message"]]
            standalone = community["kind"] == "GROUP"
            meta["action_target_mode"] = "STANDALONE_POST" if standalone else "CHANNEL_COMMENT"
            play = SimpleNamespace(
                action_type=DistributionActionType.STANDALONE_POST
                if standalone
                else DistributionActionType.COMMENT,
                tactic_id="telegram_group_post" if standalone else "telegram_channel_comment",
                selected_identity_id=None,
            )
            opportunity = SimpleNamespace(
                platform=DistributionPlatform.TELEGRAM,
                title=community["title"],
                metadata=meta,
                url=community["url"],
            )
            capture = WriterCapture()
            try:
                target = ActionTargetSelector().select(play, opportunity)
            except ValueError:
                result["writer_requests"].append(
                    {
                        "handle": meta.get("handle"),
                        "surface": meta["action_target_mode"],
                        "status": "SAVED_TARGET_UNAVAILABLE",
                        "messages": None,
                        "generated_text": None,
                    }
                )
                continue
            composer = DistributionActionComposer(
                provider=capture,
                voice_profiles=profiles,
                memory_service=ProjectMarketingMemoryService(store),
                execution_service=InMemoryDistributionExecutionService(store),
            )
            try:
                await composer.compose(
                    product=product, play=play, opportunity=opportunity, target=target, policy=None
                )
            except CaptureOnly:
                pass
            result["writer_requests"].append(
                {
                    "handle": meta.get("handle"),
                    "surface": meta["action_target_mode"],
                    "target": target.__dict__
                    if hasattr(target, "__dict__")
                    else {"url": target.url, "text": target.context_text},
                    "messages": capture.request,
                    "generated_text": None,
                }
            )
        result["writer_status"] = "REQUESTS_CAPTURED_NO_MODEL_CALLS"
    result["status"] = "PARTIAL_COMPARISON_BLOCKED_INPUT" if issues else "BOUNDED_INPUT_COMPARISON_ONLY"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--arm", choices=["baseline", "candidate"], required=True)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    # The process must select exactly one app tree before importing any app module.
    sys.path.insert(0, str(Path(args.root).resolve()))
    if os.environ.get("RUNTIME_STORAGE") != "memory":
        raise RuntimeError("COMPARISON_MEMORY_ENV_REQUIRED")
    raw = json.load(sys.stdin)
    try:
        report = asyncio.run(replay(raw, arm=args.arm, live=args.live))
    except Exception as exc:
        report = {"arm": args.arm, "status": "INCOMPLETE", "error_type": type(exc).__name__}
    print(json.dumps(report, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
