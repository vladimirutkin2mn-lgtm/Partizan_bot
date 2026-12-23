"""Content-addressed product facts and read-time guards for dependent results."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property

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
        # Include only the explicit public bot correction. Legacy revisions and
        # private invite links must not change or appear in the facts history.
        **({"telegram_bot_url": product["telegram_bot_url"]} if product.get("telegram_bot_url") else {}),
        **{key: normalize(product.get(key)) for key in SCALAR_FACTS},
        **{
            key: sorted({normalize(str(v)) for v in product.get(key, []) or [] if str(v).strip()})
            for key in LIST_FACTS
        },
    }


def product_revision(product: dict) -> str:
    data = json.dumps(semantic_facts(product), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def record_revision(store: RuntimeStateStore, product: dict, *, changed_by=None, reason=None) -> None:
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
            "changed_by": changed_by, "reason": reason,
        },
    )


def assert_source_current(store: RuntimeStateStore, product) -> str:
    if not isinstance(product, dict):
        product = product.model_dump(mode="json") if hasattr(product, "model_dump") else vars(product)
    revision = product_revision(product)
    current = store.get("product_intake", str(product["id"]))
    if current and product_revision(current["product"]) != revision:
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


def carry_forward_product_change(previous: dict | None, updated: dict) -> None:
    if previous is None:
        return
    old_product = previous["product"]
    changed = (old_product.get("status") == "CONFIRMED"
               and product_revision(old_product) != product_revision(updated["product"]))
    if changed or previous.get("starting_move_legacy_invalidated"):
        updated["starting_move_legacy_invalidated"] = True


@dataclass(frozen=True)
class StartingMoveRevision:
    revision_id: str | None
    legacy_possible: bool
    product_id: str | None
    store: RuntimeStateStore

    @cached_property
    def legacy_current(self) -> bool:
        if not self.legacy_possible or self.product_id is None:
            return self.legacy_possible
        # Older deployments wrote immutable revision history before this marker existed.
        # Only untagged results need this lookup, once per starting-move read.
        revisions = self.store.list_namespace(REVISION_NAMESPACE, match={"product_id": self.product_id})
        if any(row.get("revision_id") != self.revision_id for row in revisions):
            return False
        # A first reviewed rescan could have adopted a pre-ledger product.
        rescans = self.store.list_namespace(
            "customer_product_revision_history", match={"product_id": self.product_id},
        )
        return not any(
            row.get("old_product") and product_revision(row["old_product"]) != self.revision_id
            for row in rescans
        )

    def matches(self, revision: str | None) -> bool:
        return self.legacy_current if revision is None else self.revision_id == revision


def starting_move_scope(store: RuntimeStateStore, project: dict) -> StartingMoveRevision:
    product_id = project.get("product_id")
    intake = store.get("product_intake", str(product_id)) if product_id else None
    current = product_revision(intake["product"]) if intake else project.get("product_revision_id")
    legacy_current = (
        not (intake or {}).get("starting_move_legacy_invalidated")
        and not project.get("research_requires_refresh")
        and project.get("product_revision_id") in (None, current)
    )
    return StartingMoveRevision(current, legacy_current, str(product_id) if product_id else None, store)


def starting_move_product_revision(store: RuntimeStateStore, project: dict) -> str | None:
    return starting_move_scope(store, project).revision_id


def starting_move_result_current(store: RuntimeStateStore, project: dict, revision: str | None) -> bool:
    return starting_move_scope(store, project).matches(revision)


def cleared_research_preview(preview: dict | None) -> dict:
    remaining = dict(preview or {})
    remaining.pop("web_measurements", None)
    return {
        **remaining, "free_research_status": "NOT_RUN", "free_research_message": "",
        "free_opportunity": None, "directions": [],
    }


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
        updated["preview"] = cleared_research_preview(updated.get("preview"))
        if updated.get("status") == "RESEARCH_READY":
            updated["status"] = "UNLOCKED" if updated.get("launch_unlocked") else "PREVIEW"
        # Never overwrite an unrelated concurrent channel/budget edit. Readers
        # also check the product revision if this marker loses a race.
        store.compare_and_swap("customer_acquisition_projects", str(project["id"]), project, updated)
