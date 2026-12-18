"""A fresh reviewed schedule is not a fresh budget, authorization or identity."""

from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import test_project_profile_allocation as base
from test_project_profile_allocation import CANDIDATES, COMMUNITY, NOW, REQ, SETTINGS
from test_project_profile_allocation import data as data
from test_project_profile_execution import Adapter
from test_project_profile_lifecycle import activate, close, seed

from app.account_pool_store import SESSION_NAMESPACE
from app.account_pool_telegram import parse_telegram_applications
from app.autonomy_schemas import GrowthMandateUpsertRequest
from app.autonomy_service import GrowthMandateService
from app.community_catalog import CommunityCatalog, FactAttributes, FitAssessment, FitContext
from app.community_targets import AccountIdentity, CommunityTargets
from app.config import get_settings
from app.customer_growth_plan_routes import GrowthPlanInput, _input_fields
from app.growth_balance import GROWTH_BALANCE_TOPUP_NAMESPACE
from app.project_growth_plan_store import GrowthPlanVersionStore, fingerprint
from app.project_growth_snapshot import ProjectGrowthSnapshotService
from app.project_profile_allocation import (
    ALLOCATION_DECISION_HISTORY,
    ALLOCATION_DECISION_NAMESPACE,
    CAPACITY_NAMESPACE,
    preview_profile_allocation,
    save_reviewed_allocation,
)
from app.project_profile_assignments import CLAIMS, SCOPES, AssignmentError, ProfileAssignments
from app.project_profile_execution import (
    CHARGES,
    HOLDS,
    RECEIPTS,
    ActionIntent,
    ExecutionPolicy,
    ProfileExecution,
    settled_publication_fees,
)
from app.project_profile_lifecycle import CLOSED, ProfileLifecycle
from app.project_profile_strategy import resolve_strategy_context

DAY_TWO = NOW + timedelta(days=1, minutes=20)


def _save(store, ctx, revision=0, now=NOW, candidates=CANDIDATES):
    args = dict(
        project_id=UUID(ctx.project_id), expected_plan_revision=ctx.plan_revision,
        segment_id=UUID(ctx.segment_id), requirement=REQ, candidates=candidates, now=now,
    )
    preview = preview_profile_allocation(store, SETTINGS, **args)
    args.update(
        expected_revision=revision, expected_snapshot_hash=preview["snapshot_hash"], reviewer_id=uuid4(),
    )
    saved = save_reviewed_allocation(store, SETTINGS, **args)
    assert save_reviewed_allocation(store, SETTINGS, **args) == saved
    return saved


def _bind(service, ctx, version, account_id, now):
    return service.assign(
        ctx, strategy_id=version.strategy_id, strategy_revision=version.revision,
        account_id=account_id, request_id=uuid4(), expected_revision=0, now=now,
        role="PUBLISH", requirement=REQ,
    )


def _logical_claim(service, binding):
    return service.reserve_action(
        binding.project_id, binding.id, generation=binding.generation,
        expected_binding_revision=binding.revision, action_id=uuid4(), candidate=CANDIDATES[0],
        slot_at=NOW + timedelta(minutes=10), now=NOW,
    )


def _start(data):
    store, ctx, version, accounts, _ = data
    first = _save(store, ctx)
    service = ProfileAssignments(store, parse_telegram_applications(base.CONFIG))
    lifecycle = ProfileLifecycle(service)
    b = _bind(service, ctx, version, accounts[0][0], NOW)
    seed(lifecycle, b)
    return first, lifecycle, b


def test_cancelled_logical_claim_can_be_replanned_only_after_verified_cleanup(data):
    store, ctx, version, accounts, _ = data
    first, lifecycle, b = _start(data)
    claim = _logical_claim(lifecycle.assignments, b)
    with pytest.raises(ValueError, match="ALLOCATION_REVIEW_IN_USE"):
        _save(store, ctx, 1)
    assert close(lifecycle, b).status == "CLOSED"
    assert store.get(CLAIMS, f"{ctx.project_id}:{claim.action_id}")["status"] == "PROVEN_NO_EFFECT"
    assert lifecycle.scope(ctx.project_id)["min_allocation_revision"] == 2
    second = _save(store, ctx, 1)
    assert second["revision"] == 2 and second["selected_actions"] == 3
    assert second["carried_fee_micros"] == 0
    assert store.get(ALLOCATION_DECISION_HISTORY, f"{ctx.project_id}:1") == first
    with pytest.raises(AssignmentError, match="binding_unavailable"):
        _logical_claim(lifecycle.assignments, b)
    current = _bind(lifecycle.assignments, ctx, version, accounts[0][0], NOW)
    assert current.generation != b.generation and current.allocation_revision == 2
    assert _logical_claim(lifecycle.assignments, current).target_key == claim.target_key


