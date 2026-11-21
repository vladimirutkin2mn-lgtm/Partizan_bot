"""A fresh candidate experiment; control is immutable saved output, never regenerated."""

import asyncio
import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
MAX_TEXT_CALLS = 10  # intake + audience + voice + profile + 2 fit checks + 4 writers


class CallLedger:
    def __init__(self, factory):
        self.factory = factory
        self.rows = []

    def provider(self, stage, task, cap=4000, model=None):
        ledger = self

        class Once:
            used = False

            async def parse(self, messages, response_model):
                from app.openai_usage import openai_usage_context

                if self.used or len(ledger.rows) >= MAX_TEXT_CALLS:
                    raise RuntimeError("EXPERIMENT_CALL_CAP")
                self.used = True
                row = {
                    "stage": stage,
                    "task": task,
                    "max_output_tokens": cap,
                    "schema": response_model.__name__,
                    "requests": [{"role": m.role, "content": m.content} for m in messages],
                    "usage": [],
                }
                ledger.rows.append(row)
                try:
                    with openai_usage_context(task, collector=row["usage"]):
                        result = await ledger.factory(cap, model).parse(messages, response_model)
                    row["response"] = result.model_dump(mode="json")
                    row["status"] = "RETURNED"
                    return result
                except BaseException as exc:
                    row.update(status="OUTCOME_UNKNOWN_NO_RETRY", error_type=type(exc).__name__)
                    raise

        return Once()


def comparison_cases(raw):
    """Two exact stored production targets plus two archived v18.6 targets."""
    cases = []
    for handle in ("a_sfera", "findom_gospoja0"):
        community = next(row for row in raw["communities"] if row["metadata"].get("handle") == handle)
        saved = sorted(
            [row for row in raw["control"]["previews"] if row.get("handle") == handle],
            key=lambda row: row.get("reviewed_at", ""),
        )[-1]
        if saved.get("post_id") and saved["post_id"] != community["latest_saved_message"]["message_id"]:
            raise ValueError("STORED_CONTROL_TARGET_CONTEXT_MISMATCH")
        cases.append(
            {
                "case": f"stored_{handle}",
                "handle": handle,
                "community": community,
                "surface": saved["surface"],
                "control": saved,
                "post": community["latest_saved_message"],
                "control_origin": "PRODUCTION_SAVED_RECORD",
            }
        )
    archive = json.loads((ROOT / "benchmarks/telegram_comments/2026-11-09/blind_review.json").read_text())
    rerun = json.loads((ROOT / "benchmarks/telegram_comments/2026-11-09/rerun_examples_v1.json").read_text())
    for index in (0, 6):
        post = archive["posts"][index]
        handle = post["community_url"].rsplit("/", 1)[-1]
        community = next(row for row in raw["communities"] if row["metadata"].get("handle") == handle)
        cases.append(
            {
                "case": f"v18_6_{handle}",
                "handle": handle,
                "community": community,
                "surface": post["surface"],
                "control": rerun["posts"][index],
                "control_origin": "ARCHIVED_PRODUCTION_WRITER_CONFIGURATION_NOT_RUNTIME_RECORD",
                "control_date": rerun["date"],
                "control_model": rerun["model"],
                "post": {
                    "message_id": int(post["url"].rsplit("/", 1)[-1]),
                    "text": post["text"],
                    "url": post["url"],
                    "source_read_at": "2026-11-09",
                },
            }
        )
    return cases


