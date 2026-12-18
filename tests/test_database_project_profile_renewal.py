"""Renewal races on the existing isolated PostgreSQL acceptance fixture."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_database_project_profile_assignments import _safe_ci_database
from test_database_project_profile_assignments import isolated_scope as isolated_scope
from test_database_project_profile_execution import IsolatedExecutionStore
from test_project_profile_allocation import data as data
from test_project_profile_lifecycle import close
from test_project_profile_renewal import _logical_claim, _save, _start

from app.project_profile_allocation import ALLOCATION_DECISION_HISTORY, ALLOCATION_DECISION_NAMESPACE
from app.project_profile_assignments import CLAIMS

pytestmark = pytest.mark.skipif(not _safe_ci_database(), reason="requires isolated CI PostgreSQL")


def test_only_one_reviewer_can_replace_the_same_closed_schedule(data, isolated_scope):
    memory, context, *_ = data
    original, lifecycle, binding = _start(data)
    claim = _logical_claim(lifecycle.assignments, binding)
    close(lifecycle, binding)
    store = IsolatedExecutionStore(isolated_scope)
    assert store.insert_snapshots([(ns, key, value) for (ns, key), value in memory._payloads.items()])
    barrier = Barrier(2)

    class RacingStore(IsolatedExecutionStore):
        def replace_snapshots(self, changes):
            if any(ns == ALLOCATION_DECISION_HISTORY and old is None for ns, _, old, _ in changes):
                barrier.wait(timeout=30)
            return super().replace_snapshots(changes)

    def attempt(_):
        try:
            return _save(RacingStore(isolated_scope), context, 1)
        except ValueError as exc:
            assert str(exc) == "ALLOCATION_SNAPSHOT_CHANGED"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    winners = [row for row in results if row is not None]
    assert len(winners) == 1 and winners[0]["revision"] == 2
    assert store.get(ALLOCATION_DECISION_NAMESPACE, context.project_id) == winners[0]
    assert store.get(ALLOCATION_DECISION_HISTORY, f"{context.project_id}:1") == original
    assert store.get(ALLOCATION_DECISION_HISTORY, f"{context.project_id}:2") == winners[0]
    assert store.get(CLAIMS, f"{context.project_id}:{claim.action_id}")["status"] == "PROVEN_NO_EFFECT"
