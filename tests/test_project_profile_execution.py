"""P7 only synthetic fixtures, no provider, LLM, checkout or real account calls."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from test_project_profile_assignments import NOW, make_fixture
from test_project_profile_lifecycle import activate, seed, step, stored

from app.autonomy_schemas import GrowthMandateUpsertRequest
from app.autonomy_service import GROWTH_MANDATE_NAMESPACE, GrowthMandateService
from app.community_targets import CommunityTargets
from app.growth_balance import (
    GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE,
    GROWTH_BALANCE_TOPUP_NAMESPACE,
    GrowthBalanceService,
)
from app.project_profile_assignments import CLAIMS, AssignmentError
from app.project_profile_execution import (
    CHARGES,
    COSTS,
    HOLDS,
    OPERATIONS,
    ActionIntent,
    ExecutionError,
    ExecutionPolicy,
    FixtureExecutionAdapter,
    ProfileExecution,
    SyntheticExecutionAdapter,
    SyntheticReceipt,
    micros,
)
from app.project_profile_lifecycle import ProfileLifecycle
from app.runtime_store import MemoryRuntimeStateStore

MINUTE = timedelta(minutes=1)


class Adapter(SyntheticExecutionAdapter):
    def __init__(self, outcome="CONFIRMED", cost=100, callback=None, output=None):
        self.calls = 0
        self.outcome, self.cost, self.callback, self.output = outcome, cost, callback, output

    def execute(self, op):
        self.calls += 1
        if self.callback:
            self.callback(op)
        return SyntheticReceipt(
            str(uuid4()),
            op["project_id"],
            op["action_id"],
            op["generation"],
            self.outcome,
            self.cost,
            self.output,
        )


def setup(store=None, *, accounts=1, funded=10, mandate_cap=1, policy_options=None):
    store = store or MemoryRuntimeStateStore()
    f = make_fixture(store, accounts=accounts)
    lifecycle = ProfileLifecycle(f.service)
    bindings = []
    for i in range(accounts):
        b = f.assign(i)
        seed(lifecycle, b)
        bindings.append(activate(lifecycle, b))
    project, product = f.context.project_id, f.context.product_id
    store.put(
        GROWTH_BALANCE_TOPUP_NAMESPACE,
        str(uuid4()),
        {
            "project_id": project,
            "state": "PAID",
            "amount_cents": funded,
        },
    )
    GrowthMandateService(store).upsert(
        UUID(product),
        GrowthMandateUpsertRequest(
            total_budget_cap=mandate_cap,
            max_autonomous_spend_per_experiment=mandate_cap,
            max_autonomous_spend_per_day=mandate_cap,
            allowed_platforms=["TELEGRAM"],
            allowed_actions=["COMMENT", "REPLY"],
            autonomous_prepare=True,
        ),
    )
    service = ProfileExecution(f.service)
    policy = ExecutionPolicy(
        **{
            **dict(
                project_id=project,
                product_id=product,
                plan_revision=1,
                reviewer_id=str(uuid4()),
                valid_until=NOW + timedelta(hours=1),
                max_internal_micros=10000,
                max_daily_internal_micros=10000,
                min_margin_micros=0,
                max_test_loss_micros=3000,
                cost_caps={
                    "PUBLISH": 200,
                    "HYPOTHESIS": 300,
                    "MATERIAL": 300,
                    "SEARCH": 200,
                    "ACCESS_CHECK": 100,
                },
            ),
            **(policy_options or {}),
        }
    )
    service.configure(policy, now=NOW)
    return f, lifecycle, service, bindings, policy


def intent(
    f, b, *, kind="PUBLISH", index=0, source="MANUAL", content="Synthetic approved material", action=None
):
    target = kind in {"PUBLISH", "MATERIAL", "ACCESS_CHECK"}
    return ActionIntent(
        b.project_id,
        b.id,
        b.generation,
        b.revision,
        action or str(uuid4()),
        kind,
        source,
        content,
        f.candidates[index] if target else None,
        f.slots[index] if target else None,
    )


def approve(service, i):
    return service.approve(i, reviewer_id=str(uuid4()), now=NOW, valid_until=NOW + timedelta(minutes=30))


def reserve(service, i):
    return service.reserve(i.project_id, i.action_id, content=i.content, now=NOW)


def dispatch(service, i, adapter=None, now=None):
    return service.dispatch(
        i.project_id,
        i.action_id,
        content=i.content,
        adapter=adapter or Adapter(),
        now=now or i.slot_at or NOW,
    )


def wallet(f):
    return GrowthBalanceService(f.store).summary(UUID(f.context.project_id), 0)


def test_exactly_once_success_charge_and_cost_use_existing_wallet():
    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    before = wallet(f)
    approve(service, i)
    assert wallet(f) == before
    with pytest.raises(ExecutionError, match="exact_approval_required"):
        service.reserve(i.project_id, i.action_id, content="different", now=NOW)
    op = reserve(service, i)
    assert op["status"] == "RESERVED" and op["price_micros"] == 1000
    assert wallet(f).reserved_usd == 0.001 and wallet(f).spendable_usd == 0.099
    assert reserve(service, i) == op
    a = Adapter()
    result = dispatch(service, i, a)
    assert result["status"] == "CONFIRMED" and result["actual_internal_micros"] == 100
    assert dispatch(service, i, a) == result and a.calls == 1
    assert wallet(f).execution_fee_usd == 0.001 and wallet(f).reserved_usd == 0
    assert wallet(f).spendable_usd == 0.099
    assert len(f.store.list_namespace(CHARGES)) == len(f.store.list_namespace(COSTS)) == 1
    assert f.service.list_claims(b.project_id)[0].status == "SIMULATED_CONFIRMED"


def test_proven_no_effect_releases_fee_retains_internal_cost():
    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    result = dispatch(service, i, Adapter("PROVEN_NO_EFFECT", cost=100))
    assert result["status"] == "PROVEN_NO_EFFECT"
    assert wallet(f).execution_fee_usd == wallet(f).reserved_usd == 0
    assert f.store.list_namespace(COSTS)[0]["amount_micros"] == 100
    assert f.service.list_claims(b.project_id)[0].status == "PROVEN_NO_EFFECT"


def test_unknown_timeout_retains_lock_late_receipt_once_and_isolation():
    f, lifecycle, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)

    def timeout(_):
        raise TimeoutError

    a = Adapter(callback=timeout)
    result = dispatch(service, i, a)
    assert result["status"] == "UNKNOWN" and a.calls == 1
    assert dispatch(service, i, a) == result and a.calls == 1
    assert wallet(f).reserved_usd == 0.001
    assert stored(lifecycle, b).status == "QUARANTINED"
    with pytest.raises(ExecutionError, match="cannot_cancel_dispatched_work"):
        service.cancel(i.project_id, i.action_id, now=NOW)
    with pytest.raises(AssignmentError, match="quarantine_unresolved"):
        step(lifecycle, "retry_release", stored(lifecycle, b), reviewer_id=str(uuid4()))
    receipt = SyntheticReceipt(str(uuid4()), b.project_id, i.action_id, b.generation, "CONFIRMED", 100)
    with pytest.raises(ExecutionError, match="receipt_scope_mismatch"):
        service.reconcile(replace(receipt, project_id=str(uuid4())), now=NOW)
    with pytest.raises(AssignmentError, match="p7_receipt_required"):
        f.close(b, f.service.list_claims(b.project_id)[0], "SIMULATED_CONFIRMED")
    with pytest.raises(ExecutionError, match="receipt_review_required"):
        service.reconcile(receipt, now=NOW)
    closed = service.reconcile(receipt, now=NOW, reviewer_id=str(uuid4()))
    assert service.reconcile(receipt, now=NOW) == closed
    with pytest.raises(ExecutionError, match="receipt_idempotency_conflict"):
        service.reconcile(replace(receipt, internal_cost_micros=101), now=NOW)
    assert wallet(f).execution_fee_usd == 0.001
    released = step(lifecycle, "retry_release", stored(lifecycle, b), reviewer_id=str(uuid4()))
    cleaned = step(lifecycle, "cleanup", released)
    assert step(lifecycle, "finalize_release", cleaned).status == "CLOSED"
    second = make_fixture(f.store, account_ids=f.account_ids, native_ids=f.native_ids)
    next_binding = second.assign()
    assert next_binding.generation != b.generation
    assert service.reconcile(receipt, now=NOW) == closed
    assert second.service.list_project(second.context.project_id) == (next_binding,)


def test_pause_after_approval_and_after_reservation_cancels_without_charge():
    f, lifecycle, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    another = intent(f, b, kind="HYPOTHESIS")
    approve(service, another)
    lifecycle.pause(
        b.project_id,
        reason="TELEGRAM",
        expected_scope_revision=lifecycle.scope(b.project_id)["revision"],
        now=NOW,
    )
    a = Adapter()
    assert dispatch(service, i, a)["status"] == "CANCELLED" and a.calls == 0
    assert wallet(f).reserved_usd == 0 and wallet(f).execution_fee_usd == 0
    with pytest.raises(AssignmentError):
        reserve(service, another)
    assert not f.store.list_namespace(CHARGES)


def test_pause_while_in_flight_does_not_prevent_receipt_or_release_hold_early():
    f, lifecycle, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)

    def during(_):
        lifecycle.disable_channel(
            b.project_id, expected_scope_revision=lifecycle.scope(b.project_id)["revision"], now=NOW
        )
        assert wallet(f).reserved_usd == 0.001
        assert stored(lifecycle, b).status == "RELEASING"

    assert dispatch(service, i, Adapter(callback=during))["status"] == "CONFIRMED"
    assert wallet(f).execution_fee_usd == 0.001
    assert step(lifecycle, "cleanup", stored(lifecycle, b)).status == "RELEASING"


def test_mandate_and_profile_changes_invalidate_review():
    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    m = f.store.get(GROWTH_MANDATE_NAMESPACE, b.product_id)
    f.store.put(
        GROWTH_MANDATE_NAMESPACE, b.product_id, {**m, "version": m["version"] + 1, "status": "PAUSED"}
    )
    a = Adapter()
    with pytest.raises(ExecutionError, match="mandate_not_active_or_allowed"):
        dispatch(service, i, a)
    assert a.calls == 0
    assert service.cancel(i.project_id, i.action_id, now=NOW)["status"] == "CANCELLED"
    assert wallet(f).reserved_usd == 0


def test_restriction_after_review_blocks_final_gate():
    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    CommunityTargets(f.store).record_restriction(
        restriction_id=str(uuid4()),
        scope="PROJECT",
        project_id=b.project_id,
        community=i.candidate.community,
        reason_code="HUMAN_REJECTED",
        source="HUMAN",
        observed_at=NOW,
    )
    a = Adapter()
    with pytest.raises(AssignmentError, match="target_unavailable"):
        dispatch(service, i, a)
    assert a.calls == 0
    assert wallet(f).reserved_usd == 0.001
    service.cancel(i.project_id, i.action_id, now=NOW)


def test_restriction_inserted_during_final_cas_never_dispatches(monkeypatch):
    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    original = f.store.replace_snapshots

    def race(changes):
        if any(ns == OPERATIONS and new and new.get("status") == "DISPATCHING" for ns, _, _, new in changes):
            CommunityTargets(f.store).record_restriction(
                restriction_id=str(uuid4()),
                scope="PROJECT",
                project_id=b.project_id,
                community=i.candidate.community,
                reason_code="HUMAN_REJECTED",
                source="HUMAN",
                observed_at=NOW,
            )
        return original(changes)

    monkeypatch.setattr(f.store, "replace_snapshots", race)
    a = Adapter()
    with pytest.raises(ExecutionError, match="execution_conflict"):
        dispatch(service, i, a)
    assert a.calls == 0 and service.get(i.project_id, i.action_id)["status"] == "RESERVED"


def test_wallet_cap_and_daily_mandate_are_exact_microdollars():
    f, _, service, bindings, _ = setup(accounts=2, funded=1, mandate_cap=0.001)
    first, second = bindings
    i1, i2 = intent(f, first), intent(f, second, index=2)
    approve(service, i1)
    approve(service, i2)
    reserve(service, i1)
    with pytest.raises(ExecutionError, match="mandate_budget_exceeded"):
        reserve(service, i2)
    assert wallet(f).reserved_usd == 0.001
    assert len(f.store.list_namespace(CLAIMS)) == 1
    for invalid in ("NaN", "-0.001", "0.0000001", True):
        with pytest.raises(ExecutionError):
            micros(invalid)
    assert micros("0.001") == 1000


def test_wallet_uses_launch_limit_and_other_holds_without_double_subtracting():
    f, _, service, (b,), _ = setup(funded=1)
    f.store.put(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, b.project_id, {"limit_cents": 1})
    balance = GrowthBalanceService(f.store)
    token = balance.reserve_service_charge(
        UUID(b.project_id),
        charge_key="other",
        amount_usd=0.009,
        category="synthetic_other",
        acquisition_spend_usd=0,
    )
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    assert wallet(f).spendable_usd == 0 and wallet(f).reserved_usd == 0.01
    assert dispatch(service, i)["status"] == "CONFIRMED"
    balance.release_service_charge_hold(UUID(b.project_id), "other", token)
    assert wallet(f).spendable_usd == 0.009


def test_generation_and_autoresearch_same_budget_gate_one_per_reviewed_scope():
    f, _, service, (b,), _ = setup()
    h = intent(f, b, kind="HYPOTHESIS", source="AUTORESEARCH")
    approve(service, h)
    result = service.execute_autoresearch(
        h.project_id,
        h.action_id,
        content=h.content,
        adapter=FixtureExecutionAdapter(),
        now=NOW,
    )
    assert result["status"] == "CONFIRMED" and result["output"]
    h2 = replace(h, action_id=str(uuid4()), source="MANUAL")
    approve(service, h2)
    with pytest.raises(ExecutionError, match="execution_conflict"):
        reserve(service, h2)
    material = intent(f, b, kind="MATERIAL", source="AUTORESEARCH")
    approve(service, material)
    reserve(service, material)
    assert dispatch(service, material, FixtureExecutionAdapter())["output"]
    assert wallet(f).execution_fee_usd == 0 and not f.store.list_namespace(CHARGES)
    assert sum(r["amount_micros"] for r in f.store.list_namespace(COSTS)) == 600
    assert not f.store.list_namespace(CLAIMS)


def test_unknown_cost_and_margin_block_without_wallet_mutation():
    f, _, service, (b,), _ = setup(policy_options={"max_test_loss_micros": 0, "cost_caps": {"PUBLISH": 1100}})
    i = intent(f, b)
    approve(service, i)
    with pytest.raises(ExecutionError, match="minimum_margin_or_test_loss_exceeded"):
        reserve(service, i)
    with pytest.raises(ExecutionError, match="cost_evidence_required"):
        approve(service, intent(f, b, kind="HYPOTHESIS"))
    assert wallet(f).reserved_usd == 0 and not f.store.list_namespace(OPERATIONS)


def test_two_workers_same_action_no_duplicate_adapter_call():
    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: reserve(service, i), range(2)))
    assert results[0] == results[1]
    a = Adapter()
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _: dispatch(service, i, a), range(2)))
    assert a.calls == 1 and wallet(f).execution_fee_usd == 0.001


def test_offline_receipt_cannot_reconcile_another_operation_returned_by_adapter():
    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)

    class Foreign(SyntheticExecutionAdapter):
        def execute(self, op):
            return SyntheticReceipt(
                str(uuid4()), op["project_id"], str(uuid4()), op["generation"], "CONFIRMED", 100
            )

    assert dispatch(service, i, Foreign())["status"] == "UNKNOWN"
    assert wallet(f).reserved_usd == 0.001
    assert not f.store.list_namespace(CHARGES)


def test_sequential_actions_after_own_fee_and_report_no_plan_reapproval_required():
    f, _, service, (b,), _ = setup()
    first, second = intent(f, b), intent(f, b, index=1)
    for i in (first, second):
        approve(service, i)
        reserve(service, i)
        assert dispatch(service, i)["status"] == "CONFIRMED"
    assert wallet(f).execution_fee_usd == 0.002
    result = service.report(b.project_id)
    assert result["confirmed_placements"] == 2
    assert result["revenue_micros"] == 2000 and result["internal_actual_micros"] == 200
    assert result["margin_micros"] == 1800 and result["customer_held_micros"] == 0
    assert result["daily_internal_costs"] == [
        {
            "date_utc": NOW.date().isoformat(),
            "stage": "PUBLISH",
            "source": "MANUAL",
            "amount_micros": 200,
        }
    ]
    assert service.report(str(uuid4()))["confirmed_placements"] == 0


def test_funding_revoked_between_approval_and_dispatch_blocks_even_own_hold():
    f, _, service, (b,), _ = setup(funded=1)
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    # Same existing wallet fixture: reverse funding after the hold.
    for (ns, key), row in list(f.store._payloads.items()):
        if ns == GROWTH_BALANCE_TOPUP_NAMESPACE:
            f.store.put(ns, key, {**row, "state": "REVERSED"})
    a = Adapter()
    with pytest.raises(ExecutionError, match="wallet_reconciliation_required"):
        dispatch(service, i, a)
    assert a.calls == 0
    service.cancel(i.project_id, i.action_id, now=NOW)


def test_pause_observed_after_dispatch_marker_prevents_adapter_call(monkeypatch):
    f, lifecycle, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    original = f.store.replace_snapshots

    def race(changes):
        result = original(changes)
        if result and any(
            ns == OPERATIONS and new and new.get("status") == "DISPATCHING" for ns, _, _, new in changes
        ):
            lifecycle.pause(
                b.project_id,
                reason="PROJECT",
                expected_scope_revision=lifecycle.scope(b.project_id)["revision"],
                now=NOW,
            )
        return result

    monkeypatch.setattr(f.store, "replace_snapshots", race)
    a = Adapter()
    assert dispatch(service, i, a)["status"] == "PROVEN_NO_EFFECT"
    assert a.calls == 0 and wallet(f).reserved_usd == 0 and wallet(f).execution_fee_usd == 0


def test_unknown_known_cost_then_late_no_effect_records_only_increment():
    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    assert dispatch(service, i, Adapter("UNKNOWN", 100))["status"] == "UNKNOWN"
    assert service.report(b.project_id)["internal_actual_micros"] == 100
    receipt = SyntheticReceipt(str(uuid4()), b.project_id, i.action_id, b.generation, "PROVEN_NO_EFFECT", 150)
    service.reconcile(receipt, now=NOW + MINUTE, reviewer_id=str(uuid4()))
    assert service.reconcile(receipt, now=NOW + MINUTE)["actual_internal_micros"] == 150
    assert sorted(r["amount_micros"] for r in f.store.list_namespace(COSTS)) == [50, 100]
    assert wallet(f).reserved_usd == wallet(f).execution_fee_usd == 0


def test_cost_overrun_is_recorded_and_blocks_new_obligations():
    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    assert dispatch(service, i, Adapter(cost=201))["status"] == "CONFIRMED"
    assert service.report(b.project_id)["internal_actual_micros"] == 201
    assert f.store.list_namespace(COSTS)[0]["cost_overrun"]
    i2 = intent(f, b, index=1)
    approve(service, i2)
    with pytest.raises(ExecutionError, match="internal_cost_overrun"):
        reserve(service, i2)


def test_generation_cancel_before_call_releases_uniqueness_but_not_after_cost():
    f, _, service, (b,), _ = setup()
    i = intent(f, b, kind="HYPOTHESIS")
    approve(service, i)
    reserve(service, i)
    assert service.cancel(i.project_id, i.action_id, now=NOW)["status"] == "CANCELLED"
    second = replace(i, action_id=str(uuid4()))
    approve(service, second)
    reserve(service, second)
    assert dispatch(service, second, FixtureExecutionAdapter())["status"] == "CONFIRMED"


def test_unscoped_database_store_cannot_run_synthetic_money():
    from app.project_profile_assignments import ProfileAssignments
    from app.runtime_store import DatabaseRuntimeStateStore

    with pytest.raises(ValueError, match="isolated_synthetic_store_required"):
        ProfileExecution(ProfileAssignments(DatabaseRuntimeStateStore(), {}))


def test_live_tariff_change_invalidates_review(monkeypatch):
    from types import SimpleNamespace

    f, _, service, (b,), _ = setup()
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    monkeypatch.setattr(
        "app.project_profile_execution.get_settings",
        lambda: SimpleNamespace(partizan_telegram_execution_fee_usd=0.002),
    )
    a = Adapter()
    with pytest.raises(ExecutionError, match="approval_stale"):
        dispatch(service, i, a)
    assert a.calls == 0
    service.cancel(i.project_id, i.action_id, now=NOW)


def test_other_wallet_obligations_also_count_against_mandate():
    f, _, service, (b,), _ = setup(mandate_cap=0.001)
    balance = GrowthBalanceService(f.store)
    balance.reserve_service_charge(
        UUID(b.project_id),
        charge_key="legacy-fixture",
        amount_usd=0.001,
        category="synthetic_other",
        acquisition_spend_usd=0,
    )
    i = intent(f, b)
    approve(service, i)
    with pytest.raises(ExecutionError, match="mandate_budget_exceeded"):
        reserve(service, i)
    assert len(f.store.list_namespace(HOLDS)) == 1
    assert not f.store.list_namespace(OPERATIONS)
