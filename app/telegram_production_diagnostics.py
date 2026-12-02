"""Offline diagnostics. Imports no service singletons and never calls providers.

Production reads use one PostgreSQL repeatable-read, read-only transaction.
Only retained evidence is reported; missing history is never inferred as success.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from uuid import UUID

# Explicit field allowlist, including nested diagnostic schemas. Unknown fields
# (especially credentials, access hashes, sessions, tracking/referral tokens) drop.
SAFE = set(
    """
id project_id product_id product_revision_id revision_id icp_id opportunity_id action_id experiment_id
name description market language known_audience problem_or_desire product brief reference_links
questions answers field_name question answer status updated_at created_at confirmed_at deleted_at
icps generated_count ranked_count rank title pain desired_outcome trigger willingness_to_pay alternatives
message_hook score score_breakdown score_explanation rationale duplicate_of duplicate_clusters canonical
duplicates
url handle audience_fit metadata confirmed reason terms community_fit_reason community_fit_pass
source_checked_at native_research_status action_target_url action_target_mode action_target_specific
actionability
freshness platform source relevance_score publishability publishability_detail suggested_content discovered_at
last_checked_at expires_at kind content_payload text target_url executed_url executed_at execution_notes
opportunities evidence query snippet canonical_key research_signals blocked_keys negative_terms
max_publishes_per_day allow_community_joins max_community_joins_per_day authorized_at paused_at revoked_at
history latest state checked_at published_at remote_message_id target_username provider_code
restriction_signal restriction_type first_observed_at last_observed_at account_scope_unverified
native_join_count native_join_delta native_attribution_pending native_attribution_synced_at
run_id stage priority candidate_count gate started_at finished_at next_attempt_at error_type last_error_type
interval_seconds run_count last_heartbeat_at last_success_at attempted_at consecutive_failures
retry_delay_seconds
next_attempt_reason opportunity_count play_count ready_play_count telegram_preflight_checked
telegram_preflight_ready
telegram_preflight_join_required telegram_preflight_excluded adaptive_discovery_rounds adaptive_ready_target
adaptive_stop_reason adaptive_hypothesis_count stages complete top_icp_count diagnostics queries results
retention_days max_runs removed_stage_rows claimed_at completed_at query_id step_id count query_count
staged_count candidates category source_url categories added_count returned_count blocked_until seconds
recorded_at
verdict confidence direct_fit model prompt_version fingerprint input_tokens output_tokens reasoning_effort
research_audience_status semantic_audience_fit about recent_context message_id surface_capabilities reply
comment
standalone_post research_last_native_checked_at research_peer_type research_peer_status native_refresh_status
community_commercial_rules allows_participation allows_promotion research_audience_reason
research_audience_evidence
channel_preferences channel_publisher_modes telegram_review_policy review_policy
TELEGRAM META REDDIT GOOGLE TIKTOK INSTAGRAM
acquisition_status autopilot_status autopilot_pause_reason status_reason blocked_reason blockers error_code
paused pause_reason acquisition_enabled autonomy_mode acquisition_paused_at
mode automation_level attribution_level action_type creative_plan intent attention_technique draft
draft_variant
voice_profile_version_id voice_profile_content_hash voice_version_id voice_content_hash request_hash
active_version_id champion_version_id content_hash version generation_status draft_text preview_status
connected_at disconnected_at revoked_at readiness_ok outcome outcome_status provider_status
message_prompt_version standalone_prompt_version writer_version selected_writer task event timestamp level
response_count cached_input_tokens reasoning_tokens web_search_calls duration_ms provider response_id
input_brief value_proposition usp use_cases price pricing_model goal budget max_cac allowed_channels
constraints
known_competitors assumptions contradictions product_type business_model customer_hypotheses
missing_information
pain_intensity purchase_intent ease_of_targeting market_size competitive_headroom speed_of_validation
content_text operational_metadata writer_prompt_version variants prepared_at play_id content_sha256 facts
native_snapshot first_seen_at last_seen_at access_state action_target_quality action_target_resolution
comment_surface community_only_reason last_activity_at member_count source_post_category conversation_signals
reply_surface source_type standalone_post_surface surface_kind target_age_days target_published_at
community_fit_terms registry_confirmed search_hit_count normalized_candidate_count enriched_candidate_count
search_error_count enrichment_error_count search_error_types enrichment_error_types platforms
telegram_discovery
search_hits normalized_candidates enriched_candidates search_errors enrichment_errors query_budget_per_icp
signal_families direct_product_anchor_count fit_ratio pain_ratio trigger_ratio alternative_ratio accepted
reasons mandate_id mandate_version adapter_outcome evaluation_decision decisions decision_count growth_action
allowed_platforms allowed_actions autonomous_prepare autonomous_approve total_budget_cap target_max_cac
max_autonomous_spend_per_experiment max_autonomous_spend_per_day max_concurrent_running_experiments
approval_threshold effective_from effective_until error_category error_phase retryable http_status
response_status incomplete_reason refusal_present
""".split()
)

# Keyed snapshots and retained collections are deliberately enumerated; never
# enumerate all namespaces, accounts, secrets or database tables.
PRODUCT_KEYS = (
    "product_intake",
    "icp_generation",
    "audience_distribution_map",
    "discovery_negative_learning",
    "autonomous_opportunity_refresh",
    "telegram_discovery_latest_run",
    "telegram_discovery_retention",
    "telegram_native_replenishment",
    "telegram_registered_native_refresh_cursor",
    "telegram_tgstat_catalog_run",
    "distribution_play_generation",
    "growth_mandate",
)
PROJECT_KEYS = (
    "customer_telegram_automation_authorization",
    "customer_telegram_connection",
    "customer_telegram_publish_guard",
)
SCOPED_COLLECTIONS = (
    "telegram_community_registry",
    "telegram_audience_semantic_fit_v1",
    "telegram_audience_semantic_diagnostic_v1",
    "customer_live_opportunities",
    "telegram_discovery_stage",
    "telegram_paid_discovery_daily_claim",
    "telegram_paid_discovery_month_slot",
    "telegram_paid_discovery_denial",
    "telegram_native_replenishment_day",
    "telegram_tgstat_catalog_daily_claim",
    "product_revisions",
    "customer_product_revision_history",
    "voice_profile_assignments",
    "voice_profile_versions",
    "voice_profile_generation_jobs",
    "voice_draft_generations",
    "customer_telegram_publish_preview",
    "telegram_community_restriction",
    "telegram_publisher_access",
    "telegram_autonomous_join_attempts_v1",
    "telegram_linked_group_join_intents_v1",
    "telegram_linked_group_join_attempts_v1",
    "reviewed_customer_telegram_comment_publish",
    "autonomous_growth_decision",
    "autonomous_growth_control_audit",
)
WORKERS = ("autonomous-growth-worker", "paid-control-worker")


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def redact(value: str) -> str:
    value = re.sub(r"https?://[^\s<>\"']+", _safe_url, value, flags=re.I)
    value = re.sub(
        r"\b(?:Bearer\s+\S+|sk-[\w-]+|gh[pousr]_[\w]+|github_pat_[\w]+)", "[REDACTED]", value, flags=re.I
    )
    value = re.sub(r"(?i)invite:[^\s/\"']+", "invite:[REDACTED]", value)
    return re.sub(
        r"(?i)\b(?:password|api[_-]?key|session|token|secret)\s*[:=]\s*[^\s,;]+", "[REDACTED]", value
    )


def _safe_url(match):
    from urllib.parse import urlsplit, urlunsplit

    try:
        url = urlsplit(match.group())
        if url.username or url.password:
            return "[REDACTED_URL]"
        if (url.hostname or "").lower() in {"t.me", "telegram.me"} and (
            url.path.startswith(("/+", "/joinchat/", "/c/")) or "start=" in url.query
        ):
            return "[REDACTED_PRIVATE_TELEGRAM_URL]"
        if re.match(r"^/r/[0-9a-f]{16}(?:/|$)", url.path):
            return "[REDACTED_TRACKING_URL]"
        # Query strings/fragments may contain customer, attribution or auth tokens.
        return urlunsplit((url.scheme, url.netloc, url.path, "", ""))
    except ValueError:
        return "[REDACTED_URL]"


def clean(value, *, omitted=None):
    if isinstance(value, dict):
        result = {}
        for k, v in value.items():
            if k not in SAFE:
                if omitted is not None:
                    omitted.append(1)
                continue
            if k in {"blocked_keys", "negative_terms"} and isinstance(v, dict):
                # These maps have dynamic community/term keys, not field names.
                result[k] = [
                    {"key": redact(str(key)), "value": clean(item, omitted=omitted)}
                    for key, item in v.items()
                ]
            else:
                result[k] = clean(v, omitted=omitted)
        return result
    if isinstance(value, list):
        return [clean(v, omitted=omitted) for v in value]
    return redact(value) if isinstance(value, str) else value


def owned(row, project_id, product_id):
    """An explicit foreign project always overrides an otherwise matching product."""
    if row.get("project_id"):
        return str(row["project_id"]) == project_id and (
            not row.get("product_id") or str(row["product_id"]) == product_id
        )
    return str(row.get("product_id")) == product_id


def telegram_play_details(plays, project_id, product_id):
    details = []
    for play in plays:
        if not isinstance(play, dict) or play.get("platform") != "TELEGRAM":
            continue
        if not owned(play, project_id, product_id):
            continue
        detail = {
            key: redact(play[key])
            for key in ("platform", "opportunity_id", "tactic_id", "action_type", "status")
            if isinstance(play.get(key), str)
        }
        if isinstance(play.get("blockers"), list):
            detail["blockers"] = [redact(reason) for reason in play["blockers"] if isinstance(reason, str)]
        if "selected_identity_id" in play:
            detail["identity_selected"] = bool(play["selected_identity_id"])
        details.append(detail)
    return details


def telegram_account_bindings(store, project_id, product_id):
    from app.distribution_types import (
        CampaignSlotStatus,
        DistributionActionType,
        DistributionIdentityStatus,
        OpportunityKind,
    )

    bindings = []
    for slot in store.list_namespace("campaign_slot"):
        if slot.get("product_id") != product_id or not owned(slot, project_id, product_id):
            continue
        metadata = slot.get("metadata") or {}
        if slot.get("platform") != "TELEGRAM" or not isinstance(metadata, dict):
            continue
        if metadata.get("customer_project_id") not in (None, project_id):
            continue
        identity_id = slot.get("distribution_identity_id")
        if not identity_id:
            continue
        identity = store.get("distribution_identity", identity_id)
        if not identity or identity.get("id") != identity_id or identity.get("platform") != "TELEGRAM":
            continue
        profile = identity.get("profile_config")
        if (
            not isinstance(profile, dict)
            or profile.get("customer_project_id") != project_id
            or profile.get("publisher_mode") != "CLIENT_OWNED"
        ):
            continue
        if (identity.get("project_id") or identity.get("product_id")) and not owned(
            identity, project_id, product_id
        ):
            continue
        binding = {
            "slot_status": slot["status"] if slot.get("status") in CampaignSlotStatus else "UNKNOWN",
            "identity_status": (
                identity["status"] if identity.get("status") in DistributionIdentityStatus else "UNKNOWN"
            ),
        }
        eligibility = identity.get("eligibility")
        eligibility = eligibility if isinstance(eligibility, dict) else {}
        for key, enum in (
            ("allowed_opportunity_kinds", OpportunityKind),
            ("allowed_actions", DistributionActionType),
        ):
            if isinstance(eligibility.get(key), list):
                binding[key] = [
                    value if isinstance(value, str) and value in enum else "UNKNOWN"
                    for value in eligibility[key]
                ]
        bindings.append(binding)
    return bindings


def worker_view(row, name, now):
    if not row:
        return {"worker_name": name, "status": "MISSING", "healthy": False}
    at = timestamp(row.get("last_heartbeat_at"))
    try:
        interval = int(row.get("interval_seconds", 0))
    except (ValueError, TypeError):
        interval = 0
    age = (now - at).total_seconds() if at else None
    stale_after = max(60, interval * 2 + 30)
    valid = interval > 0 and age is not None and age >= 0
    healthy = (
        valid
        and age <= stale_after
        and row.get("state") in {"RUNNING", "IDLE"}
        and bool(timestamp(row.get("last_success_at")))
    )
    return {
        "worker_name": name,
        **clean(row),
        "healthy": healthy,
        "heartbeat_age_seconds": age,
        "stale_after_seconds": stale_after,
        "diagnostic_status": "HEALTHY" if healthy else "STALE_FAILED_OR_INVALID",
    }


def build(store, project_id, *, now=None):
    omitted_fields = []

    def sanitize(value):
        return clean(value, omitted=omitted_fields)

    project_id = str(UUID(str(project_id)))
    now = now or datetime.now(UTC)
    project = store.get("customer_acquisition_projects", project_id)
    if not project or project.get("deleted_at"):
        raise ValueError("Active project not found")
    product_id = str(UUID(str(project["product_id"])))
    if isinstance(store, ReadOnlySnapshotStore):
        store.scope = (project_id, product_id)
    data = {"customer_acquisition_projects": [sanitize(project)]}
    for namespace in PRODUCT_KEYS + PROJECT_KEYS:
        row = store.get(namespace, product_id if namespace in PRODUCT_KEYS else project_id)
        if (
            row
            and (row.get("project_id") or row.get("product_id"))
            and not owned(row, project_id, product_id)
        ):
            raise ValueError("Keyed snapshot scope conflict")
        if (
            namespace == "product_intake"
            and row
            and row.get("product", {}).get("id") not in (None, product_id)
        ):
            raise ValueError("Nested product scope conflict")
        data[namespace] = [sanitize(row)] if row else []
        if namespace == "distribution_play_generation" and row and isinstance(row.get("plays"), list):
            data[namespace][0]["telegram_plays"] = telegram_play_details(row["plays"], project_id, product_id)
    data["client_telegram_campaign_bindings"] = telegram_account_bindings(store, project_id, product_id)
    for namespace in SCOPED_COLLECTIONS:
        data[namespace] = [
            sanitize(row) for row in store.list_namespace(namespace) if owned(row, project_id, product_id)
        ]

    # Actions have NO product_id. The experiment is the ownership authority.
    experiments = [
        r for r in store.list_namespace("distribution_experiment") if owned(r, project_id, product_id)
    ]
    experiment_ids = {str(r.get("id")) for r in experiments if r.get("id")}
    action_ids = {str(r["action_id"]) for r in experiments if r.get("action_id")}
    if isinstance(store, ReadOnlySnapshotStore):
        store.action_ids = action_ids
        store.experiment_ids = experiment_ids
    actions = [
        r
        for r in store.list_namespace("distribution_action")
        if (str(r.get("id")) in action_ids or str(r.get("experiment_id")) in experiment_ids)
        and (not r.get("project_id") or str(r["project_id"]) == project_id)
        and (not r.get("product_id") or str(r["product_id"]) == product_id)
    ]
    action_ids.update(str(r["id"]) for r in actions if r.get("id"))
    data["distribution_experiment"] = [sanitize(r) for r in experiments]
    data["distribution_action"] = [sanitize(r) for r in actions]
    # Historical opportunity records lack product_id; join through known ICPs,
    # maps, experiments or actions rather than treating them as globally owned.
    icp_ids = {str(icp.get("id")) for row in data["icp_generation"] for icp in row.get("icps", [])}
    opp_ids = {str(r.get("opportunity_id")) for r in experiments + actions if r.get("opportunity_id")}
    for row in data["audience_distribution_map"]:
        opp_ids.update(str(r.get("id")) for r in row.get("opportunities", []))
    if isinstance(store, ReadOnlySnapshotStore):
        store.opp_ids = opp_ids
        store.icp_ids = icp_ids
    data["audience_distribution_opportunity"] = [
        sanitize(r)
        for r in store.list_namespace("audience_distribution_opportunity")
        if (str(r.get("id")) in opp_ids or str(r.get("icp_id")) in icp_ids)
        and (not r.get("project_id") or str(r["project_id"]) == project_id)
        and (not r.get("product_id") or str(r["product_id"]) == product_id)
    ]
    data["autonomous_growth_run"] = []
    for run in store.list_namespace("autonomous_growth_run"):
        decisions = [r for r in run.get("decisions", []) if owned(r, project_id, product_id)]
        if decisions:
            data["autonomous_growth_run"].append(
                {
                    **sanitize({k: run[k] for k in ("run_id", "started_at", "finished_at") if k in run}),
                    "decisions": sanitize(decisions),
                    "decision_count": len(decisions),
                }
            )
    for namespace in ("customer_telegram_publish_receipt", "customer_telegram_publish_observation"):
        # Direct key reads also retain historical observations without project_id.
        records = []
        for action_id in sorted(action_ids):
            row = store.get(namespace, action_id)
            if row:
                if (
                    (row.get("action_id") and str(row["action_id"]) != action_id)
                    or (row.get("project_id") and str(row["project_id"]) != project_id)
                    or (row.get("product_id") and str(row["product_id"]) != product_id)
                ):
                    raise ValueError("Linked snapshot scope conflict")
                records.append(sanitize(row))
        # Include project/product-scoped receipts whose experiment was removed.
        for row in store.list_namespace(namespace):
            if owned(row, project_id, product_id) and str(row.get("action_id")) not in action_ids:
                records.append(sanitize(row))
        data[namespace] = records

    workers = [worker_view(store.get("worker_heartbeat", name), name, now) for name in WORKERS]
    # Global research FloodWait applies across products. Export timing only.
    waits = [
        r
        for r in store.list_namespace("telegram_research_flood_wait")
        if (timestamp(r.get("blocked_until")) or datetime.min.replace(tzinfo=UTC)) > now
    ]
    longest_wait = max((timestamp(r["blocked_until"]) for r in waits), default=None)
    flood_until = longest_wait.isoformat() if longest_wait else None
    project_auth = (data["customer_telegram_automation_authorization"] or [{}])[0]
    connection = (data["customer_telegram_connection"] or [{}])[0]
    guard = (data["customer_telegram_publish_guard"] or [{}])[0]
    recent = [
        r
        for r in guard.get("history", [])
        if (at := timestamp(r.get("published_at"))) and now - timedelta(hours=24) <= at <= now
    ]
    blockers = []
    if (project.get("channel_preferences") or {}).get("TELEGRAM") != "AUTO":
        blockers.append("TELEGRAM_NOT_AUTO")
    if (project.get("channel_publisher_modes") or {}).get("TELEGRAM") != "CLIENT_OWNED":
        blockers.append("PUBLISHER_NOT_CLIENT_OWNED")
    if project_auth.get("status") != "ENABLED":
        blockers.append("AUTOMATION_NOT_ENABLED")
    if connection.get("status") != "ACTIVE":
        blockers.append("CONNECTION_NOT_ACTIVE")
    try:
        cap = int(project_auth.get("max_publishes_per_day") or 1)
        if cap < 1:
            blockers.append("DAILY_PUBLISH_CAP_INVALID")
        elif len(recent) >= cap:
            blockers.append("DAILY_PUBLISH_CAP_REACHED")
    except (TypeError, ValueError):
        blockers.append("DAILY_PUBLISH_CAP_INVALID")
    if flood_until:
        blockers.append("RESEARCH_FLOOD_WAIT")
    if not workers[0]["healthy"]:
        blockers.append("AUTONOMOUS_WORKER_UNHEALTHY")
    # Projections deliberately omit credentials and unknown schema fields.
    coverage = {
        ns: {"status": "PRESENT" if rows else "NO_SAVED_DATA", "count": len(rows)}
        for ns, rows in data.items()
    }
    stages = data["telegram_discovery_stage"]
    runs = {}
    for row in stages:
        runs.setdefault(str(row.get("run_id") or "UNKNOWN"), set()).add(row.get("stage"))
    incomplete_runs = sorted(
        key for key, found in runs.items() if found != {"registry", "native", "catalog", "paid"}
    )
    pending_runs = sorted(
        {str(row.get("run_id") or "UNKNOWN") for row in stages if row.get("status") == "PENDING"}
    )
    coverage["search_history"] = {
        "status": "RETAINED_ONLY",
        "saved_run_count": len(runs),
        "incomplete_run_ids": incomplete_runs,
        "pending_run_ids": pending_runs,
        "retention_days": 30,
        "max_runs": 64,
        "detail": "All retained stages exported. Older/overwritten checkpoints cannot be recovered.",
    }
    coverage["publishing_history"] = {
        "status": "RETAINED_ONLY",
        "linked_action_count": len(action_ids),
        "missing_action_ids": sorted(action_ids - {str(r.get("id")) for r in actions}),
        "detail": (
            "Owned experiments/actions and linked receipts/observations. At most 50 observation events; "
            "unscoped orphan records cannot be attributed. Failures before persistence need logs."
        ),
    }
    coverage["generation_history"] = {
        "status": "RETAINED_ONLY",
        "detail": "Saved previews, draft cache and action text only. Uncached calls are log-only; "
        "a current writer setting does not identify the writer of an old draft.",
    }
    return {
        "schema_version": 2,
        "status": "READ_ONLY",
        "generated_at": now.isoformat(),
        "project_id": project_id,
        "product_id": product_id,
        "counts": {ns: len(rows) for ns, rows in data.items()},
        "data": data,
        "coverage": coverage,
        "projection": {
            "policy": "EXPLICIT_FIELD_ALLOWLIST",
            "omitted_field_count": len(omitted_fields),
            "detail": "Credentials and unknown fields are omitted, not represented as complete raw data.",
        },
        "workers": {
            "scope": "GLOBAL_SHARED_WORKERS",
            "items": workers,
            "history_status": "LATEST_HEARTBEATS_ONLY",
        },
        "automation": {
            "assessment": "SAVED_GATES_ONLY",
            "blockers": blockers,
            "publishes_last_24h": len(recent),
            "research_blocked_until": flood_until,
            "send_authorized": False,
            "not_checked": [
                "remote session validity",
                "target permissions",
                "current funding/mandate",
                "current provider reachability",
                "per-action approval",
            ],
        },
        "logs": {"status": "NOT_COLLECTED", "events": []},
        "not_covered": ["deleted or overwritten history", "unscoped orphan records", "remote Telegram state"],
        "side_effects": {
            "provider_calls": 0,
            "llm_calls": 0,
            "search_calls": 0,
            "publish_calls": 0,
            "database_writes": 0,
            "restarts": 0,
        },
    }


class ReadOnlySnapshotStore:
    """SELECT-only adapter; transaction settings are enforced before constructing it."""

    def __init__(self, session):
        self.session = session
        self.scope = None
        self.action_ids = set()
        self.experiment_ids = set()
        self.opp_ids = set()
        self.icp_ids = set()

    def get(self, namespace, entity_key):
        from sqlalchemy import or_, select

        from app.runtime_models import RuntimeSnapshot

        payload = RuntimeSnapshot.payload
        statement = select(payload).where(
            RuntimeSnapshot.namespace == namespace,
            RuntimeSnapshot.entity_key == entity_key,
        )
        if namespace == "distribution_identity":
            project_id, product_id = self.scope
            project = payload["project_id"].astext
            product = payload["product_id"].astext
            profile = payload["profile_config"]
            statement = statement.where(
                payload["platform"].astext == "TELEGRAM",
                profile["customer_project_id"].astext == project_id,
                profile["publisher_mode"].astext == "CLIENT_OWNED",
                or_(project.is_(None), project == "", project == project_id),
                or_(product.is_(None), product == "", product == product_id),
            )
        return self.session.scalar(statement)

    def list_namespace(self, namespace):
        from sqlalchemy import and_, or_, select

        from app.runtime_models import RuntimeSnapshot

        payload = RuntimeSnapshot.payload
        statement = select(payload).where(RuntimeSnapshot.namespace == namespace)
        if self.scope:
            project_id, product_id = self.scope
            project = payload["project_id"].astext
            product = payload["product_id"].astext
            explicit_owner = or_(
                and_(project == project_id, or_(product.is_(None), product == "", product == product_id)),
                and_(or_(project.is_(None), project == ""), product == product_id),
            )
            if namespace in SCOPED_COLLECTIONS or namespace in {
                "distribution_experiment",
                "customer_telegram_publish_receipt",
                "customer_telegram_publish_observation",
            }:
                statement = statement.where(explicit_owner)
            elif namespace == "campaign_slot":
                slot_project = payload["metadata"]["customer_project_id"].astext
                statement = statement.where(
                    explicit_owner,
                    product == product_id,
                    payload["platform"].astext == "TELEGRAM",
                    or_(slot_project.is_(None), slot_project == project_id),
                )
            elif namespace == "distribution_action":
                statement = statement.where(
                    or_(
                        payload["id"].astext.in_(sorted(self.action_ids)),
                        payload["experiment_id"].astext.in_(sorted(self.experiment_ids)),
                    )
                )
            elif namespace == "audience_distribution_opportunity":
                statement = statement.where(
                    or_(
                        payload["id"].astext.in_(sorted(self.opp_ids)),
                        payload["icp_id"].astext.in_(sorted(self.icp_ids)),
                    )
                )
            elif namespace == "autonomous_growth_run":
                statement = statement.where(payload["decisions"].contains([{"product_id": product_id}]))
        return self.session.scalars(statement.order_by(RuntimeSnapshot.entity_key)).all()


def runtime_info(product_id=None):
    from app.config import get_settings
    from app.telegram_writer_v18 import PROMPT_VERSION, STANDALONE_PROMPT_VERSION

    settings = get_settings()
    examples = {"status": "DISABLED"}
    if settings.telegram_writer_examples_path.strip():
        try:
            from app.telegram_writer_examples import writer_examples

            selected = writer_examples(product_id)
            examples = {
                "status": "ACTIVE_FOR_PRODUCT" if selected else "OTHER_PRODUCT",
                "version": selected.version if selected else None,
            }
        except Exception as exc:
            examples = {"status": "UNREADABLE", "error_type": type(exc).__name__}
    # No environment dumps or secret values, not even secret references.
    return {
        "release_sha": os.environ.get("PARTIZAN_RELEASE_SHA", "unknown"),
        "telegram_writer_v18_enabled": settings.telegram_writer_v18_enabled,
        "selected_writer": "v18.6" if settings.telegram_writer_v18_enabled else "legacy",
        "message_prompt_version": PROMPT_VERSION,
        "standalone_prompt_version": STANDALONE_PROMPT_VERSION,
        "persisted_voice_writer_enabled": settings.persisted_voice_writer_enabled,
        "writer_examples": examples,
        "telegram_research_provider": settings.telegram_research_provider,
        "telegram_research_public_ready": settings.telegram_research_public_ready,
        "research_credentials_configured": bool(
            settings.telegram_research_api_id
            and settings.telegram_research_api_hash
            and settings.telegram_research_session
        ),
        "telegram_catalog_discovery_enabled": settings.telegram_catalog_discovery_enabled,
        "telegram_paid_discovery_enabled": settings.telegram_paid_discovery_enabled,
        "telegram_audience_semantic_enabled": settings.telegram_audience_semantic_enabled,
        "telegram_client_publish_provider": settings.telegram_client_publish_provider,
        "telegram_client_publish_public_ready": settings.telegram_client_publish_public_ready,
        "publish_credentials_configured": bool(
            settings.telegram_client_publish_api_id and settings.telegram_client_publish_api_hash
        ),
        "secret_encryption_configured": bool(settings.provider_secret_encryption_key),
        "observed_at": datetime.now(UTC).isoformat(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", type=UUID, required=True)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--runtime-only", action="store_true")
    parser.add_argument("--product-id", type=UUID)
    args = parser.parse_args()
    try:
        if not re.fullmatch(r"[0-9a-f]{40}", args.expected_release) or (
            os.environ.get("PARTIZAN_RELEASE_SHA") != args.expected_release
        ):
            raise ValueError("Release mismatch")
        runtime = runtime_info(args.product_id)
        if args.runtime_only:
            print(json.dumps(runtime))
            return 0
        from sqlalchemy import text

        from app.config import get_settings
        from app.db import get_sync_session_factory

        if get_settings().runtime_storage != "database":
            raise ValueError("Persistent database required")
        with get_sync_session_factory()() as session:
            session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            session.execute(text("SET LOCAL statement_timeout = '30s'"))
            result = build(ReadOnlySnapshotStore(session), args.project_id)
            session.rollback()
        result["runtime"] = {"api": runtime_info(result["product_id"])}
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0
    except Exception as exc:
        # Exception messages/tracebacks can include credentials or customer data.
        print(json.dumps({"status": "DIAGNOSTICS_FAILED", "error_type": type(exc).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