@pytest.mark.parametrize(
    "fault", ["unknown", "missing_cleanup", "missing_history", "unpriced", "pending_hold"],
)
def test_no_renewal_without_a_terminal_reconciled_history(data, fault):
    store, ctx, _, _, _ = data
    first, lifecycle, b = _start(data)
    claim = _logical_claim(lifecycle.assignments, b)
    if fault in {"unknown", "unpriced"}:
        lifecycle.assignments.close_action(
            ctx.project_id, b.id, generation=b.generation, action_id=claim.action_id, now=NOW,
            outcome="UNKNOWN" if fault == "unknown" else "SIMULATED_CONFIRMED",
        )
    if fault != "unknown":
        close(lifecycle, b)
    if fault == "missing_cleanup":
        store.delete(CLOSED, f"{b.id}:{b.generation}")
    if fault == "missing_history":
        store.delete(ALLOCATION_DECISION_HISTORY, f"{ctx.project_id}:1")
    if fault == "pending_hold":
        store.put(HOLDS, "orphan", {"project_id": ctx.project_id, "p7_synthetic": True, "amount_micros": 10})
    before = deepcopy(store._payloads)
    errors = "ALLOCATION_(REVIEW_IN_USE|RECONCILIATION_REQUIRED|SNAPSHOT_CHANGED)"
    if fault == "pending_hold":
        errors += "|GROWTH_PLAN_STALE"
    with pytest.raises(ValueError, match=errors):
        _save(store, ctx, 1)
    assert store._payloads == before and store.get(ALLOCATION_DECISION_NAMESPACE, ctx.project_id) == first


def test_claim_rollover_requires_an_isolated_store(data, monkeypatch):
    store, ctx, _, _, _ = data
    first, lifecycle, binding = _start(data)
    _logical_claim(lifecycle.assignments, binding)
    close(lifecycle, binding)
    monkeypatch.setattr(store, "ephemeral", False)
    with pytest.raises(ValueError, match="ALLOCATION_RECONCILIATION_REQUIRED"):
        _save(store, ctx, 1)
    assert store.get(ALLOCATION_DECISION_NAMESPACE, ctx.project_id) == first


@pytest.mark.parametrize("source", ["scope", "catalog"])
def test_concurrent_scope_change_blocks_renewal(data, monkeypatch, source):
    store, ctx, _, _, _ = data
    first, lifecycle, b = _start(data)
    _logical_claim(lifecycle.assignments, b)
    close(lifecycle, b)
    replace = store.replace_snapshots

    def race(changes):
        from app.community_evidence_revision import EVIDENCE_REVISION

        namespace, key = (SCOPES, ctx.project_id) if source == "scope" else (EVIDENCE_REVISION, "global")
        scope = store.get(namespace, key)
        store.put(namespace, key, {**scope, "revision": scope["revision"] + 1})
        return replace(changes)

    monkeypatch.setattr(store, "replace_snapshots", race)
    with pytest.raises(ValueError, match="ALLOCATION_SNAPSHOT_CHANGED"):
        _save(store, ctx, 1)
    assert store.get(ALLOCATION_DECISION_NAMESPACE, ctx.project_id) == first
    assert not store.get(ALLOCATION_DECISION_HISTORY, f"{ctx.project_id}:2")


@pytest.fixture
def long_plan(monkeypatch):
    """Let only the P2 tariff and hypothesis outlive the first schedule."""
    original = base._save_scope

    def extended(store):
        with monkeypatch.context() as patch:
            patch.setattr(base, "END", NOW + timedelta(days=3))
            return original(store)

    monkeypatch.setattr(base, "_save_scope", extended)
    monkeypatch.setattr(get_settings(), "partizan_telegram_execution_fee_usd", 2.0)


