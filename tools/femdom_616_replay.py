"""One scoped read of FemDom and one isolated ICP call for PR #616."""
import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import urlsplit

os.environ["RUNTIME_STORAGE"] = "memory"
os.environ["TELEGRAM_RESEARCH_PROVIDER"] = "unavailable"
os.environ["TELEGRAM_AUDIENCE_SEMANTIC_ENABLED"] = "false"
os.environ["TELEGRAM_PAID_DISCOVERY_ENABLED"] = "false"

from sqlalchemy import and_, or_, select, text

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.config import get_settings
from app.db import get_sync_session_factory
from app.distribution_types import DistributionPlatform, OpportunityKind
from app.icp_agent import ICPEngine, ICPGeneration
from app.icp_service import InMemoryICPService
from app.llm import get_llm_provider
from app.openai_usage import openai_usage_context
from app.platform_discovery import PlatformCandidate
from app.runtime_models import RuntimeSnapshot
from app.runtime_store import MemoryRuntimeStateStore, get_runtime_store
from app.schemas import ICPGenerationResponse, ProductProfileView
from app.telegram_community_registry import TelegramCommunityRegistry

PROJECT = "124cdd70-49b0-48b3-aee0-a037dda4bcd0"
PRODUCT = "52d7e59e-5ac5-4363-b829-c93e33e48272"
RELEASE = "4665df9075db866fc86f1d8ded43724082ba116a"
CANDIDATE = "9abe4714de028da4e3955c2300238495bbbc794a"
REGISTRY = "telegram_community_registry"


def read_snapshot():
    row = RuntimeSnapshot
    with get_sync_session_factory().begin() as session:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        records = session.execute(
            select(row.namespace, row.entity_key, row.payload).where(or_(
                and_(row.namespace == "customer_acquisition_projects", row.entity_key == PROJECT),
                and_(row.namespace.in_(("product_intake", "icp_generation", "audience_distribution_map")),
                     row.entity_key == PRODUCT),
                and_(row.namespace == REGISTRY, row.payload["product_id"].as_string() == PRODUCT),
            )).order_by(row.namespace, row.entity_key)
        ).all()
    project = next((payload for ns, _, payload in records if ns == "customer_acquisition_projects"), None)
    if not project or str(project.get("product_id")) != PRODUCT or project.get("deleted_at"):
        raise ValueError("FEMDOM_PROJECT_MISMATCH")
    return [(ns, key, payload) for ns, key, payload in records if ns != "customer_acquisition_projects"]


def fit(adapter, requests, candidate):
    if not requests:
        return {"pass": False, "reason": "NO_QUERY", "terms": []}
    passed, reason, terms = adapter._community_fit(requests[0], candidate)
    return {"pass": passed, "reason": reason, "terms": terms[:10]}


def summarize_icp(item):
    return item.model_dump(mode="json", include={
        "id", "rank", "title", "description", "pain", "trigger", "score", "rationale",
        "score_explanation", "duplicate_of",
    })


def snapshot_hash(records):
    return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()


