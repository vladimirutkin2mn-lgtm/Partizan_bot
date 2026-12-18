"""P9c consistent source+fee reconciliation on disposable PostgreSQL."""

import pytest
from sqlalchemy import text
from test_database_project_profile_assignments import _safe_ci_database
from test_project_growth_cost_reconciliation import _charge, _mirror
from test_project_growth_result_source import Fixture

from app import project_growth_cost_reconciliation as costs
from app import project_growth_result_source as source
from app.runtime_store import DatabaseRuntimeStateStore

pytestmark = pytest.mark.skipif(not _safe_ci_database(), reason="requires isolated CI PostgreSQL")


def test_cost_report_does_not_join_rows_from_different_database_snapshots(monkeypatch):
    store = DatabaseRuntimeStateStore()
    fixture = Fixture(store)
    try:
        eid, aid = fixture.experiment()
        fixture.event(eid, "actor")
        original = source._DatabaseReader.list
        inserted = False

        def concurrent_booking(reader, namespace, match, limit):
            nonlocal inserted
            if namespace == costs._CHARGES and not inserted:
                assert reader._connection.execute(text("SHOW transaction_read_only")).scalar_one() == "on"
                assert (
                    reader._connection.execute(text("SHOW transaction_isolation")).scalar_one()
                    == "repeatable read"
                )
                # Separate connections commit the fee and mirror after the
                # placement inventory has already been read in this snapshot.
                _charge(fixture, eid, aid)
                _mirror(fixture, eid, aid)
                inserted = True
            return original(reader, namespace, match, limit)

        monkeypatch.setattr(source._DatabaseReader, "list", concurrent_booking)
        first = fixture.report()
        second = fixture.report()
        assert inserted
        assert first["confirmed_legacy_placements"] == second["confirmed_legacy_placements"] == 1
        assert first["publication_cost_reconciliation"]["known_settled_placement_fee_micros"] is None
        assert second["publication_cost_reconciliation"]["fully_reconciled_placement_fee_micros"] == 2_000_000
        for report in (first, second):
            assert not report["cohort_complete"]
            assert report["publication_cost_reconciliation"]["actual_cac_usd"] is None
            assert not report["execution_authorized"]
    finally:
        for namespace, key in reversed(fixture.keys):
            store.delete(namespace, key)
