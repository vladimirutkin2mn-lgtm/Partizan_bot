"""Content-addressed product facts and read-time guards for dependent results."""

import hashlib
import json
import re
from datetime import UTC, datetime

from app.runtime_store import RuntimeStateStore

REVISION_NAMESPACE = "product_revisions"
SCALAR_FACTS = (
    "name",
    "description",
    "product_type",
    "problem_or_desire",
    "value_proposition",
    "usp",
    "market",
    "language",
    "price",
    "pricing_model",
    "business_model",
)
LIST_FACTS = (
    "use_cases",
    "known_audience",
    "customer_hypotheses",
    "known_competitors",
    "assumptions",
    "contradictions",
)


def semantic_facts(product: dict) -> dict:
    def normalize(value):
        return re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else value

    return {
        **{key: normalize(product.get(key)) for key in SCALAR_FACTS},
        **{
            key: sorted({normalize(str(v)) for v in product.get(key, []) or [] if str(v).strip()})
            for key in LIST_FACTS
        },
    }


def product_revision(product: dict) -> str:
    data = json.dumps(semantic_facts(product), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def record_revision(store: RuntimeStateStore, product: dict) -> None:
    """History is immutable; repeated confirmation of the same facts is a no-op."""
    if str(product.get("status")) != "CONFIRMED":
        return
    revision = product_revision(product)
    store.put_if_absent(
        REVISION_NAMESPACE,
        f"{product['id']}:{revision}",
        {
            "product_id": str(product["id"]),
            "revision_id": revision,
            "facts": semantic_facts(product),
            "confirmed_at": datetime.now(UTC).isoformat(),
        },
    )


def assert_source_current(store: RuntimeStateStore, product) -> str:
    if not isinstance(product, dict):
        product = product.model_dump(mode="json") if hasattr(product, "model_dump") else vars(product)
    revision = product_revision(product)
    current = store.get("product_intake", str(product["id"]))
    if current:
        facts = current["product"]
        if (
            product_revision(facts) != revision
            or str(facts.get("status")) != str(product.get("status"))
        ):
            raise ValueError("PRODUCT_CHANGED_DURING_ANALYSIS")
    return revision


def require_current_result(store: RuntimeStateStore, product_id, revision: str | None) -> None:
    current = store.get("product_intake", str(product_id))
    if current is None:
        return  # Standalone research fixtures can have no persisted intake.
    product = current["product"]
    if revision is None and not product.get("revision_id"):
        return  # Legacy results are readable until the first reviewed revision.
    if revision != product_revision(product) or str(product.get("status")) != "CONFIRMED":
        raise KeyError("PRODUCT_DEPENDENCY_STALE")


def invalidate_project_results(store: RuntimeStateStore, product_id, old: dict | None, new: dict) -> None:
    if old is None or product_revision(old) == product_revision(new):
        return
    for project in store.list_namespace("customer_acquisition_projects"):
        if str(project.get("product_id")) != str(product_id):
            continue
        updated = {
            **project,
            "research_state": "NOT_STARTED",
            "research_requires_refresh": True,
            "voice_refresh_status": "REVIEW_REQUIRED",
            "product_revision_id": new.get("revision_id"),
        }
        updated.pop("research", None)
        updated.pop("research_product_revision_id", None)
        updated.pop("research_audience_revision_id", None)
        preview = dict(updated.get("preview") or {})
        preview.update({"free_research_status": "NOT_RUN", "free_opportunity": None, "directions": []})
        updated["preview"] = preview
        if updated.get("status") == "RESEARCH_READY":
            updated["status"] = "UNLOCKED" if updated.get("launch_unlocked") else "PREVIEW"
        # Never overwrite an unrelated concurrent channel/budget edit. Readers
        # also check the product revision if this marker loses a race.
        store.compare_and_swap("customer_acquisition_projects", str(project["id"]), project, updated)
