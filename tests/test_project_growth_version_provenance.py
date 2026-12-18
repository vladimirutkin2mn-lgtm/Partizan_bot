"""P9d: atomic version pin, historical read and non-attribution of legacy facts."""

from copy import deepcopy
from uuid import uuid4

import pytest
from test_project_growth_cost_reconciliation import _charge, _mirror
from test_project_growth_learning import AS_OF, _coverage, _event, _scenario
from test_project_growth_result_source import Fixture
from test_project_growth_snapshot import GuardedStore
from test_project_profile_execution import Adapter, approve, dispatch, intent, reserve, setup, wallet

from app.project_growth_learning import LearningError, ProjectGrowthLearning
from app.project_growth_plan_store import VERSION_NAMESPACE
from app.project_growth_version_provenance import VERSION_PROVENANCE
from app.project_profile_allocation import ALLOCATION_DECISION_HISTORY
from app.project_profile_execution import APPROVALS, CHARGES, HOLDS, OPERATIONS, RECEIPTS, ExecutionError
from app.project_profile_lifecycle import VERSIONS as PROFILE_VERSIONS
from app.project_profile_strategy import STRATEGY_HEADS, STRATEGY_VERSIONS


def test_atomic_p7_pin_is_redacted_and_never_overwritten():
    f, _, service, (binding,), _ = setup()
    i = intent(f, binding)
    key = f"{i.project_id}:{i.action_id}"
    approve(service, i)
    assert f.store.get(VERSION_PROVENANCE, key) is None
    op = reserve(service, i)
    pin = deepcopy(f.store.get(VERSION_PROVENANCE, key))
    assert pin["plan_id"] == op["plan_id"]
    assert pin["plan_revision"] == op["plan_revision"]
    assert pin["strategy_id"] == op["strategy_id"]
    assert pin["strategy_revision"] == op["strategy_revision"]
    assert pin["segment_id"] == f.context.segment_id
    assert pin["segment_revision"] == f.context.segment_revision
    assert pin["synthetic"] is True and pin["execution_authorized"] is False
    assert i.content not in repr(pin)
    assert reserve(service, i) == op
    assert dispatch(service, i)["status"] == "CONFIRMED"
    assert f.store.get(VERSION_PROVENANCE, key) == pin


def test_provenance_collision_rolls_back_reservation_and_fee_hold():
    f, _, service, (binding,), _ = setup()
    i = intent(f, binding)
    key = f"{i.project_id}:{i.action_id}"
    approve(service, i)
    f.store.put(VERSION_PROVENANCE, key, {"foreign": True})
    before = wallet(f)
    with pytest.raises(ExecutionError, match="execution_conflict"):
        reserve(service, i)
    assert f.store.get(OPERATIONS, key) is None
    assert f.store.get(VERSION_PROVENANCE, key) == {"foreign": True}
    assert not f.store.list_namespace(HOLDS)
    assert wallet(f) == before


@pytest.mark.parametrize("missing", [False, True])
def test_dispatch_refuses_changed_or_missing_proof_without_call(missing):
    f, _, service, (binding,), _ = setup()
    i = intent(f, binding)
    key = f"{i.project_id}:{i.action_id}"
    approve(service, i)
    reserve(service, i)
    if missing:
        f.store.delete(VERSION_PROVENANCE, key)
    else:
        pin = f.store.get(VERSION_PROVENANCE, key)
        f.store.put(VERSION_PROVENANCE, key, {**pin, "segment_id": str(uuid4())})
    adapter = Adapter()
    before = wallet(f)
    with pytest.raises(ExecutionError, match="version_provenance_invalid"):
        dispatch(service, i, adapter)
    assert adapter.calls == 0
    assert wallet(f) == before
    assert f.store.get(OPERATIONS, key)["status"] == "RESERVED"


@pytest.mark.parametrize("mutation", [
    "approval", "strategy", "plan", "allocation", "profile", "operation", "proof",
])
def test_learning_fails_closed_on_mismatched_original_review(monkeypatch, mutation):
    store, _, _, window, intents = _scenario(monkeypatch)
    i = intents[0]
    key = f"{i.project_id}:{i.action_id}"
    op = store.get(OPERATIONS, key)
    plan_key = f"{i.project_id}:{op['product_id']}:{op['plan_revision']}"
    original_payload = store.get(VERSION_NAMESPACE, plan_key)["payload"]
    cases = {
        "approval": (APPROVALS, key, "reviewer_id", str(uuid4())),
        "strategy": (
            STRATEGY_VERSIONS, f"{op['strategy_id']}:{op['strategy_revision']}",
            "spec", {"hypothesis": "changed"},
        ),
        "plan": (VERSION_NAMESPACE, plan_key, "payload",
                 {**original_payload, "quote": {"selected": {"spend_usd": "123"}}}),
        "allocation": (ALLOCATION_DECISION_HISTORY, f"{i.project_id}:{op['allocation_revision']}",
                       "selected_spend_usd", "123"),
        "profile": (PROFILE_VERSIONS, f"{i.binding_id}:{i.generation}", "approved_profile", {}),
        "operation": (OPERATIONS, key, "allocation_revision", 999),
        "proof": (VERSION_PROVENANCE, key, "strategy_digest", "0" * 64),
    }
    ns, k, field, value = cases[mutation]
    row = store.get(ns, k)
    store.put(ns, k, {**row, field: value})
    # Invalid original evidence can't be used even in an unmeasured preview.
    with pytest.raises(LearningError, match="version_provenance_invalid"):
        ProjectGrowthLearning(store).preview(window, now=AS_OF)


