"""P9c: exact wallet/analytics linkage without a new accounting system."""

from copy import deepcopy
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from test_project_growth_result_source import END, ISSUED, NOW, STAMP, Fixture
from test_project_growth_snapshot import GuardedStore

from app import project_growth_cost_reconciliation as costs
from app import project_growth_result_source as source


def _charge(f, eid, aid, amount=2_000_000, **changes):
    key = f"telegram-execution:{aid}"
    f.put(
        costs._CHARGES,
        f"{f.project}:{key}",
        {
            "project_id": f.project,
            "charge_key": key,
            "category": costs._FEE,
            "amount_micros": amount,
            "metadata": {"action_id": aid, "experiment_id": eid, "platform": "TELEGRAM"},
            # Settlement may be delayed past the placement-cohort end.
            "created_at": (END + timedelta(days=1)).isoformat(),
            **changes,
        },
    )
    return key


def _spend(f, eid, *, amount=2, category="EXECUTION_FEE", spend_id=None, **changes):
    sid = spend_id or str(uuid4())
    f.put(
        costs._SPEND,
        sid,
        {
            "spend_id": sid,
            "experiment_id": eid,
            "amount": amount,
            "category": category,
            "evidence_kind": "OBSERVED",
            "action_type": "COMMENT",
            "publisher_mode": "CLIENT_OWNED",
            "occurred_at": (END + timedelta(days=1, seconds=1)).isoformat(),
            "properties": {},
            **changes,
        },
    )
    return sid


def _mirror(f, eid, aid, amount=2, **changes):
    key = f"telegram-execution:{aid}"
    return _spend(
        f,
        eid,
        amount=amount,
        spend_id=str(uuid5(NAMESPACE_URL, key)),
        **{
            "properties": {"source": "telegram_autonomous_execution", "growth_balance_charge_key": key},
            **changes,
        },
    )


def _hold(f, aid, amount=2_000_000, **changes):
    key = f"{f.project}:telegram-execution:{aid}"
    f.put(
        costs._HOLDS,
        key,
        {
            "project_id": f.project,
            "category": costs._FEE,
            "storage_key": key,
            "amount_micros": amount,
            "attempts": [str(uuid4())],
            **changes,
        },
    )


@pytest.fixture
def f():
    return Fixture(GuardedStore())


def _report(f):
    return f.report()["publication_cost_reconciliation"]


def test_exact_dual_ledger_is_one_fee_never_full_cac_and_late_booking_included(f):
    eid, aid = f.experiment()
    eid2, aid2 = f.experiment(message=12)
    _charge(f, eid, aid, 2_000_001)
    _mirror(f, eid, aid, 2.000001)
    _charge(f, eid2, aid2, 1_000_002)
    _mirror(f, eid2, aid2, 1.000002)
    _spend(f, eid, amount=0.25, category="RESEARCH_FEE")
    _spend(f, eid, amount=0.1, category="OPERATING_COST")
    _spend(f, eid, amount=0.12, category="DISTRIBUTION_SPEND")
    _spend(f, eid, amount=5, category="DISTRIBUTION_SPEND", evidence_kind="ESTIMATE")
    f.event(eid, "customer-one")
    before = deepcopy(f.store._payloads)
    f.store.frozen = True
    report = f.report()
    c = report["publication_cost_reconciliation"]
    assert c["status"] == "placement_fee_reconciled"
    assert c["confirmed_placements"] == report["confirmed_legacy_placements"] == 2
    assert c["settled_fee_placements"] == c["reconciled_fee_placements"] == 2
    assert c["known_settled_placement_fee_micros"] == c["reconciled_placement_fee_micros"] == 3_000_003
    assert c["analytics_mirror_micros"] == c["fully_reconciled_placement_fee_micros"] == 3_000_003
    assert c["mean_reconciled_fee_per_placement_usd"] == "1.5000015"
    assert c["observed_other_analytics_micros"] == {
        "RESEARCH_FEE": 250_000,
        "OPERATING_COST": 100_000,
        "DISTRIBUTION_SPEND": 120_000,
    }
    assert c["actual_cac_usd"] is None and c["full_cost_ledger_complete"] is False
    assert report["actual_customers_per_action"] is None
    assert "FULL_COST_LEDGER_MISSING" in report["blockers"]
    assert "PLACEMENT_FEE_RECONCILIATION_REQUIRED" not in report["blockers"]
    assert f.store._payloads == before
    for private in (aid, eid, aid2, eid2, f.project, "customer-one"):
        assert private not in repr(report)


def test_no_booking_mirror_only_is_not_cost_or_free_tariff(f):
    eid, aid = f.experiment()
    _mirror(f, eid, aid)
    report = f.report()
    c = report["publication_cost_reconciliation"]
    assert c["status"] == "reconciliation_required"
    assert c["placements_missing_valid_fee"] == 1
    assert c["known_settled_placement_fee_micros"] is c["analytics_mirror_micros"] is None
    assert c["diagnostic_counts"]["mirror_without_valid_booking"] == 1
    assert "PLACEMENT_FEE_RECONCILIATION_REQUIRED" in report["blockers"]