async def compare(records, provider):
    store = get_runtime_store()
    assert isinstance(store, MemoryRuntimeStateStore)
    for ns, key, payload in records:
        store.put(ns, key, payload)
    intake = store.get("product_intake", PRODUCT)
    old = ICPGenerationResponse.model_validate(store.get("icp_generation", PRODUCT))
    product = ProductProfileView.model_validate(intake["product"])
    assert str(product.id) == str(old.product_id) == PRODUCT
    if product.status.value != "CONFIRMED":
        raise ValueError("PRODUCT_NOT_CONFIRMED")
    old_selected = old.prioritized_icps
    registry = TelegramCommunityRegistry(store)
    saved = [(row, registry.hydrate_metadata(row)) for row in registry.list_for_product(PRODUCT)]
    adapter = CommunityFirstTelegramDiscoveryAdapter(store=store, use_default_research_connector=False)
    old_requests = adapter.build_requests(product, old_selected[0])

    usage = []
    model_calls = 0
    model_error = None
    fresh = None

    class OneCallEngine(ICPEngine):
        async def generate(self, product_profile):
            nonlocal model_calls
            assert model_calls == 0 and provider is not None
            options = {**product_profile, "id": "FemDom-offline-validation"}
            model_calls += 1
            with openai_usage_context("icp_generation", collector=usage):
                parsed = await provider.parse(
                    messages=self._build_messages(options), response_model=ICPGeneration,
                )
            return self.rank(parsed.candidates)

    if provider is None:
        model_error = "REAL_LLM_NOT_CONFIGURED"
    else:
        try:
            with patch("app.icp_service.get_llm_provider", return_value=provider), patch(
                "app.icp_service.ICPEngine", OneCallEngine,
            ):
                fresh = await InMemoryICPService(store).generate(product, refresh=True)
        except Exception as exc:
            model_error = type(exc).__name__

    fresh_requests = [
        (item, adapter.build_requests(product, item))
        for item in (fresh.prioritized_icps if fresh else [])
    ]
    old_map = store.get("audience_distribution_map", PRODUCT) or {}
    old_map_rows = old_map.get("opportunities") or []
    titles = {str(item.id): item.title for item in old.icps}

    def handle(value):
        parsed = urlsplit(str(value or ""))
        path = parsed.path.strip("/").split("/")[0]
        if parsed.hostname in {"t.me", "telegram.me"} and path.replace("_", "").isalnum():
            return path.casefold()
        return None

    report = []
    for row, prior in saved:
        public_handle = handle(row.get("url")) or handle(
            "https://t.me/" + str(prior.get("handle") or "").lstrip("@")
        )
        row_key = str(row.get("canonical_key") or "")
        map_ids = sorted({
            str(op.get("icp_id")) for op in old_map_rows
            if op.get("canonical_key") == row_key or (
                public_handle and public_handle == handle(op.get("url"))
            )
        })
        candidate = PlatformCandidate(
            platform=DistributionPlatform.TELEGRAM,
            kind=OpportunityKind.GROUP if row.get("kind") == "GROUP" else OpportunityKind.CHANNEL,
            canonical_key=row_key or "saved-community",
            title=str(row.get("title") or ""),
            url=None,
            metadata=prior,
        )
        effective = registry.hydrate_metadata(row)
        report.append({
            "public_handle": public_handle,
            "label": candidate.title if public_handle else "Private/unresolved community",
            "native_status": prior.get("native_research_status"),
            "saved_messages": len(prior.get("recent_context") or []),
            "stored_fit": (row.get("audience_fit") or {}).get("confirmed"),
            "effective_fit_before": prior.get("community_fit_pass") is True,
            "fit_after_version_change": effective.get("community_fit_pass") is True,
            "fit_after_version_reason": effective.get("community_fit_reason"),
            "old_map_segments": [titles.get(value, value) for value in map_ids],
            "control_first_segment": fit(adapter, old_requests, candidate),
            "new_segments": [
                {"segment": item.title, **fit(adapter, requests, candidate)}
                for item, requests in fresh_requests
            ],
        })
    return {
        "product_type": product.product_type,
        "product_status": product.status.value,
        "card_audience_count": len(product.known_audience),
        "card_hypothesis_count": len(product.customer_hypotheses),
        "card_use_case_count": len(product.use_cases),
        "old_segment_count": len(old.icps),
        "old_priorities": [summarize_icp(item) for item in old_selected],
        "fresh_segment_count": len(fresh.icps) if fresh else 0,
        "fresh_priorities": [summarize_icp(item) for item, _ in fresh_requests],
        "model_calls": model_calls, "model_error": model_error, "usage": usage,
        "communities": report,
    }


async def main():
    if os.environ.get("PARTIZAN_RELEASE_SHA") != RELEASE:
        raise RuntimeError("UNEXPECTED_PRODUCTION_RELEASE")
    records = read_snapshot()
    provider = get_llm_provider(max_retries=0)
    if provider is not None:
        provider._client = provider._client.with_options(timeout=165)
    report = await compare(records, provider)
    report.update({
        "status": "COMPLETE" if report["model_error"] is None else "PARTIAL",
        "observed_at": datetime.now(UTC).isoformat(),
        "runtime_release": RELEASE, "candidate_release": CANDIDATE,
        "source_fingerprint": snapshot_hash(records),
        "source_unchanged": snapshot_hash(records) == snapshot_hash(read_snapshot()),
        "production_data_writes": 0, "telegram_calls": 0, "web_search_calls": 0,
        "method": "Read-only SQL, then memory. First request of each segment on saved native evidence.",
    })
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
