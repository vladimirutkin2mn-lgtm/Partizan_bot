"""Read one project's stored chain shape. No models, Telegram or state writes."""

import hashlib
import json
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from app.config import get_settings
from app.openai_usage import openai_task_options, openai_usage_context
from app.project_marketing_memory import ProjectMarketingMemoryService
from app.runtime_store import get_runtime_store
from app.telegram_community_registry import TelegramCommunityRegistry
from app.voice_profiles import (
    fingerprint,
    source_snapshot,
    voice_source_readiness_issues,
)

PROJECT = UUID("124cdd70-49b0-48b3-aee0-a037dda4bcd0")
PRODUCT = UUID("52d7e59e-5ac5-4363-b829-c93e33e48272")
COUNTS = {"get": 0, "list": 0, "write_attempts": 0}


def deny(*args, **kwargs):
    COUNTS["write_attempts"] += 1
    raise RuntimeError("READ_ONLY_CONFORMANCE_WRITE_BLOCKED")


class ReadOnly:
    ephemeral = False

    def __init__(self, backend):
        self.backend = backend
        for name in (
            "put",
            "put_if_absent",
            "compare_and_swap",
            "delete",
            "clear_namespace",
        ):
            setattr(backend, name, deny)

    def get(self, namespace, key):
        COUNTS["get"] += 1
        return self.backend.get(namespace, key)

    def list_namespace(self, namespace):
        COUNTS["list"] += 1
        return self.backend.list_namespace(namespace)

    put = put_if_absent = compare_and_swap = delete = clear_namespace = deny


def scoped(row):
    return str(row.get("project_id") or "") == str(PROJECT) or str(
        row.get("product_id") or ""
    ) == str(PRODUCT)


def latest_timestamp(rows):
    return (
        max(
            (
                str(row.get(k) or "")
                for row in rows
                for k in (
                    "verified_at",
                    "applied_at",
                    "published_at",
                    "updated_at",
                    "created_at",
                )
            ),
            default="",
        )
        or None
    )


