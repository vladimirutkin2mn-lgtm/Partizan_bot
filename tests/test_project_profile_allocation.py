"""P5 integration on synthetic reviewed inputs only; no external clients."""
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from app.account_pool_store import (
    ACCOUNT_NAMESPACE,
    NATIVE_INDEX_NAMESPACE,
    SESSION_NAMESPACE,
    VAULT_NAMESPACE,
)
from app.account_pool_telegram import parse_telegram_applications
from app.community_catalog import (
    CommunityCatalog,
    CommunityIdentity,
    FactAttributes,
    FitAssessment,
    FitContext,
)
from app.community_targets import AccountIdentity, CommunityTargets, TargetCandidate
from app.config import Settings
from app.customer_growth_plan_routes import GrowthPlanInput, _input_fields
from app.product_revisions import product_revision
from app.project_growth_plan_store import GrowthPlanVersionStore, fingerprint
from app.project_growth_snapshot import PLANNING_EVIDENCE_NAMESPACE, ProjectGrowthSnapshotService
from app.project_profile_allocation import (
    ALLOCATION_DECISION_HISTORY,
    ALLOCATION_DECISION_NAMESPACE,
    CAPACITY_NAMESPACE,
    preview_profile_allocation,
    reviewed_allocation,
    save_reviewed_allocation,
)
from app.project_profile_assignments import BINDINGS, CLAIMS
from app.project_profile_strategy import (
    StrategyRequirement,
    StrategySpec,
    StrategyVersionStore,
    resolve_strategy_plan,
)
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
END = NOW + timedelta(minutes=20)
REQ = StrategyRequirement("en", "US", ("COMMENT",))
COMMUNITY = CommunityIdentity(4567890, "CHANNEL", "CHANNEL")
CANDIDATES = tuple(TargetCandidate(COMMUNITY, "COMMENT", post_id=key) for key in (81001, 81002, 81003))
CONFIG = SecretStr(json.dumps({"synthetic": {
    "api_id": 12345, "api_hash": "a" * 32, "roles": ["PUBLISH"],
}}))
SETTINGS = Settings(account_pool_enabled=True, account_pool_telegram_applications=CONFIG)


def _at(delta):
    return (NOW + delta).isoformat()