@pytest.mark.parametrize("mutation", ["deleted_proof", "deleted_operation", "moved_operation"])
def test_pinned_inventory_requires_all_original_operations(monkeypatch, mutation):
    store, _, _, window, intents = _scenario(monkeypatch)
    i = intents[0]
    key = f"{i.project_id}:{i.action_id}"
    if mutation == "deleted_proof":
        store.delete(VERSION_PROVENANCE, key)
    elif mutation == "deleted_operation":
        store.delete(OPERATIONS, key)
    else:
        op = store.get(OPERATIONS, key)
        store.put(OPERATIONS, key, {**op, "plan_revision": op["plan_revision"] + 1})
    before = deepcopy(store._payloads)
    with pytest.raises(LearningError, match="version_provenance_(missing|inventory_mismatch)"):
        ProjectGrowthLearning(store).preview(window, now=AS_OF)
    assert store._payloads == before


@pytest.mark.parametrize("mutation", ["missing_booking", "wrong_amount", "unresolved_hold", "receipt_cost"])
def test_versioned_fee_and_internal_receipt_reconciliation(monkeypatch, mutation):
    store, _, _, window, intents = _scenario(monkeypatch)
    i = intents[0]
    op = store.get(OPERATIONS, f"{i.project_id}:{i.action_id}")
    key = f"{i.project_id}:profile-p7:{i.action_id}"
    if mutation == "missing_booking":
        store.delete(CHARGES, key)
    elif mutation == "wrong_amount":
        store.put(CHARGES, key, {**store.get(CHARGES, key), "amount_micros": 1})
    elif mutation == "unresolved_hold":
        store.put(HOLDS, key, {"amount_micros": 1})
    else:
        wrapper = deepcopy(store.get(RECEIPTS, op["last_receipt_id"]))
        wrapper["receipt"]["internal_cost_micros"] = 200
        store.put(RECEIPTS, op["last_receipt_id"], wrapper)
    with pytest.raises(LearningError, match="publication_fee_evidence_invalid|receipt_evidence_invalid"):
        ProjectGrowthLearning(store).preview(window, now=AS_OF)


def test_historical_version_keeps_original_observed_economics(monkeypatch):
    store, _, ctx, window, intents = _scenario(monkeypatch)
    service = ProjectGrowthLearning(store)
    coverage = _coverage(intents[:2])
    events = (_event(ctx, intents[0]), _event(ctx, intents[1]))
    old = service.preview(window, now=AS_OF, coverage=coverage, events=events)
    assert old["versioned_publication_operations"] == 3
    assert old["version_provenance"] == "PINNED_SYNTHETIC_RESERVATION"
    # An independent new head never replaces the immutable old strategy.
    for head in store.list_namespace(STRATEGY_HEADS, match={"project_id": ctx.project_id}):
        if head["strategy_id"] == window.strategy_id:
            store.put(STRATEGY_HEADS, head["family"], {**head, "revision": head["revision"] + 1})
    historic = service.preview(window, now=AS_OF, coverage=coverage, events=events)
    assert historic["status"] == "historical_only"
    for field in (
        "plan_id", "plan_revision", "strategy_id", "strategy_revision",
        "observed_unique_customers", "placement_fee_micros", "publication_internal_cost_micros",
    ):
        assert historic[field] == old[field]
    assert historic["proposed_customers_per_action"] is None


def test_legacy_metadata_does_not_assign_results_or_cost_to_a_version():
    f = Fixture(GuardedStore())
    eid, aid = f.experiment(metadata={
        "plan_revision": 1, "strategy_revision": 2, "strategy_id": str(uuid4()),
    })
    # Even a colliding synthetic pin namespace is not a real bridge.
    f.put(VERSION_PROVENANCE, f"{f.project}:{aid}", {
        "project_id": f.project, "action_id": aid, "synthetic": True,
        "plan_revision": 1, "strategy_revision": 2,
    })
    f.event(eid, "known-actor")
    _charge(f, eid, aid)
    _mirror(f, eid, aid)
    f.store.frozen = True
    report = f.report()
    assert report["strategy_version_attribution"] == {
        "status": "unversioned_legacy_only",
        "verified_versioned_placements": 0,
        "unassigned_confirmed_placements": 1,
        "unassigned_action_candidate_actors": 1,
        "unassigned_reconciled_placement_fee_micros": 2_000_000,
        "versioned_actual_customers_per_action": None,
        "versioned_actual_cac_usd": None,
    }
    assert not report["planning_evidence_approved"] and not report["execution_authorized"]