def _refresh(store, ctx, version, accounts, evidence):
    # The project funding and fee facts changed. Re-snapshot explicitly,
    # preserving the original project, hypothesis, goal, and history.
    project = store.get("customer_acquisition_projects", ctx.project_id)
    snapshot = ProjectGrowthSnapshotService(store).capture(project, days=30, now=DAY_TWO)
    inputs = _input_fields(snapshot, GrowthPlanInput(days=30, target_customers=2, budget_usd="120"))
    GrowthPlanVersionStore(store).save(
        ctx.project_id, ctx.product_id, expected_revision=1, idempotency_key="renewal",
        request_hash=fingerprint(inputs), payload={
            **inputs, "input_digest": fingerprint(inputs), "snapshot_hash": fingerprint(inputs),
            "goal_event": snapshot.goal_event, "quote": {"selected": None},
        }, now=DAY_TWO,
    )
    current = resolve_strategy_context(
        store, ctx.project_id, ctx.segment_id, now=DAY_TWO, expected_plan_revision=2,
    )
    expiry = DAY_TWO + timedelta(minutes=20)
    catalog = CommunityCatalog(store)
    catalog.set_permission(
        "fixture", source_revision="v1", source_kind="SYNTHETIC", scope="GLOBAL",
        project_id=None, purposes=("STORE", "REUSE"), basis_id="fixture",
        expires_at=expiry, expected_revision=1, now=DAY_TWO,
    )
    facts = catalog.put_facts(
        COMMUNITY, project_id=ctx.project_id, source_id="fixture", source_revision="v1",
        attributes=FactAttributes(languages=("en",), markets=("US",)), method="fixture_v1",
        verified_at=DAY_TWO, expires_at=expiry, expected_revision=1, now=DAY_TWO,
    )
    catalog.record_fit(
        FitContext(ctx.project_id, ctx.product_id, ctx.product_revision, ctx.segment_id, ctx.segment_revision,
                   COMMUNITY, facts.revision),
        method=version.spec.method, assessment=FitAssessment("CONFIRMED", "manual_review"),
        manual=True, ttl=timedelta(minutes=20), expected_revision=0, now=DAY_TWO,
    )
    next_evidence = deepcopy(evidence)
    next_evidence.update(
        revision=2, plan_revision=2, plan_id=current.plan_id, input_digest=current.input_digest,
        observed_at=DAY_TWO.isoformat(), valid_until=expiry.isoformat(),
        community_limits={COMMUNITY.key: 2},
    )
    for account, (_, sid), candidate in zip(next_evidence["accounts"], accounts, CANDIDATES, strict=True):
        session = store.get(SESSION_NAMESPACE, sid)
        store.put(SESSION_NAMESPACE, sid, {**session, "revision": 1, "last_checked_at": DAY_TWO.isoformat()})
        account.update(session_revision=1, slots=[(DAY_TWO + timedelta(minutes=5)).isoformat()])
        CommunityTargets(store).record_access(
            AccountIdentity(account["native_id"]), candidate, read_state="ALLOWED", write_state="ALLOWED",
            checked_at=DAY_TWO, expires_at=expiry, expected_revision=1,
        )
    store.put(CAPACITY_NAMESPACE, ctx.project_id, next_evidence)
    return current


def _publish(service, binding, slot, now, revision, adapter):
    end = now + timedelta(minutes=18)
    service.configure(
        ExecutionPolicy(
            binding.project_id, binding.product_id, binding.plan_revision, str(uuid4()), end,
            10000, 10000, 0, 3000, {"PUBLISH": 200},
        ),
        now=now, expected_revision=revision - 1,
    )
    candidate = next(c for c in CANDIDATES if c.key == slot["candidate_key"])
    intent = ActionIntent(
        binding.project_id, binding.id, binding.generation, binding.revision, str(uuid4()),
        "PUBLISH", "MANUAL", "Synthetic material", candidate, datetime.fromisoformat(slot["at"]),
    )
    service.approve(intent, reviewer_id=uuid4(), now=now, valid_until=end)
    service.reserve(binding.project_id, intent.action_id, content=intent.content, now=now)
    outcome = service.dispatch(
        binding.project_id, intent.action_id, content=intent.content, adapter=adapter, now=intent.slot_at,
    )
    assert outcome["status"] == "CONFIRMED"
    return intent


