"""Compare saved FemDom portraits with the new generator in an isolated process.

Run with --femdom-readonly --real-model inside an isolated production container
directory. Only scoped SELECTs touch the database. Generation and its history use
MemoryRuntimeStateStore. Output is redacted JSON suitable for review.
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["RUNTIME_STORAGE"] = "memory"
os.environ["TELEGRAM_RESEARCH_PROVIDER"] = "unavailable"
os.environ["TELEGRAM_AUDIENCE_SEMANTIC_ENABLED"] = "false"
os.environ["TELEGRAM_PAID_DISCOVERY_ENABLED"] = "false"

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.config import get_settings
from app.icp_service import InMemoryICPService
from app.llm import get_llm_provider
from app.openai_usage import capture_openai_usage_rows
from app.runtime_store import MemoryRuntimeStateStore
from app.schemas import ProductProfileView

PRODUCT_ID = "52d7e59e-5ac5-4363-b829-c93e33e48272"


def read_saved_product():
    from sqlalchemy import select, text

    from app.db import get_sync_session_factory
    from app.runtime_models import RuntimeSnapshot

    with get_sync_session_factory().begin() as session:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        rows = session.execute(select(
            RuntimeSnapshot.namespace, RuntimeSnapshot.payload,
        ).where(
            RuntimeSnapshot.namespace.in_(("product_intake", "icp_generation")),
            RuntimeSnapshot.entity_key == PRODUCT_ID,
        )).all()
    return dict(rows)


def digest(records):
    return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()


def synthetic_product():
    return ProductProfileView(
        id=uuid4(), status="CONFIRMED", input_brief="Synthetic product for validation",
        name="ReviewFlow", description=(
            "Software for freelance designers and small design agencies to collect client "
            "feedback and organize design approvals in one place."
        ), problem_or_desire="Scattered client feedback slows design approvals",
        value_proposition="Centralized feedback and approvals", usp=None,
        use_cases=["Client design review"], known_audience=["Freelance designers", "Small design agencies"],
        market="US", language="English", price=None, pricing_model=None, goal="Acquire customers",
        budget=None, max_cac=None, allowed_channels=["TELEGRAM"], constraints=[],
        known_competitors=[], reference_links=[], assumptions=[], contradictions=[],
    )


async def compare(readonly, real_model):
    records = read_saved_product() if readonly else {}
    products = [synthetic_product()]
    old = records.get("icp_generation") or {}
    if readonly:
        saved = ProductProfileView.model_validate(records["product_intake"]["product"])
        if str(saved.id) != PRODUCT_ID or saved.status.value != "CONFIRMED":
            raise ValueError("FEMDOM_PRODUCT_MISMATCH")
        products.insert(0, saved)
    provider = get_llm_provider(max_retries=0, max_output_tokens=8000) if real_model else None
    if real_model and provider is None:
        raise ValueError("REAL_MODEL_NOT_CONFIGURED")
    results = []
    usage = []

    class TracedProvider:
        async def parse(self, **kwargs):
            # Capture inside the engine's task context, which owns its own collector.
            with capture_openai_usage_rows(usage, task="icp_generation"):
                return await provider.parse(**kwargs)

    for product in products:
        store = MemoryRuntimeStateStore()
        with patch("app.icp_service.get_llm_provider", return_value=TracedProvider() if provider else None):
            result = await asyncio.wait_for(InMemoryICPService(store).generate(product), 180)
        if real_model and result.generation_source != "llm":
            raise ValueError("REAL_MODEL_GENERATION_FAILED")
        adapter = CommunityFirstTelegramDiscoveryAdapter(store=store, use_default_research_connector=False)
        results.append({
            "case": "FemDom saved card" if str(product.id) == PRODUCT_ID else "ReviewFlow synthetic card",
            "product_facts": product.model_dump(mode="json", include={
                "name", "description", "product_type", "problem_or_desire", "known_audience",
                "use_cases", "pricing_model", "price", "value_proposition",
            }),
            "generation_source": result.generation_source,
            "generated_count": result.generated_count,
            "ranked_count": result.ranked_count,
            "portraits": [{
                **item.model_dump(mode="json", exclude={"id", "product_id"}),
                "telegram_queries": [r.discovery_query.query for r in adapter.build_requests(product, item)],
            } for item in result.icps],
        })
    unchanged = not readonly or digest(records) == digest(read_saved_product())
    if not unchanged:
        raise ValueError("SOURCE_CHANGED_DURING_COMPARISON")
    report = {
        "observed_at": datetime.now(UTC).isoformat(),
        "production_data_writes": 0, "telegram_calls": 0, "web_search_calls": 0,
        "source_unchanged": unchanged, "real_model": real_model,
        "runtime_release": get_settings().partizan_release_sha,
        "usage": usage,
        "previous_femdom_portraits": [{
            key: row.get(key) for key in ("title", "description", "pain", "trigger", "score")
        } for row in old.get("icps", [])],
        "results": results,
    }
    # Private product links and email addresses can occur in old briefs or model output.
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    rendered = re.sub(r"https?://[^\s\"<>]+", "[URL_REDACTED]", rendered)
    rendered = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[EMAIL_REDACTED]", rendered)
    print(rendered)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--femdom-readonly", action="store_true")
    parser.add_argument("--real-model", action="store_true")
    arguments = parser.parse_args()
    asyncio.run(compare(arguments.femdom_readonly, arguments.real_model))