def test_authoritative_booking_without_mirror_is_known_but_not_reconciled(f):
    eid, aid = f.experiment()
    _charge(f, eid, aid)
    c = _report(f)
    assert c["known_settled_placement_fee_micros"] == 2_000_000
    assert c["reconciled_placement_fee_micros"] is c["fully_reconciled_placement_fee_micros"] is None
    assert c["diagnostic_counts"]["missing_or_conflicting_analytics_mirror"] == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": 2.01},
        {"action_type": "REPLY"},
        {"category": "RESEARCH_FEE"},
        {"evidence_kind": "ESTIMATE"},
        {"properties": {"source": "telegram_autonomous_execution"}},
        {"occurred_at": STAMP.isoformat()},
        {"occurred_at": (NOW + timedelta(days=1)).isoformat()},
    ],
)
def test_invalid_mirror_does_not_duplicate_or_validate_booking(f, changes):
    eid, aid = f.experiment()
    _charge(f, eid, aid)
    _mirror(f, eid, aid, **changes)
    c = _report(f)
    assert c["status"] == "reconciliation_required"
    assert c["known_settled_placement_fee_micros"] == 2_000_000
    assert c["reconciled_placement_fee_micros"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"amount_micros": True},
        {"amount_micros": 0},
        {"metadata": {"platform": "TELEGRAM", "p7_synthetic": True}},
        {"metadata": {"platform": "TELEGRAM", "experiment_id": str(uuid4())}},
        {"created_at": ISSUED.isoformat()},
        {"created_at": (NOW + timedelta(days=1)).isoformat()},
    ],
)
def test_invalid_booking_not_counted_even_with_mirror(f, changes):
    eid, aid = f.experiment()
    _charge(f, eid, aid, **changes)
    _mirror(f, eid, aid)
    c = _report(f)
    assert c["known_settled_placement_fee_micros"] is None
    assert c["reconciled_fee_placements"] == 0


def test_hold_and_booking_overlap_not_added_as_second_charge(f):
    eid, aid = f.experiment()
    _hold(f, aid, amount=2_000_001)
    before = _report(f)
    assert before["known_outstanding_placement_hold_micros"] == 2_000_001
    assert before["known_settled_placement_fee_micros"] is None
    _charge(f, eid, aid)
    _mirror(f, eid, aid)
    after = _report(f)
    assert after["known_settled_placement_fee_micros"] == 2_000_000
    assert after["known_outstanding_placement_hold_micros"] is None
    assert after["diagnostic_counts"]["hold_and_booking_overlap"] == 1
    assert after["diagnostic_counts"]["hold_booking_amount_conflict"] == 1
    assert after["fully_reconciled_placement_fee_micros"] is None


def test_duplicate_wallet_rows_and_analytics_mirror_ids_fail_closed(f):
    eid, aid = f.experiment()
    key = _charge(f, eid, aid)
    mirror_id = _mirror(f, eid, aid)
    booking = f.store.get(costs._CHARGES, f"{f.project}:{key}")
    f.put(costs._CHARGES, str(uuid4()), booking)
    c = _report(f)
    assert c["known_settled_placement_fee_micros"] is None
    # Keep the one canonical booking, introduce an extra mirror identity.
    for ns, storage_key in tuple(f.store._payloads):
        if ns == costs._CHARGES and storage_key != f"{f.project}:{key}":
            f.store.delete(ns, storage_key)
    row = f.store.get(costs._SPEND, mirror_id)
    f.put(costs._SPEND, str(uuid4()), row)
    c = _report(f)
    assert c["known_settled_placement_fee_micros"] == 2_000_000
    assert c["reconciled_placement_fee_micros"] is None
    assert c["diagnostic_counts"]["duplicate_or_invalid_spend_identity"] == 2


def test_no_cross_project_or_outside_cohort_allocation_and_unlinked_fees(f):
    eid, aid = f.experiment()
    _charge(f, eid, aid)
    _mirror(f, eid, aid)
    outside, outside_aid = f.experiment(stamp=ISSUED + timedelta(days=1), message=12)
    _charge(f, outside, outside_aid, 100_000_000)
    _mirror(f, outside, outside_aid, 100)
    foreign = Fixture(f.store)
    ef, af = foreign.experiment(message=13)
    _charge(foreign, ef, af, 100_000_000)
    _mirror(foreign, ef, af, 100)
    _spend(f, eid, amount=0.2, category="EXECUTION_FEE")
    c = _report(f)
    assert c["known_settled_placement_fee_micros"] == 2_000_000
    assert c["reconciled_placement_fee_micros"] == 2_000_000
    assert c["diagnostic_counts"]["legacy_fee_keys_outside_cohort"] == 1
    assert c["unlinked_analytics_execution_fee_micros"] == 200_000
    assert c["status"] == "reconciliation_required"


