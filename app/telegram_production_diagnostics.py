"""Offline project diagnostics: database SELECT only, explicit output fields."""
import argparse
import json
from uuid import UUID

from app.runtime_store import get_runtime_store

FIELDS = {
    "product_intake": ("name", "description", "market", "language", "known_audience", "problem_or_desire", "product"),
    "icp_generation": ("icps", "status", "updated_at"),
    "telegram_community_registry": ("url", "title", "handle", "audience_fit", "metadata", "updated_at"),
    "customer_live_opportunities": ("opportunity_id", "title", "url", "status", "freshness", "platform", "source", "relevance_score", "rationale", "publishability", "publishability_detail", "suggested_content", "discovered_at", "last_checked_at", "expires_at"),
}
SAFE = set("name description market language known_audience problem_or_desire product icps status updated_at url title handle audience_fit metadata confirmed reason terms community_fit_reason community_fit_pass source_checked_at native_research_status action_target_url actionability opportunity_id freshness platform source relevance_score rationale publishability publishability_detail suggested_content discovered_at last_checked_at expires_at id rank pain trigger alternatives".split())


def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items() if k in SAFE}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def build(store, project_id):
    project = store.get("customer_acquisition_projects", str(project_id))
    if not project or project.get("deleted_at"):
        raise ValueError("Active project not found")
    product_id = str(UUID(str(project["product_id"])))
    report = {}
    for namespace, fields in FIELDS.items():
        if namespace in ("product_intake", "icp_generation"):
            row = store.get(namespace, product_id)
            rows = [row] if row else []
        else:
            key = "product_id" if namespace == "telegram_community_registry" else "project_id"
            expected = product_id if key == "product_id" else str(project_id)
            rows = [row for row in store.list_namespace(namespace)
                    if str(row.get(key)) == expected]
        report[namespace] = [clean({k: row[k] for k in fields if k in row}) for row in rows]
    return {"status": "READ_ONLY", "project_id": str(project_id),
            "product_id": product_id, "counts": {k: len(v) for k, v in report.items()},
            "data": report, "not_covered": ["worker logs", "search trace", "publishing history", "automation"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-id", type=UUID, required=True)
    args = parser.parse_args()
    store = get_runtime_store()
    if store.ephemeral:
        raise RuntimeError("Persistent runtime store required")
    print(json.dumps(build(store, args.project_id), ensure_ascii=False, default=str))
