"""Bounded saved-registry production run; never search for peers, join or publish."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import Counter
from datetime import UTC, datetime
from uuid import UUID

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.config import get_settings
from app.icp_service import icp_service
from app.product_intake import product_intake_service
from app.runtime_store import get_runtime_store
from app.telegram_audience_semantic_fit import AUDIENCE_FIT_BUDGET_NAMESPACE
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_opportunity_preflight import telegram_opportunity_preflight_service

RELEASE = "6e8f830b90ab7b1351b260ce1b78eab04ff00d2e"
PRODUCT = UUID("52d7e59e-5ac5-4363-b829-c93e33e48272")
PROJECT = UUID("124cdd70-49b0-48b3-aee0-a037dda4bcd0")


async def run(report):
    if os.environ.get("PARTIZAN_RELEASE_SHA") != RELEASE:
        raise RuntimeError("RELEASE_MISMATCH")
    store = get_runtime_store()
    project_before = store.get("customer_acquisition_projects", str(PROJECT)) or {}
    assert str(project_before.get("product_id")) == str(PRODUCT)
    mandate_before = store.get("growth_mandate", str(PRODUCT))
    settings = get_settings()
    report["semantic_enabled"] = settings.telegram_audience_semantic_enabled
    report["semantic_model"] = settings.telegram_audience_semantic_model
    product = product_intake_service.get_product(PRODUCT)
    icps = icp_service.get(PRODUCT).icps
    report["icp_count"] = len(icps)
    registry = TelegramCommunityRegistry(store)

    def states():
        rows = []
        for row in registry.list_for_product(PRODUCT):
            m = registry.hydrate_metadata(row)
            rows.append(
                {
                    "handle": str(m.get("handle") or "").casefold(),
                    "decision": m.get("audience_decision"),
                    "reason": m.get("community_fit_reason"),
                    "raw_confirmed": (row.get("audience_fit") or {}).get("confirmed") is True,
                }
            )
        return sorted(rows, key=lambda r: r["handle"])

    def map_rows():
        mapping = store.get("audience_distribution_map", str(PRODUCT)) or {}
        return [{"id":o.get("id"),"icp_id":o.get("icp_id"),"key":o.get("canonical_key"),"handle":(o.get("metadata") or {}).get("handle"),"entity_id":(o.get("metadata") or {}).get("telegram_entity_id"),"target":(o.get("metadata") or {}).get("action_target_url")} for o in mapping.get("opportunities",[]) if (o.get("metadata") or {}).get("handle") in {"a_sfera","bizarreclubmsk"}]
    report["map_before"] = map_rows()
    report["before"] = states()
    adapter = CommunityFirstTelegramDiscoveryAdapter(store=store)
    actual = adapter._research_connector
    inspections, evaluations, seen, fresh = [], [], set(), {}
    report["inspections"], report["evaluations"] = inspections, evaluations

    class ObservedResearch:
        async def inspect_known(self, handles):
            return await self.inspect(handles, "CONTEXT_4", actual.inspect_known)

        async def inspect_latest_known(self, handles):
            return await self.inspect(handles, "LATEST_1", actual.inspect_latest_known)

        async def inspect(self, handles, mode, method):
            seen.update(h.casefold() for h in handles)
            event = {"mode": mode, "handles": handles}
            inspections.append(event)
            try:
                results = await method(handles)
                event["statuses"] = {r.handle: r.status for r in results}
                return results
            except Exception as exc:
                event["error_type"] = type(exc).__name__
                raise

        async def discover(self, **kwargs):
            raise RuntimeError("NEW_PEER_SEARCH_FORBIDDEN_IN_THIS_RUN")

    adapter._research_connector = ObservedResearch()
    evaluate = adapter._semantic_fit.evaluate

    async def observed_evaluate(**kwargs):
        result = await evaluate(**kwargs)
        evaluations.append(
            {
                "handle": kwargs["handle"],
                "cache_only": kwargs.get("cache_only", False),
                "status": result.get("status"),
                "verdict": result.get("verdict"),
                "direct_fit": result.get("direct_fit"),
                "rejected_fit": result.get("rejected_fit"),
            }
        )
        return result

    adapter._semantic_fit.evaluate = observed_evaluate

    def budget():
        day = datetime.now(UTC).date().isoformat()
        return sum(
            row.get("product_id") == str(PRODUCT) and row.get("date") == day
            for row in store.list_namespace(AUDIENCE_FIT_BUDGET_NAMESPACE)
        )

    report["budget_before"] = budget()
    try:
        for _ in range(14):
            candidates = await adapter.refresh_registered(product, icps)
            for candidate in candidates:
                m = candidate.metadata
                if m.get("registry_refresh_status") == "VERIFIED":
                    fresh[str(m.get("handle") or "").casefold()] = m
            current = states()
            eligible = {
                str(registry.hydrate_metadata(row).get("handle") or "").casefold()
                for row in registry.list_for_product(PRODUCT)
                if registry.hydrate_metadata(row).get("audience_decision") != "REJECTED"
                and not any(str(source.get("access_state") or "").upper() == "JOIN_REQUIRED"
                            for source in (registry.hydrate_metadata(row), row.get("metadata") or {}))
            } - {""}
            blocked = research_flood_wait_until(store)
            if blocked:
                report["blocked_until"] = blocked.isoformat()
                break
            if eligible <= seen:
                break
        report["targets"] = []
        for handle, m in fresh.items():
            if not m.get("community_fit_pass") or not m.get("action_target_url"):
                continue
            result = await telegram_opportunity_preflight_service.check_target(
                PROJECT,
                m["action_target_url"],
                m.get("action_target_mode") or "CHANNEL_COMMENT",
            )
            report["targets"].append(
                {"handle": handle, "url": m["action_target_url"], **result.public_dict()}
            )
        from app.distribution_execution_service import distribution_execution_service as execution
        report["drafts"] = []
        fresh_urls = {row["url"] for row in report["targets"]}
        for experiment in execution.list_experiments(PRODUCT):
            if experiment.action_id is None:
                continue
            action = execution.get_action(experiment.action_id)
            if str(action.target_url) in fresh_urls:
                report["drafts"].append({"id":str(action.id),"target":str(action.target_url),"status":action.status.value,"chars":len(action.content_text or "")})
        report["map_after"] = map_rows()
        report["status"] = "SAVED_REGISTRY_RUN_COMPLETE"
        await prepare_one(report, store, product)
        report["safe_semantic_errors"] = [
            {k:row.get(k) for k in ("handle","checked_at","status","category","error_phase","retryable","http_status")}
            for row in store.list_namespace("telegram_audience_semantic_diagnostic_v1")
            if row.get("product_id")==str(PRODUCT) and row.get("status")=="PROVIDER_ERROR"
        ]
    finally:
        report["after"] = states()
        report["counts"] = dict(Counter(r["decision"] for r in report["after"]))
        report["budget_after"] = budget()
        report["unique_inspected"] = len(seen)
        project_after = store.get("customer_acquisition_projects", str(PROJECT)) or {}
        report["channel_settings_unchanged"] = project_after.get("channel_preferences") == project_before.get(
            "channel_preferences"
        )
        report["mandate_unchanged"] = store.get("growth_mandate", str(PRODUCT)) == mandate_before


async def prepare_one(report, store, product):
    import hashlib
    from app.audience_intelligence_service import audience_intelligence_service as audience
    from app.action_drafting import distribution_action_drafting_service as drafting
    from app.distribution_control_plane_service import distribution_control_plane_service as control
    from app.distribution_execution_service import distribution_execution_service as execution
    from app.customer_telegram_rollout import _generate_exact_play
    from app.distribution_types import DistributionPlatform, DistributionActionType
    from app.autonomous_opportunity_refresh import autonomous_opportunity_refresh_service as refresh
    from app.autonomous_growth import AutonomousGrowthSweepService
    from app.database_advisory_lock import postgres_session_advisory_lock
    from app.autonomous_controlled_growth import AUTONOMOUS_GROWTH_ADVISORY_LOCK_KEY
    from app.distribution_growth_manager_service import distribution_growth_manager_service as manager
    from app.autonomy_overview import autonomy_overview_service
    def digest(v): return hashlib.sha256(json.dumps(v,sort_keys=True,default=str).encode()).hexdigest()
    old = {}
    for e in execution.list_experiments(PRODUCT):
        old[str(e.id)]=digest([e.model_dump(mode="json"),execution.get_action(e.action_id).model_dump(mode="json")])
    dist=audience.get(PRODUCT)
    matches=[o for o in dist.opportunities if str(o.metadata.get("handle") or "").casefold()=="a_sfera"]
    assert len(matches)==1, "ASFERA_CARD_NOT_UNIQUE"
    opp=matches[0]
    target=opp.metadata.get("action_target_url")
    assert target and str(target).startswith("https://t.me/a_sfera/"), "NO_FRESH_ASFERA_TARGET"
    pre=await telegram_opportunity_preflight_service.check_target(PROJECT,target,"CHANNEL_COMMENT")
    report["draft_preflight"]={"target":target,**pre.public_dict()}
    assert pre.status=="READY", "ASFERA_NOT_READY"
    await refresh._apply_comment_preflight_to_distribution(PROJECT,dist.model_copy(update={"opportunities":[opp],"opportunity_count":1}),{refresh._preflight_key(target,"CHANNEL_COMMENT"):pre})
    dist=audience.get(PRODUCT)
    opp=next(o for o in dist.opportunities if o.id==opp.id)
    ids=[i for i in control.list_identities(DistributionPlatform.TELEGRAM) if str(i.profile_config.get("customer_project_id"))==str(PROJECT) and i.status.value=="ACTIVE"]
    assert len(ids)==1,"IDENTITY_NOT_UNIQUE"
    project=store.get("customer_acquisition_projects",str(PROJECT))
    assert (project.get("channel_preferences") or {}).get("TELEGRAM") in ("OFF","RESEARCH_ONLY"), "UNEXPECTED_CHANNEL_MODE"
    assert (store.get("growth_mandate",str(PRODUCT)) or {}).get("status")!="ACTIVE", "ACTIVE_MANDATE_NOT_ALLOWED"
    with postgres_session_advisory_lock(AUTONOMOUS_GROWTH_ADVISORY_LOCK_KEY) as acquired:
        assert acquired,"WORKER_BUSY"
        existing=[]
        for e in execution.list_experiments(PRODUCT):
            a=execution.get_action(e.action_id)
            if str(a.target_url)==target and a.distribution_identity_id==ids[0].id:
                existing.append((e,a))
        if existing:
            assert len(existing)==1 and existing[0][1].status.value=="PREPARED", "EXISTING_TARGET_REQUIRES_RECONCILIATION"
            experiment,action=existing[0]
            report["draft_reused"]=True
        else:
            play=_generate_exact_play(product,dist,ids[0],opp)
            sweep=AutonomousGrowthSweepService(store=store)
            pending_opps=sweep._pending_opportunity_ids(PRODUCT)
            pending_plays=sweep._pending_play_ids(PRODUCT)
            portfolio=manager.portfolio(PRODUCT,max_items=12,allowed_platforms=[DistributionPlatform.TELEGRAM],allowed_actions=[DistributionActionType.COMMENT],excluded_play_ids=pending_plays,excluded_telegram_opportunity_ids=pending_opps)
            report["draft_eligibility"]={"pending_opportunity_block":opp.id in pending_opps,"portfolio_contains_asfera":any(i.play.id==play.id for i in portfolio.items),"old_actions":len(old)}
            assert opp.id not in pending_opps,"OLD_DRAFT_STILL_BLOCKS_ASFERA"
            assert any(i.play.id==play.id for i in portfolio.items),"ASFERA_NOT_IN_NORMAL_PORTFOLIO"
            compose=drafting._composer.compose
            async def observe(**kwargs):
                report["writer_calls"]+=1
                return await compose(**kwargs)
            drafting._composer.compose=observe
            plan=await drafting.auto_prepare(product=product,play=play,project_id=PROJECT)
            action,experiment=plan.action,plan.experiment
            report["draft_reused"]=False
        assert action.status.value=="PREPARED" and str(action.target_url)==target,"UNEXPECTED_DRAFT_RESULT"
        report["draft"]={"id":str(action.id),"experiment_id":str(experiment.id),"target":target,"status":action.status.value,"content_text":action.content_text,"creative_plan":action.content_payload.get("creative_plan"),"prompt_version":action.content_payload.get("prompt_version")}
        view=autonomy_overview_service.get(PRODUCT)
        report["visible_in_workspace_waiting_data"]=any(i.action_id==action.id for i in view.waiting_approval)
    after={str(e.id):digest([e.model_dump(mode="json"),execution.get_action(e.action_id).model_dump(mode="json")]) for e in execution.list_experiments(PRODUCT)}
    report["old_actions_unchanged"]=all(after.get(k)==v for k,v in old.items())
    report["new_action_count"]=len(after)-len(old)
    assert report["old_actions_unchanged"],"OLD_ACTIONS_CHANGED"
    report["status"]="REGISTRY_AND_DRAFT_VERIFIED"


async def main():
    report = {
        "started_at": datetime.now(UTC).isoformat(),
        "release_sha": os.environ.get("PARTIZAN_RELEASE_SHA"),
        "publishes": 0,
        "joins": 0,
        "new_peer_searches": 0,
        "profile_changes": 0,
        "writer_calls": 0,
    }
    try:
        await asyncio.wait_for(run(report), timeout=420)
    except Exception as exc:
        report.update(status="RUN_STOPPED", error_type=type(exc).__name__)
        error_code = str(exc).strip("'")
        if re.fullmatch(r"[A-Z_]{5,70}", error_code):
            report["error_code"] = error_code
    report["finished_at"] = datetime.now(UTC).isoformat()
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