def test_no_cohort_and_unverified_connection_not_zero_cost(f):
    empty = _report(f)
    assert empty["status"] == "no_confirmed_placements"
    assert empty["fully_reconciled_placement_fee_micros"] is None
    assert empty["known_settled_placement_fee_micros"] is None
    f.store.delete(source._TEST, f"{f.revision}:{ISSUED.isoformat()}")
    assert f.report()["publication_cost_reconciliation"] is None


def test_analytics_fractional_micros_or_negative_cannot_be_cost(f):
    eid, aid = f.experiment()
    _charge(f, eid, aid)
    _mirror(f, eid, aid)
    for amount in (0.0000001, -1, True, "NaN"):
        _spend(f, eid, amount=amount, category="RESEARCH_FEE")
    c = _report(f)
    assert c["observed_other_analytics_micros"]["RESEARCH_FEE"] is None
    assert c["diagnostic_counts"]["nonobserved_or_invalid_analytics_spend"] == 4


def test_duplicate_native_receipts_never_reuse_monetary_rows(f):
    one, a1 = f.experiment()
    two, a2 = f.experiment()
    _charge(f, one, a1)
    _mirror(f, one, a1)
    _charge(f, two, a2)
    _mirror(f, two, a2)
    c = _report(f)
    assert c["confirmed_placements"] == 0
    assert c["known_settled_placement_fee_micros"] is None
    assert c["diagnostic_counts"]["legacy_fee_keys_outside_cohort"] == 2


def test_existing_wallet_and_analytics_services_reconcile_subcent_fee_exactly_once(f, monkeypatch):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import UUID

    from test_growth_balance import ReadySettlement

    from app.distribution_analytics_schemas import DistributionSpendCreate
    from app.distribution_analytics_service import InMemoryDistributionAnalyticsService
    from app.distribution_execution_service import distribution_execution_service
    from app.distribution_types import DistributionActionType
    from app.growth_balance import GROWTH_BALANCE_TOPUP_NAMESPACE, GrowthBalanceService

    eid, aid = f.experiment()
    project = UUID(f.project)
    f.put(
        GROWTH_BALANCE_TOPUP_NAMESPACE,
        str(uuid4()),
        {"project_id": f.project, "state": "PAID", "amount_cents": 100},
    )
    wallet = GrowthBalanceService(f.store, settlement_service=ReadySettlement())
    key = f"telegram-execution:{aid}"
    token = wallet.reserve_service_charge(
        project, charge_key=key, amount_usd=0.001, category=costs._FEE, acquisition_spend_usd=0
    )
    assert token
    assert _report(f)["known_outstanding_placement_hold_micros"] == 1000
    kwargs = dict(
        charge_key=key,
        amount_usd=0.001,
        category=costs._FEE,
        acquisition_spend_usd=0,
        metadata={
            "action_id": aid,
            "experiment_id": eid,
            "platform": "TELEGRAM",
        },
    )
    assert wallet.record_service_charge(project, **kwargs)
    assert not wallet.record_service_charge(project, **kwargs)
    monkeypatch.setattr(
        distribution_execution_service,
        "get_experiment",
        lambda _: SimpleNamespace(
            id=UUID(eid),
            action_id=UUID(aid),
            status="RUNNING",
        ),
    )
    monkeypatch.setattr(
        distribution_execution_service,
        "get_action",
        lambda _: SimpleNamespace(
            id=UUID(aid),
            action_type=DistributionActionType.COMMENT,
            operational_metadata={"publisher_mode": "CLIENT_OWNED"},
        ),
    )
    analytics = InMemoryDistributionAnalyticsService(f.store)
    payload = DistributionSpendCreate(
        spend_id=uuid5(NAMESPACE_URL, key),
        amount=0.001,
        category="EXECUTION_FEE",
        evidence_kind="OBSERVED",
        action_type="COMMENT",
        properties={
            "source": "telegram_autonomous_execution",
            "growth_balance_charge_key": key,
        },
    )
    assert not analytics.add_spend(UUID(eid), payload).duplicate
    assert analytics.add_spend(UUID(eid), payload).duplicate
    before = deepcopy(f.store._payloads)
    report = source.read_growth_result_source(
        f.store,
        f.project,
        source.SourceWindow(STAMP - timedelta(days=1), END, 3),
        now=max(datetime.now(UTC) + timedelta(seconds=1), NOW),
    )["publication_cost_reconciliation"]
    assert report["fully_reconciled_placement_fee_micros"] == 1000
    assert report["known_outstanding_placement_hold_micros"] is None
    assert wallet.summary(project, 0).used_usd == 0.001
    assert f.store._payloads == before