def main():
    store = ReadOnly(get_runtime_store())
    project = store.get("customer_acquisition_projects", str(PROJECT))
    assert project and str(project.get("product_id")) == str(PRODUCT)
    intake = store.get("product_intake", str(PRODUCT))
    assert intake and str(intake["product"]["id"]) == str(PRODUCT)
    product = intake["product"]
    source_hash = fingerprint(source_snapshot(product))
    settings = get_settings()
    flags = {
        key: getattr(settings, key)
        for key in (
            "runtime_storage",
            "llm_provider",
            "telegram_writer_v18_enabled",
            "persisted_voice_writer_enabled",
            "voice_initial_reservation_enabled",
            "voice_generation_worker_enabled",
            "telegram_audience_semantic_enabled",
            "telegram_paid_discovery_enabled",
            "telegram_research_provider",
            "telegram_client_publish_provider",
        )
    }
    versions = [r for r in store.list_namespace("voice_profile_versions") if scoped(r)]
    assignment = store.get("voice_profile_assignments", f"{PROJECT}:{PRODUCT}") or {}
    active = next(
        (r for r in versions if r.get("id") == assignment.get("active_version_id")),
        None,
    )
    icps = store.get("icp_generation", str(PRODUCT)) or {}
    registry = TelegramCommunityRegistry(store)
    communities = registry.list_for_product(PRODUCT)
    hydrated = [registry.hydrate_metadata(r) for r in communities]
    memory_service = ProjectMarketingMemoryService(store)
    memory = memory_service.prompt_context_for_product(
        PRODUCT, platform="TELEGRAM", action_type="COMMENT"
    )
    text = memory.rendered or ""
    markers = (
        "telegram-rejected-comment",
        "telegram-comment-style",
        "telegram-profile-presentation",
    )
    namespaces = (
        "customer_telegram_profile_snapshot",
        "customer_telegram_profile_mutation",
        "customer_telegram_profile_conversion_setup",
        "reviewed_customer_telegram_profile_apply",
        "reviewed_customer_telegram_story_publish",
        "reviewed_customer_telegram_story_replacement",
        "telegram_story_publication",
        "telegram_profile_conversion_pack",
        "managed_telegram_profile_strategy",
        "growth_autoresearch_policy",
        "growth_autoresearch_trial",
        "growth_autoresearch_evaluation",
        "growth_autoresearch_execution",
        "growth_autoresearch_execution_trial",
        "growth_autoresearch_run",
        "growth_autoresearch_current_champion",
        "growth_autoresearch_message_prompt_evaluation",
        "customer_product_revision_history",
    )
    records = {}
    for namespace in namespaces:
        rows = [r for r in store.list_namespace(namespace) if scoped(r)]
        records[namespace] = {
            "count": len(rows),
            "latest_record_at": latest_timestamp(rows),
        }
    connection = store.get("customer_telegram_connection", str(PROJECT)) or {}
    options = {}
    for task in (
        "product_intake",
        "icp_generation",
        "voice_profile_generate",
        "action_auto_prepare",
    ):
        with openai_usage_context(task, PRODUCT):
            options[task] = openai_task_options(settings.llm_model)
    modules = (
        "action_drafting",
        "telegram_writer_v18",
        "voice_profiles",
        "community_voice",
        "customer_funnel",
        "customer_product_rescan",
        "community_first_telegram_adapter",
        "autonomous_growth",
        "autonomous_opportunity_refresh",
        "telegram_autonomous_execution",
        "telegram_profile_conversion_pack",
        "growth_autoresearch",
        "project_marketing_memory",
    )
    result = {
        "status": "READ_ONLY_CONFORMANCE_SNAPSHOT_COMPLETE",
        "observed_at": datetime.now(UTC).isoformat(),
        "release_sha": os.environ.get("PARTIZAN_RELEASE_SHA"),
        "scope": "One existing project; aggregate shapes only; no identities, source text or credentials exported",
        "project": {
            "understanding_confirmed": project.get("understanding_confirmed"),
            "research_state": project.get("research_state"),
            "channel_preferences": project.get("channel_preferences"),
            "publisher_modes": project.get("channel_publisher_modes"),
        },
        "product": {
            "status": product.get("status"),
            "set_scalar_fields": {
                k: bool(product.get(k))
                for k in (
                    "product_type",
                    "problem_or_desire",
                    "description",
                    "value_proposition",
                    "usp",
                )
            },
            "array_lengths": {
                k: len(product.get(k) or [])
                for k in ("known_audience", "customer_hypotheses", "use_cases")
            },
            "description_equals_value_proposition": product.get("description")
            == product.get("value_proposition"),
            "readiness_issues": voice_source_readiness_issues(product),
            "clarification_count": len(intake.get("questions") or []),
        },
        "voice": {
            "version_count": len(versions),
            "assignment_present": bool(assignment),
            "active_version_found": active is not None,
            "active_source_matches_product": bool(
                active and active.get("source_fingerprint") == source_hash
            ),
        },
        "icp": {
            "count": len(icps.get("icps") or []),
            "has_product_revision": any(
                k in icps
                for k in (
                    "product_revision_id",
                    "source_fingerprint",
                    "product_fingerprint",
                )
            ),
        },
        "registry": {
            "count": len(communities),
            "confirmed": sum(m.get("community_fit_pass") is True for m in hydrated),
            "target_modes": dict(
                Counter(str(m.get("action_target_mode") or "UNKNOWN") for m in hydrated)
            ),
        },
        "connection_status": connection.get("status"),
        "memory": {
            "available_chars": len(text),
            "writer_budget_chars": 700,
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "marker_offsets": {m: text.find(m) for m in markers},
            "markers_in_first_700": {m: m in text[:700] for m in markers},
        },
        "runtime_flags": flags,
        "task_options": options,
        "records": records,
        "source_sha256": {
            m: hashlib.sha256(Path("app", m + ".py").read_bytes()).hexdigest()
            for m in modules
        },
        "read_counts": COUNTS,
        "paid_llm_calls": 0,
        "telegram_api_calls": 0,
        "production_writes": 0,
        "publications": 0,
    }
    assert COUNTS["write_attempts"] == 0
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 -- redact failure details at the boundary
        print(
            json.dumps(
                {
                    "status": "SNAPSHOT_FAILED",
                    "error_type": type(exc).__name__,
                    "read_counts": COUNTS,
                }
            )
        )
        raise SystemExit(1) from None
