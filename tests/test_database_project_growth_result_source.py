"""Run only against disposable CI PostgreSQL; clean exact fixture keys."""

import pytest
from sqlalchemy import text
from test_database_project_profile_assignments import _safe_ci_database
from test_project_growth_result_source import Fixture

from app import project_growth_result_source as source
from app.runtime_store import DatabaseRuntimeStateStore

pytestmark = pytest.mark.skipif(not _safe_ci_database(), reason="requires isolated CI PostgreSQL")


def test_postgres_source_is_read_only_and_repeatable_across_concurrent_ingestion(monkeypatch):
    store = DatabaseRuntimeStateStore()
    fixture = Fixture(store)
    try:
        eid, _ = fixture.experiment()
        fixture.event(eid, "actor-one")
        original = source._DatabaseReader.list
        progressed = False

        def concurrent_event(reader, namespace, match, limit):
            nonlocal progressed
            if namespace == source._EVENTS and not progressed:
                assert reader._connection.execute(text("SHOW transaction_read_only")).scalar_one() == "on"
                assert (
                    reader._connection.execute(text("SHOW transaction_isolation")).scalar_one()
                    == "repeatable read"
                )
                # A separate committed writer inserts a new legitimate
                # event after our report's MVCC snapshot was established.
                fixture.event(eid, "actor-two")
                progressed = True
            return original(reader, namespace, match, limit)

        monkeypatch.setattr(source._DatabaseReader, "list", concurrent_event)
        first = fixture.report()
        second = fixture.report()
        assert progressed
        assert first["source_trust"] == "AUTHENTICATED_TELEMETRY_ONLY"
        assert first["action_attributed_candidate_actors"] == 1
        assert second["action_attributed_candidate_actors"] == 2
        for report in (first, second):
            assert report["cohort_complete"] is False
            assert report["actual_customers_per_action"] is None
            assert report["planning_evidence_approved"] is False
    finally:
        for namespace, key in reversed(fixture.keys):
            store.delete(namespace, key)