def test_same_project_second_day_preserves_historical_caps_dedup_receipts_and_spend(long_plan, data):
    store, ctx, version, accounts, evidence = data
    first, lifecycle, binding = _start(data)
    active = activate(lifecycle, binding, now=NOW)
    store.put(GROWTH_BALANCE_TOPUP_NAMESPACE, str(uuid4()), {
        "project_id": ctx.project_id, "state": "PAID", "amount_cents": 600,
    })
    GrowthMandateService(store).upsert(UUID(ctx.product_id), GrowthMandateUpsertRequest(
        total_budget_cap=6, max_autonomous_spend_per_experiment=2, max_autonomous_spend_per_day=6,
        allowed_platforms=["TELEGRAM"], allowed_actions=["COMMENT"], autonomous_prepare=True,
    ))
    adapter = Adapter()
    service = ProfileExecution(lifecycle.assignments)
    slot = next(s for s in first["slots"] if s["account_id"] == binding.account_id)
    action = _publish(service, active, slot, NOW, 1, adapter)
    assert close(lifecycle, active, now=action.slot_at).status == "CLOSED"
    current = _refresh(store, ctx, version, accounts, evidence)
    preview = base._preview(store, current, now=DAY_TWO)
    assert preview["options"][-1]["capacity"] == 1  # 2 approved for community, 1 already published.
    assert preview["options"][-1]["unspent_usd"] == "8"  # $12 cap less $2 historic and $2 proposed.
    op = service.get(ctx.project_id, action.action_id)
    receipt_id = op["last_receipt_id"]
    record = store.get(RECEIPTS, receipt_id)
    store.delete(RECEIPTS, receipt_id)
    with pytest.raises(ValueError, match="ALLOCATION_RECONCILIATION_REQUIRED"):
        _save(store, current, 1, now=DAY_TWO)
    store.put(RECEIPTS, receipt_id, record)
    # A changed tariff cannot price yesterday's charge retroactively.
    claims = store.list_namespace(CLAIMS, match={"project_id": current.project_id})
    def check_invalid_fee():
        with pytest.raises(ValueError, match="ALLOCATION_RECONCILIATION_REQUIRED"):
            settled_publication_fees(store, current.project_id, claims, Decimal("2"), [])

    store.put(RECEIPTS, receipt_id, {**record, "receipt": {
        **record["receipt"], "internal_cost_micros": record["receipt"]["internal_cost_micros"] + 1,
    }})
    check_invalid_fee()
    store.put(RECEIPTS, receipt_id, record)
    charge = store.list_namespace(CHARGES)[0]
    store.put(CHARGES, "duplicate", charge)
    check_invalid_fee()
    store.delete(CHARGES, "duplicate")
    key = f"{ctx.project_id}:{charge['charge_key']}"
    store.put(CHARGES, key, {**charge, "created_at": NOW.isoformat()})
    check_invalid_fee()
    store.put(CHARGES, key, charge)
    with pytest.raises(ValueError, match="ALLOCATION_RECONCILIATION_REQUIRED"):
        settled_publication_fees(store, current.project_id, claims, Decimal("2.01"), [])
    assert store.get(ALLOCATION_DECISION_NAMESPACE, current.project_id) == first
    second = _save(store, current, 1, now=DAY_TWO)
    assert second["carried_fee_micros"] == 2_000_000
    assert second["selected_actions"] == 1 and second["selected_spend_usd"] == "2"
    assert second["slots"][0]["target_key"] != slot["target_key"]
    next_binding = _bind(lifecycle.assignments, current, version, second["eligible_account_ids"][0], DAY_TWO)
    assert next_binding.account_id != binding.account_id and next_binding.generation != binding.generation
    seed(lifecycle, next_binding)
    fresh = activate(lifecycle, next_binding, now=DAY_TWO)
    restarted = ProfileExecution(lifecycle.assignments)
    _publish(restarted, fresh, second["slots"][0], DAY_TWO, 2, adapter)
    assert restarted.dispatch(
        ctx.project_id, action.action_id, content=action.content, adapter=adapter, now=DAY_TWO,
    ) == op
    assert adapter.calls == 2 and len(store.list_namespace(CHARGES)) == 2 and not store.list_namespace(HOLDS)
    report = restarted.report(ctx.project_id)
    assert report["revenue_micros"] == 4_000_000 and report["confirmed_placements"] == 2
    assert store.get(ALLOCATION_DECISION_HISTORY, f"{ctx.project_id}:1") == first