def _save_scope(store):
    project, product, segment = [str(uuid4()) for _ in range(3)]
    project_row = {
        "id": project, "product_id": product, "budget_usd": "120",
        "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    }
    product_row = {
        "id": product, "status": "CONFIRMED", "name": "Synthetic planning test",
        "allowed_channels": ["TELEGRAM"],
    }
    selected = _at(timedelta(days=-60))
    key_at = _at(timedelta(days=-50))
    goal_revision = uuid4().hex
    store.put("customer_acquisition_projects", project, project_row)
    store.put("product_intake", product, {"product": product_row})
    store.put("icp_generation", product, {
        "product_id": product, "product_revision_id": product_revision(product_row),
        "icps": [{"id": segment, "product_id": product, "title": "Synthetic small business"}],
    })
    store.put("customer_results_connection", product, {
        "project_id": project, "revision": goal_revision, "asset_type": "bot",
        "event_type": "BOT_START", "selected_at": selected,
    })
    store.put("distribution_event_ingestion_key", product, {
        "product_id": product, "key_digest": "synthetic-secret", "created_at": key_at,
    })
    store.put("customer_results_connection_test", f"{goal_revision}:{key_at}", {
        "verified_at": _at(timedelta(days=-49)),
    })
    store.put("customer_telegram_connection", project, {
        "project_id": project, "status": "ACTIVE", "telegram_user_id": 1234,
        "connected_at": key_at, "last_verified_at": key_at,
    })
    store.put("customer_telegram_automation_authorization", project, {
        "project_id": project, "status": "ENABLED", "max_publishes_per_day": 3,
        "authorized_at": selected,
    })
    snapshot = ProjectGrowthSnapshotService(store).capture(project_row, days=30, now=NOW)
    scope = {
        field: getattr(snapshot, field)
        for field in (
            "project_id", "product_id", "product_revision", "goal_event", "goal_revision",
            "goal_key_issued_at", "telegram_connection_revision", "telegram_authorization_revision",
        )
    }
    horizon_start = NOW - timedelta(minutes=1)
    store.put(PLANNING_EVIDENCE_NAMESPACE, project, {
        **scope, "approved": True, "mechanism": "TELEGRAM_COMMUNITY", "days": 30,
        "observed_at": _at(timedelta(minutes=-2)),
        "horizon_start": horizon_start.isoformat(),
        "horizon_end": (horizon_start + timedelta(days=30)).isoformat(),
        "valid_until": END.isoformat(),
        "tariff": {"source": "verified_customer_tariff", "revision": "t1",
                   "all_in_confirmed": True, "fixed_cost_usd": "0", "price_per_action_usd": "2",
                   "free_tariff_allowed": False},
        "capacity": {"source": "verified_compatible_schedule", "revision": "c1",
                     "available_profiles": 1, "actions_per_profile_day": 3, "project_limit": 90,
                     "unique_targets": 1, "profile_capacities": [0, 1]},
        "conversion": {"source": "verified_mature_unique_cohort", "revision": "r1",
                       "coverage_complete": True, "attribution_level": "ACTION",
                       "confirmed_placements": 40, "unique_customers": 20,
                       "cohort_start": _at(timedelta(days=-35)), "cohort_end": _at(timedelta(days=-25)),
                       "matured_at": _at(timedelta(days=-20))},
    })
    snapshot = ProjectGrowthSnapshotService(store).capture(project_row, days=30, now=NOW)
    assert snapshot.planning.customers_per_action == Decimal("0.5")
    request = GrowthPlanInput(days=30, target_customers=2, budget_usd="120")
    inputs = _input_fields(snapshot, request)
    GrowthPlanVersionStore(store).save(
        project, product, expected_revision=0, idempotency_key="fixture",
        request_hash=fingerprint(inputs), payload={
            **inputs, "input_digest": fingerprint(inputs), "snapshot_hash": fingerprint(inputs),
            "goal_event": snapshot.goal_event, "quote": {"selected": None},
        }, now=NOW,
    )
    context, _, _ = resolve_strategy_plan(store, project, segment, now=NOW, expected_plan_revision=1)
    spec = StrategySpec(
        language="en", market="US", formats=("COMMENT", "DISCUSSION"), method="fixture_v1",
        filters=FactAttributes(languages=("en",), markets=("US",)),
        need="Synthetic need", positioning="Reviewed positioning", offer="Reviewed offer",
        interest_mechanism="Reviewed use case", event_path="Verified result event",
        success_criterion="Observed signups", stop_condition="Stop at reviewed cap",
        sample_size=3, max_placements=8, max_test_spend_usd=Decimal("12"),
        valid_until=END, approval_ref="fixture_review",
    )
    version = StrategyVersionStore(store).save_reviewed(
        context, spec, expected_revision=0, idempotency_key="reviewed", now=NOW,
    )
    return context, version


def _pool_account(store, native, *, status="AUTHORIZED"):
    app = parse_telegram_applications(CONFIG)["synthetic"]
    account, session, secret = str(uuid4()), str(uuid4()), str(uuid4())
    store.put(VAULT_NAMESPACE, secret, {"kind": "SESSION", "ciphertext": "opaque-synthetic"})
    store.put(ACCOUNT_NAMESPACE, account, {
        "id": account, "platform": "TELEGRAM", "native_id": native, "ownership": "PARTIZAN",
        "status": status, "revision": 0, "session_ids": {"PUBLISH": session},
        "username": f"fixture{native}" if status == "AUTHORIZED" else None,
    })
    store.put(NATIVE_INDEX_NAMESPACE, f"TELEGRAM:{native}", {"account_id": account})
    store.put(SESSION_NAMESPACE, session, {
        "id": session, "account_id": account, "native_id": native, "role": "PUBLISH",
        "status": "ACTIVE", "secret_ref": secret, "revision": 0,
        "application_id": app.name, "application_revision": app.revision,
        "last_checked_at": NOW.isoformat(),
    })
    return account, session


@pytest.fixture
def data():
    store = MemoryRuntimeStateStore()
    ctx, version = _save_scope(store)
    accounts = [_pool_account(store, native) for native in (520001, 520002, 520003)]
    catalog = CommunityCatalog(store)
    catalog.set_permission(
        "fixture", source_revision="v1", source_kind="SYNTHETIC", scope="GLOBAL",
        project_id=None, purposes=("STORE", "REUSE"), basis_id="fixture",
        expires_at=END, expected_revision=0, now=NOW,
    )
    facts = catalog.put_facts(
        COMMUNITY, project_id=ctx.project_id, source_id="fixture", source_revision="v1",
        attributes=FactAttributes(languages=("en",), markets=("US",)), method="fixture_v1",
        verified_at=NOW, expires_at=END, expected_revision=0, now=NOW,
    )
    catalog.record_fit(
        FitContext(ctx.project_id, ctx.product_id, ctx.product_revision, ctx.segment_id, ctx.segment_revision,
                   COMMUNITY, facts.revision),
        method=version.spec.method, assessment=FitAssessment("CONFIRMED", "manual_review"),
        manual=True, ttl=timedelta(minutes=20), expected_revision=0, now=NOW,
    )
    for native, candidate in zip((520001, 520002, 520003), CANDIDATES, strict=True):
        CommunityTargets(store).record_access(
            AccountIdentity(native), candidate, read_state="ALLOWED", write_state="ALLOWED",
            checked_at=NOW, expires_at=END, expected_revision=0,
        )
    evidence = {
        **{key: getattr(ctx, key) for key in (
            "project_id", "product_id", "product_revision", "segment_id", "segment_revision",
            "goal_revision", "plan_id", "plan_revision", "input_digest",
        )},
        "strategy_id": version.strategy_id, "strategy_revision": version.revision,
        "approved": True, "revision": 1, "reviewed_by": str(uuid4()),
        "observed_at": NOW.isoformat(), "valid_until": END.isoformat(),
        "accounts": [
            {"account_id": account, "native_id": native, "account_revision": 0, "session_revision": 0,
             "languages": ["en"], "markets": ["US"], "slots": [_at(timedelta(minutes=10))]}
            for (account, _), native in zip(accounts, (520001, 520002, 520003), strict=True)
        ],
        "community_limits": {COMMUNITY.key: 3},
    }
    store.put(CAPACITY_NAMESPACE, ctx.project_id, evidence)
    return store, ctx, version, accounts, evidence


def _preview(store, ctx, **changes):
    args = {
        "project_id": UUID(ctx.project_id), "expected_plan_revision": ctx.plan_revision,
        "segment_id": UUID(ctx.segment_id), "requirement": REQ, "candidates": CANDIDATES,
        "now": NOW,
    }
    return preview_profile_allocation(store, SETTINGS, **{**args, **changes})


def test_three_profiles_same_snapshot_and_no_legacy_supply_cap(data):
    store, ctx, _, accounts, _ = data
    before = deepcopy(store._payloads)
    from app.project_profile_allocation_routes import _PreviewResponse

    result = _preview(store, ctx)
    assert _PreviewResponse.model_validate(result).selected_profiles == 3
    assert result["status"] == "PREVIEW" and result["quote_status"] == "ready"
    assert result["selected_profiles"] == 3
    assert [row["capacity"] for row in result["options"]] == [0, 1, 2, 3]
    assert result["options"][-1]["spend_usd"] == "6"
    assert result["execution_authorized"] is result["allocation_authorized"] is False
    assert result["evaluated"] == result["paid_searches"] == 0
    assert store._payloads == before
    for private in (*[a for a, _ in accounts], str(COMMUNITY.peer_id), "520001", "81001"):
        assert private not in json.dumps(result)


def test_approved_capacity_required_and_scope_rechecked(data):
    store, ctx, _, _, evidence = data
    store.put(CAPACITY_NAMESPACE, ctx.project_id, {**evidence, "product_id": str(uuid4())})
    from app.project_profile_allocation_routes import _PreviewResponse

    assert _PreviewResponse.model_validate(_preview(store, ctx)).status == "CAPACITY_EVIDENCE_REQUIRED"
    store.put(CAPACITY_NAMESPACE, ctx.project_id, {**evidence, "approved": False})
    assert _preview(store, ctx)["status"] == "CAPACITY_EVIDENCE_REQUIRED"


def test_cross_project_binding_setup_and_bad_revision_not_counted(data):
    store, ctx, _, accounts, _ = data
    store.put(BINDINGS, "TELEGRAM:520001", {
        "project_id": str(uuid4()), "role": "PUBLISH", "status": "RESERVED",
    })
    account = store.get(ACCOUNT_NAMESPACE, accounts[1][0])
    store.put(ACCOUNT_NAMESPACE, accounts[1][0], {**account, "status": "NEEDS_SETUP"})
    session = store.get(SESSION_NAMESPACE, accounts[2][1])
    store.put(SESSION_NAMESPACE, accounts[2][1], {**session, "revision": 1})
    result = _preview(store, ctx)
    assert result["status"] == "NO_COMPATIBLE_PROFILES" and result["compatible_profiles"] == 0


def test_revoked_fit_rights_and_claims_cannot_be_reused(data):
    store, ctx, version, _, _ = data
    store.put(CLAIMS, "synthetic-claim", {
        "project_id": ctx.project_id, "plan_revision": ctx.plan_revision, "strategy_id": version.strategy_id,
        "strategy_revision": version.revision, "status": "UNKNOWN", "native_key": "TELEGRAM:520001",
        "slot_at": _at(timedelta(minutes=10)), "community_key": COMMUNITY.key,
        "target_key": CommunityTargets(store).resolve(ctx.project_id, CANDIDATES[0]).key,
    })
    result = _preview(store, ctx)
    assert result["options"][-1]["capacity"] == 2
    CommunityCatalog(store).revoke_permission("fixture", expected_revision=1, now=NOW)
    result = _preview(store, ctx)
    assert result["options"][-1]["capacity"] == 0


def test_reviewed_decision_is_exact_and_invalidated_by_evidence_revision(data):
    store, ctx, version, _, evidence = data
    preview = _preview(store, ctx)
    review_args = dict(
        project_id=UUID(ctx.project_id), expected_plan_revision=ctx.plan_revision,
        segment_id=UUID(ctx.segment_id), requirement=REQ, candidates=CANDIDATES,
        now=NOW + timedelta(seconds=1), expected_revision=0,
        expected_snapshot_hash=preview["snapshot_hash"], reviewer_id=uuid4(),
    )
    row = save_reviewed_allocation(store, SETTINGS, **review_args)
    assert save_reviewed_allocation(store, SETTINGS, **review_args) == row
    assert row["selected_profiles"] == row["selected_actions"] == 3
    assert row["execution_authorized"] is False
    assert reviewed_allocation(store, ctx, version, now=review_args["now"]) == row
    assert store.get(ALLOCATION_DECISION_NAMESPACE, ctx.project_id) == row
    store.put(CAPACITY_NAMESPACE, ctx.project_id, {**evidence, "revision": 2})
    assert reviewed_allocation(store, ctx, version, now=NOW) is None


def test_pre_binding_version_history_and_shared_cap(data):
    store, ctx, version, _, evidence = data
    reviewer = uuid4()
    base = dict(
        project_id=UUID(ctx.project_id), expected_plan_revision=ctx.plan_revision,
        segment_id=UUID(ctx.segment_id), requirement=REQ, candidates=CANDIDATES, now=NOW,
        reviewer_id=reviewer,
    )
    first = save_reviewed_allocation(
        store, SETTINGS, expected_revision=0, expected_snapshot_hash=_preview(store, ctx)["snapshot_hash"],
        **base,
    )
    # Three individually available slots, but a single remaining reviewed
    # community limit must not multiply by profile count.
    modified = deepcopy(evidence)
    modified["revision"] = 2
    modified["community_limits"][COMMUNITY.key] = 1
    store.put(CAPACITY_NAMESPACE, ctx.project_id, modified)
    preview = _preview(store, ctx)
    assert [row["capacity"] for row in preview["options"]] == [0, 1, 1, 1]
    second = save_reviewed_allocation(
        store, SETTINGS, expected_revision=1, expected_snapshot_hash=preview["snapshot_hash"], **base,
    )
    assert second["revision"] == 2 and second["selected_actions"] == 1
    assert store.get(ALLOCATION_DECISION_HISTORY, f"{ctx.project_id}:1") == first
    assert store.get(ALLOCATION_DECISION_HISTORY, f"{ctx.project_id}:2") == second
    assert reviewed_allocation(store, ctx, version, now=NOW) == second
    store.put(ALLOCATION_DECISION_NAMESPACE, ctx.project_id, {**second, "selected_spend_usd": "1"})
    assert reviewed_allocation(store, ctx, version, now=NOW) is None


def test_selected_account_ban_blocks_every_profile_on_same_snapshot(data):
    store, ctx, _, _, _ = data
    CommunityTargets(store).record_restriction(
        restriction_id=uuid4(), scope="ACCOUNT", community=COMMUNITY, project_id=str(uuid4()),
        account=AccountIdentity(520001), observed_at=NOW, reason_code="ACCOUNT_BANNED",
        source="PROVIDER",
    )
    result = _preview(store, ctx)
    assert result["options"][-1]["capacity"] == 0


def test_project_daily_bound_is_not_per_profile(data):
    store, ctx, _, _, evidence = data
    extra = tuple(TargetCandidate(COMMUNITY, "COMMENT", post_id=key) for key in (81004, 81005, 81006))
    for native, candidate in zip((520001, 520002, 520003), extra, strict=True):
        CommunityTargets(store).record_access(
            AccountIdentity(native), candidate, read_state="ALLOWED", write_state="ALLOWED",
            checked_at=NOW, expires_at=END, expected_revision=0,
        )
    evidence = deepcopy(evidence)
    for account in evidence["accounts"]:
        account["slots"].append(_at(timedelta(minutes=11)))
    evidence["community_limits"][COMMUNITY.key] = 6
    store.put(CAPACITY_NAMESPACE, ctx.project_id, evidence)
    result = _preview(store, ctx, candidates=CANDIDATES + extra)
    assert [row["capacity"] for row in result["options"]] == [0, 2, 3, 3]
