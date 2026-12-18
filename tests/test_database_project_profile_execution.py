"""P7 budget/receipt races only on disposable PostgreSQL, private namespaces."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from test_database_project_profile_assignments import _safe_ci_database, _Scope, _ScopedStore
from test_project_profile_assignments import NOW
from test_project_profile_execution import Adapter, approve, dispatch, intent, reserve, setup, wallet

from app.project_growth_version_provenance import VERSION_PROVENANCE
from app.project_profile_assignments import CLAIMS, ProfileAssignments
from app.project_profile_execution import CHARGES, HOLDS, OPERATIONS, ProfileExecution, SyntheticReceipt

pytestmark = pytest.mark.skipif(not _safe_ci_database(), reason="requires isolated CI PostgreSQL")


class IsolatedExecutionStore(_ScopedStore):
    synthetic_execution_isolated = True


@pytest.fixture()
def scope():
    s = _Scope()
    try:
        yield s
    finally:
        s.cleanup()


def test_postgres_parallel_reserves_cannot_exceed_mandate_and_wallet(scope):
    f, _, service, bindings, _ = setup(IsolatedExecutionStore(scope), accounts=2, mandate_cap=0.001)
    first, second = intent(f, bindings[0]), intent(f, bindings[1], index=2)
    for i in (first, second):
        approve(service, i)
    barrier = Barrier(2)

    def run(i):
        fresh = ProfileExecution(ProfileAssignments(IsolatedExecutionStore(scope), f.applications))
        barrier.wait(timeout=30)
        try:
            return reserve(fresh, i)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, (first, second)))
    assert sum(r is not None for r in results) == 1
    assert len(f.store.list_namespace(HOLDS)) == len(f.store.list_namespace(CLAIMS)) == 1
    assert len(f.store.list_namespace(OPERATIONS)) == len(f.store.list_namespace(VERSION_PROVENANCE)) == 1
    assert wallet(f).reserved_usd == 0.001
    winner = first if results[0] else second
    loser = second if results[0] else first
    assert reserve(service, winner)["status"] == "RESERVED"
    with pytest.raises(ValueError, match="mandate_budget_exceeded"):
        reserve(service, loser)
    pin = f.store.get(VERSION_PROVENANCE, f"{winner.project_id}:{winner.action_id}")
    assert pin and f.store.get(VERSION_PROVENANCE, f"{loser.project_id}:{loser.action_id}") is None
    assert dispatch(service, winner, Adapter())["status"] == "CONFIRMED"
    assert f.store.get(VERSION_PROVENANCE, f"{winner.project_id}:{winner.action_id}") == pin
    assert wallet(f).execution_fee_usd == 0.001
    assert not f.store.list_namespace(HOLDS)


def test_postgres_unknown_receipt_replay_does_not_charge_twice(scope):
    f, _, service, (b,), _ = setup(IsolatedExecutionStore(scope))
    i = intent(f, b)
    approve(service, i)
    reserve(service, i)
    assert dispatch(service, i, Adapter("UNKNOWN", 100))["status"] == "UNKNOWN"
    receipt = SyntheticReceipt(str(uuid4()), i.project_id, i.action_id, i.generation, "CONFIRMED", 150)
    reviewer = str(uuid4())
    barrier = Barrier(2)

    def run(_):
        fresh = ProfileExecution(ProfileAssignments(IsolatedExecutionStore(scope), f.applications))
        barrier.wait(timeout=30)
        try:
            return fresh.reconcile(receipt, now=NOW, reviewer_id=reviewer)
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, range(2)))
    assert any(r and r["status"] == "CONFIRMED" for r in results)
    fresh = ProfileExecution(ProfileAssignments(IsolatedExecutionStore(scope), f.applications))
    assert fresh.reconcile(receipt, now=NOW)["status"] == "CONFIRMED"
    assert len(f.store.list_namespace(CHARGES)) == 1
    assert fresh.report(i.project_id)["internal_actual_micros"] == 150
    assert wallet(f).reserved_usd == 0 and wallet(f).execution_fee_usd == 0.001
