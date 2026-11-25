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

RELEASE = "84ee4b18e05d44729369dea2dd53359c5f387306"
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
            eligible = {r["handle"] for r in current if r["decision"] != "REJECTED" and r["handle"]}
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


async def main():
    report = {
        "started_at": datetime.now(UTC).isoformat(),
        "release_sha": os.environ.get("PARTIZAN_RELEASE_SHA"),
        "publishes": 0,
        "joins": 0,
        "new_peer_searches": 0,
        "profile_changes": 0,
    }
    try:
        await asyncio.wait_for(run(report), timeout=240)
    except Exception as exc:
        report.update(status="RUN_STOPPED", error_type=type(exc).__name__)
        error_code = str(exc).strip("'")
        if re.fullmatch(r"[A-Z_]{5,70}", error_code):
            report["error_code"] = error_code
    report["finished_at"] = datetime.now(UTC).isoformat()
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