async def _run(raw, *, provider_factory=None, image_generator=None):
    from app.action_drafting import ActionTargetSelector, DistributionActionComposer
    from app.config import get_settings
    from app.distribution_execution_service import InMemoryDistributionExecutionService
    from app.distribution_types import DistributionActionType, DistributionPlatform
    from app.icp_service import InMemoryICPService
    from app.llm import LLMMessage, OpenAIResponsesProvider
    from app.models import ProductProfileStatus
    from app.product_agent import ProductIntakeAgent
    from app.product_intake import InMemoryProductIntakeService
    from app.product_revisions import product_revision
    from app.project_marketing_memory import ProjectMarketingMemoryService
    from app.runtime_store import MemoryRuntimeStateStore, get_runtime_store
    from app.schemas import ProductCreateRequest
    from app.telegram_audience_catalog import TelegramAudienceCatalog
    from app.telegram_audience_semantic_fit import AudienceFitJudgment, TelegramAudienceSemanticFit
    from app.telegram_profile_generation import (
        ASSET_NAMESPACE,
        OpenAITelegramProfileImages,
        TelegramProfileGenerationService,
    )
    from app.telegram_writer_examples import writer_examples
    from app.voice_profiles import VoiceProfileService, voice_source_readiness_issues

    if not get_runtime_store().ephemeral:
        raise RuntimeError("EXPERIMENT_MEMORY_RUNTIME_REQUIRED")
    settings = get_settings()
    for key, value in raw["settings"].items():
        setattr(settings, key, value)
    settings.voice_initial_reservation_enabled = False
    settings.voice_generation_worker_enabled = False
    settings.persisted_voice_writer_enabled = True  # candidate-only reviewed draft chain
    settings.telegram_writer_examples_path = str(ROOT / "ops/femdom/telegram_writer_examples_v1.json")
    if not raw["writer_examples_configured"]:
        raise ValueError("EXPERIMENT_EXPECTS_EXISTING_EXAMPLES_CONFIGURATION")
    factory = provider_factory or (
        lambda cap, model: OpenAIResponsesProvider(
            api_key=settings.openai_api_key,
            model=model or settings.llm_model,
            max_output_tokens=cap,
            max_retries=0,
        )
    )
    ledger = CallLedger(factory)
    store = MemoryRuntimeStateStore()
    project_id, product_id = UUID(raw["project_id"]), UUID(raw["product"]["id"])
    cases = comparison_cases(raw)
    result = {
        "status": "IN_PROGRESS",
        "control": raw["control"],
        "calls": ledger.rows,
        "control_model_calls": 0,
        "production_writes": 0,
        "telegram_calls": 0,
        "source_fetches": 0,
        "new_search_calls": 0,
        "account_mutations": 0,
        "publications": 0,
        "settings": raw["settings"],
        "max_text_calls": MAX_TEXT_CALLS,
        "candidate_overrides": {
            "persisted_voice_writer_enabled": True,
            "voice_initial_reservation_enabled": False,
            "voice_generation_worker_enabled": False,
        },
        "cases": [],
        "images": {},
        "stages": {},
    }
    stages = result["stages"]
    step = "product_intake"
    try:
        # Run ordinary intake. Only identifiers and experimental confirmation metadata
        # differ; no product facts are inserted manually to pass later gates.
        intake_provider = ledger.provider(step, "product_intake")
        intake = InMemoryProductIntakeService(ProductIntakeAgent(intake_provider), store)
        draft = await intake.create_draft(
            ProductCreateRequest(
                brief=raw["product"].get("input_brief") or raw["product"]["description"],
                reference_links=raw["product"].get("reference_links", []),
            )
        )
        if ledger.rows[-1].get("status") != "RETURNED":
            raise RuntimeError("INTAKE_FALLBACK_IS_NOT_LLM_SUCCESS")
        stages[step] = {
            "input": {
                "brief": raw["product"].get("input_brief") or raw["product"]["description"],
                "reference_links": raw["product"].get("reference_links", []),
            },
            "output": draft.model_dump(mode="json"),
            "url_content": "NOT_FETCHED_PRIVATE_SOURCE",
        }
        # Research simulates the review transition. Questions are retained unanswered;
        # this is not a claim that the newly normalized card was founder-approved.
        product = draft.product.model_copy(
            update={"id": product_id, "status": ProductProfileStatus.CONFIRMED, "revision_id": None}
        )
        product = product.model_copy(
            update={"revision_id": product_revision(product.model_dump(mode="json"))}
        )
        stages[step]["confirmation"] = "SIMULATED_IN_ISOLATED_RESEARCH_NOT_FOUNDER_APPROVAL"
        stages[step]["unanswered_questions"] = draft.model_dump(mode="json").get("clarifications", [])
        store.put("product_intake", str(product_id), {"product": product.model_dump(mode="json")})
        store.put(
            "customer_acquisition_projects",
            str(project_id),
            {"id": str(project_id), "product_id": str(product_id), "understanding_confirmed": True},
        )
        step = "audience"
        audience_provider = ledger.provider(step, "icp_generation")
        with patch("app.icp_service.get_llm_provider", return_value=audience_provider):
            audience = await InMemoryICPService(store).generate(product)
        stages[step] = {
            "input_product_revision": product.revision_id,
            "output": audience.model_dump(mode="json"),
        }
        if audience.generation_source != "llm" or ledger.rows[-1].get("status") != "RETURNED":
            raise RuntimeError("AUDIENCE_FALLBACK_IS_NOT_LLM_SUCCESS")
        step = "voice"
        voices = VoiceProfileService(store)
        source = voices.source_snapshot(product.model_dump(mode="json"), product_id=product_id)
        stages[step] = {"input": source, "readiness_issues": voice_source_readiness_issues(source)}
        if stages[step]["readiness_issues"]:
            raise ValueError("VOICE_PRODUCT_READINESS_FAILED")
        job = voices.reserve_initial(
            project_id=project_id, product_id=product_id, product_data=product.model_dump(mode="json")
        )
        voice = await voices.generate_reserved(
            job.id,
            provider=ledger.provider(step, "voice_profile_generate"),
            allow_llm_call=True,
            activate_initial=True,
        )
        stages[step]["output"] = voice.model_dump(mode="json")
        step = "profile"
        links = raw["product"].get("reference_links") or []
        if not links:
            raise ValueError("NO_EXISTING_PRODUCT_CTA")
        profiles = TelegramProfileGenerationService(store)
        plan = profiles.reserve(project_id=project_id, product_id=product_id, cta_url=links[0])
        plan = await profiles.generate(
            project_id=project_id,
            product_id=product_id,
            plan_id=plan["id"],
            provider=ledger.provider(step, "telegram_profile_plan", 1600),
            allow_llm_call=True,
        )
        stages[step] = {"output": plan, "observed_profile": "NOT_READ_NOT_CHANGED"}
        step = "profile_images"
        images = image_generator or OpenAITelegramProfileImages(
            api_key=settings.openai_api_key,
            model=settings.creative_image_model,
            quality=settings.creative_image_quality,
        )
        try:
            stages[step] = await profiles.generate_assets(
                project_id=project_id,
                product_id=product_id,
                plan_id=plan["id"],
                generator=images,
                allow_image_calls=True,
            )
        except Exception as exc:
            stages[step] = {"status": "FAILED_NO_RETRY", "error_type": type(exc).__name__}
        for purpose in ("avatar", "story"):
            asset = store.get(ASSET_NAMESPACE, f"{plan['id']}:{purpose}")
            if asset:
                result["images"][purpose] = asset
        step = "community_audience"
        assessments = {}
        for handle in ("a_sfera", "findom_gospoja0"):
            community = next(row for row in raw["communities"] if row["metadata"].get("handle") == handle)
            meta = copy.deepcopy(community["metadata"])
            meta["recent_context"] = (
                [community["latest_saved_message"]] if community["latest_saved_message"] else []
            )
            judge_provider = ledger.provider(
                f"fit_{handle}", "telegram_audience_fit", 1200, settings.telegram_audience_semantic_model
            )

            async def judge(system, prompt, provider=judge_provider):
                return await provider.parse(
                    [LLMMessage(role="system", content=system), LLMMessage(role="user", content=prompt)],
                    AudienceFitJudgment,
                )

            fit = TelegramAudienceSemanticFit(store=store, judge=judge, enabled=True, daily_max=2)
            kwargs = {
                "product": product,
                "icp": audience.icps[0],
                "handle": handle,
                "title": community["title"],
                "metadata": meta,
            }
            assessment = await fit.evaluate(**kwargs)
            changed = audience.icps[0].model_copy(update={"pain": "A different purchase trigger"})
            reused = await fit.evaluate(**{**kwargs, "icp": changed})
            assessments[handle] = {
                "assessment": assessment,
                "after_pain_change": reused["status"],
                "catalog": TelegramAudienceCatalog(store).get(product_id, handle),
                "manual_fit_from_saved_data": meta.get("community_fit_reason"),
                "source_checked_at": meta.get("source_checked_at"),
            }
        stages[step] = assessments
        step = "writer"
        examples = writer_examples(product_id)
        if not examples:
            raise ValueError("EXAMPLES_NOT_LOADED")
        result["examples_version"] = examples.version
        composer = DistributionActionComposer(
            memory_service=ProjectMarketingMemoryService(store),
            voice_profiles=voices,
            execution_service=InMemoryDistributionExecutionService(store),
        )
        for case in cases:
            community, post = case["community"], case["post"]
            standalone = case["surface"] == "STANDALONE_POST"
            meta = copy.deepcopy(community["metadata"])
            meta["recent_context"] = [post] if post else []
            root = f"https://t.me/{case['handle']}"
            meta.update(
                action_target_mode=case["surface"],
                action_target_specific=not standalone,
                action_target_url=root if standalone else post["url"],
            )
            opportunity = SimpleNamespace(
                platform=DistributionPlatform.TELEGRAM, title=community["title"], metadata=meta, url=root
            )
            play = SimpleNamespace(
                action_type=DistributionActionType.STANDALONE_POST
                if standalone
                else DistributionActionType.COMMENT,
                tactic_id="telegram_group_post" if standalone else "telegram_channel_comment",
                selected_identity_id=None,
            )
            pair = {key: value for key, value in case.items() if key != "community"}
            pair["community_about"] = meta.get("about")
            pair["audience_assessment"] = assessments[case["handle"]]["assessment"]
            pair["send_eligible"] = False  # archive replay, not a live preflight
            result["cases"].append(pair)
            try:
                target = ActionTargetSelector().select(play, opportunity)
                pair["selected_target"] = {
                    "url": target.url,
                    "context_text": target.context_text,
                    "source": target.source,
                    "register": target.group_register_excerpt,
                }
                composer._provider = ledger.provider(case["case"], "action_auto_prepare")
                output = await composer.compose(
                    product=product,
                    play=play,
                    opportunity=opportunity,
                    target=target,
                    policy=None,
                    project_id=project_id,
                    profile_review_plan_id=plan["id"],
                )
                pair["candidate"] = output.model_dump(mode="json")
                pair["status"] = "GENERATED_REVIEW_ONLY"
            except Exception as exc:
                pair.update(status="FAILED_NO_RETRY", error_type=type(exc).__name__)
        result["status"] = (
            "CANDIDATE_COMPLETE_WITH_FROZEN_CONTROL"
            if all(row.get("candidate") for row in result["cases"]) and len(result["cases"]) == 4
            else "CANDIDATE_INCOMPLETE"
        )
    except Exception as exc:
        result.update(status="CANDIDATE_INCOMPLETE", failed_stage=step, error_type=type(exc).__name__)
    result["provider_calls"] = len(ledger.rows)
    result["image_calls"] = sum(asset.get("provider_calls", 0) for asset in result["images"].values())
    return result


async def run(raw, *, provider_factory=None, image_generator=None):
    from app.config import get_settings

    settings = get_settings()
    before = {name: copy.deepcopy(getattr(settings, name)) for name in type(settings).model_fields}
    try:
        return await _run(raw, provider_factory=provider_factory, image_generator=image_generator)
    finally:
        for name, value in before.items():
            setattr(settings, name, value)


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    print(json.dumps(asyncio.run(run(json.load(sys.stdin))), ensure_ascii=False))
