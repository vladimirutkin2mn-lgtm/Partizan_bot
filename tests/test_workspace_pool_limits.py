"""Offline contract for the workspace draft pilot, using the real Growth Balance projection."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
from test_telegram_draft_capacity import action as quota_action
from test_telegram_draft_capacity import receipt as quota_receipt

from app.project_growth_snapshot import PLANNING_EVIDENCE_NAMESPACE, ProjectGrowthSnapshotService
from app.runtime_store import MemoryRuntimeStateStore
from app.workspace_pool_limits import workspace_limits

NOW = datetime(2026, 12, 19, 12, tzinfo=UTC)
PROJECT = "customer_acquisition_projects"
AUTH = "customer_telegram_automation_authorization"
GUARD = "customer_telegram_publish_guard"
RECEIPTS = "customer_telegram_publish_receipt"


def seed_limits(store, project_id, product_id, *, now, limit=3, cents=1000):
    """Add a valid, manual, draft-only context to a synthetic project without touching senders."""
    project, product = str(project_id), str(product_id)
    stamp = (now - timedelta(days=2)).isoformat()
    store.put(PROJECT, project, {
        **(store.get(PROJECT, project) or {}), "id": project, "product_id": product,
        "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
        "telegram_review_policy": "REQUIRE_APPROVAL", "autopilot_pause_reason": None,
        "budget_usd": 100, "research_state": "READY",
    })
    intake = store.get("product_intake", product) or {}
    store.put("product_intake", product, {**intake, "product": {
        **intake.get("product", {}), "id": product, "status": "CONFIRMED",
        "allowed_channels": ["TELEGRAM"],
    }})
    store.put("growth_mandate", product, {
        "product_id": product, "id": str(uuid4()), "version": 1, "status": "ACTIVE",
        "total_budget_cap": 100, "max_autonomous_spend_per_experiment": 1,
        "max_autonomous_spend_per_day": 100, "autonomous_prepare": True,
        "autonomous_approve": False, "autonomous_paid_activation": False,
        "allowed_platforms": ["TELEGRAM"], "allowed_actions": ["COMMENT", "REPLY", "STANDALONE_POST"],
        "created_at": stamp, "updated_at": stamp,
    })
    store.put(AUTH, project, {
        "project_id": project, "authorized_at": stamp, "status": "ENABLED",
        "allow_community_joins": False, "max_publishes_per_day": limit,
    })
    store.put("customer_growth_balance_topups", project, {
        "project_id": project, "state": "PAID", "amount_cents": cents,
    })


@pytest.fixture
def setup():
    store = MemoryRuntimeStateStore()
    project, product = str(uuid4()), str(uuid4())
    seed_limits(store, project, product, now=NOW)
    store.put("customer_telegram_connection", project, {
        "project_id": project, "status": "ACTIVE", "telegram_user_id": 111,
        "connected_at": (NOW - timedelta(days=1)).isoformat(),
    })
    return store, project, product


def read(setup):
    store, project, _ = setup
    before = deepcopy(store._payloads)
    result = workspace_limits(store, project, (111, 222), now=NOW)
    assert before == store._payloads
    return result


def update(store, ns, key, **changes):
    store.put(ns, key, {**store.get(ns, key), **changes})


def receipt(setup, outcome, minutes, *, author=111, outside_project=False, **extra):
    store, project, product = setup
    if outside_project:
        project, product = str(uuid4()), str(uuid4())
        store.put(PROJECT, project, {"id": project, "product_id": product})
    at = NOW - timedelta(minutes=minutes)
    raw = quota_action(
        store, product, project, now=at, current=False,
        status="EXECUTED" if outcome == "EXECUTED" else "PREPARED",
        exp_status="FINISHED" if outcome == "EXECUTED" else "DRAFT",
    )
    quota_receipt(store, raw, outcome, now=at, telegram_user_id=author, **extra)
    return raw


def test_unpriced_capacity_is_not_a_paid_forecast(setup):
    store, project, product = setup
    update(store, "growth_mandate", product, target_max_cac=10, allowed_actions=["COMMENT"])
    result = read(setup)
    assert result.spendable_usd == 10 and result.allowed_actions == ("COMMENT",)
    assert result.project_limit == result.remaining_limit == 3
    assert result.slots[111] == result.slots[222] == tuple(
        NOW + timedelta(minutes=90 * i) for i in range(3)
    )
    assert result.execution_fee_usd == Decimal("0.001")
    assert result.price_usd is result.budget_limit is None
    assert result.draft_blockers == ()
    assert {"tracking_required", "telegram_tariff_incomplete"} <= set(result.reasons)
    assert all(old is not None and old == new for _, _, old, new in result.guards)
    update(store, AUTH, project, status="PAUSED")
    assert not store.replace_snapshots(list(result.guards))


def test_wallet_launch_limit_holds_and_charges_count_once(setup):
    store, project, _ = setup
    store.put("customer_growth_balance_launch_limits", project, {
        "project_id": project, "limit_cents": 1,
    })
    store.put("customer_growth_balance_service_charges", "charge", {
        "project_id": project, "amount_micros": 3000, "category": "TELEGRAM_EXECUTION_FEE",
        "created_at": NOW.isoformat(),
    })
    store.put("customer_growth_balance_fee_holds", "hold", {
        "project_id": project, "amount_micros": 5000, "storage_key": "new-hold",
    })
    result = read(setup)
    assert result.spendable_usd == Decimal("0.002")
    assert result.fee_ceiling == 2 and result.budget_limit is None
    update(store, "customer_growth_balance_fee_holds", "hold", amount_micros=7000)
    assert "budget_exhausted" in read(setup).draft_blockers


def test_use_only_reviewed_tariff_and_earliest_expiry(setup):
    from app.telegram_draft_capacity import telegram_draft_capacity_snapshot

    store, project, product = setup
    snapshot = ProjectGrowthSnapshotService(store).capture(store.get(PROJECT, project), days=1, now=NOW)
    until = NOW + timedelta(minutes=10)
    store.put(PLANNING_EVIDENCE_NAMESPACE, project, {
        **{key: getattr(snapshot, key) for key in (
            "project_id", "product_id", "product_revision",
            "telegram_connection_revision", "telegram_authorization_revision",
        )},
        "approved": True, "mechanism": "TELEGRAM_COMMUNITY", "days": 1,
        "observed_at": NOW.isoformat(), "horizon_start": NOW.isoformat(),
        "horizon_end": (NOW + timedelta(days=1)).isoformat(), "valid_until": until.isoformat(),
        "tariff": {
            "source": "verified_customer_tariff", "revision": "v1", "all_in_confirmed": True,
            "fixed_cost_usd": "2", "price_per_action_usd": "4", "free_tariff_allowed": False,
        },
        "capacity": {
            "source": "verified_compatible_schedule", "revision": "s1", "available_profiles": 1,
            "actions_per_profile_day": 2, "project_limit": 2, "unique_targets": 2,
            "profile_capacities": [0, 2],
        },
    })
    result = read(setup)
    assert result.budget_limit == result.project_limit == 2
    assert result.fixed_usd == 2 and result.price_usd == 4
    assert result.valid_until == until and result.slots[111] == (NOW,)
    quota_action(store, product, project, current=False, now=NOW, age=1,
                 mode="STANDALONE_POST", telegram_group_review_only=True)
    # A stricter verified planning ceiling can only reduce the common
    # writer's headroom further, never restore a consumed preparation slot.
    assert telegram_draft_capacity_snapshot(store, product, project, now=NOW).remaining == 2
    assert read(setup).remaining_limit == 1
    update(store, AUTH, project, max_publishes_per_day=2)
    assert "telegram_tariff_incomplete" in read(setup).reasons


def test_project_quota_shared_and_sender_cooldown_scoped(setup):
    store, project, _ = setup
    sent = receipt(setup, "EXECUTED", 15)
    receipt(setup, "EXECUTED", 30, author=999, outside_project=True)
    receipt(setup, "FAILED", 1, author=222, error_code="TARGET_GONE")
    receipt(setup, "EXECUTED", 1441)
    handle = sent["target_url"].split("/")[3]
    fingerprint = sha256(f"{handle}:1:{sent['content_text'].casefold()}".encode()).hexdigest()
    store.put(GUARD, project, {"project_id": project, "history": [
        {"published_at": (NOW - timedelta(minutes=15)).isoformat(), "fingerprint": fingerprint},
    ]})
    result = read(setup)
    assert result.confirmed_24h == 1 and result.remaining_limit == 2
    assert result.slots[111][0] == NOW + timedelta(minutes=75)
    assert result.slots[222][0] == NOW
    update(store, AUTH, project, max_publishes_per_day=1)
    assert "telegram_limit_reached" in read(setup).draft_blockers


def test_unresolved_and_claims_never_grant_a_retry(setup):
    store, project, _ = setup
    receipt(setup, "IN_PROGRESS", 5)
    receipt(setup, "FAILED", 15, author=222, error_code="PUBLISH_FAILED")
    store.put("profile_logical_claims_v1", "key", {
        "project_id": project, "action_id": str(uuid4()), "status": "UNKNOWN",
        "native_key": "TELEGRAM:111", "slot_at": (NOW - timedelta(days=3)).isoformat(),
    })
    result = read(setup)
    assert result.unresolved == 3 and result.remaining_limit == 0
    assert "telegram_outcome_unknown" in result.draft_blockers


@pytest.mark.parametrize(("ns", "changes", "reason"), [
    (PROJECT, {"autopilot_pause_reason": "CUSTOMER"}, "project_paused"),
    (PROJECT, {"deleted_at": NOW.isoformat()}, "project_inactive"),
    (PROJECT, {"telegram_review_policy": "AUTOMATIC"}, "telegram_manual_review_required"),
    (PROJECT, {"channel_preferences": {"TELEGRAM": "OFF"}}, "telegram_channel_inactive"),
    (AUTH, {"allow_community_joins": 1}, "telegram_authorization_missing"),
    (AUTH, {"allow_community_joins": "false"}, "telegram_authorization_missing"),
    (AUTH, {"max_publishes_per_day": True}, "telegram_limit_unknown"),
    (AUTH, {"status": "REVOKED"}, "telegram_authorization_missing"),
    ("growth_mandate", {"status": "PAUSED"}, "telegram_mandate_inactive"),
    ("growth_mandate", {"effective_until": NOW.isoformat()}, "telegram_mandate_inactive"),
    ("growth_mandate", {"autonomous_prepare": False}, "telegram_drafts_disabled"),
    ("growth_mandate", {"allowed_actions": ["PAID_CAMPAIGN"]}, "telegram_drafts_disabled"),
    ("growth_mandate", {"max_autonomous_spend_per_day": 0}, "budget_exhausted"),
])
def test_blocked(setup, ns, changes, reason):
    store, project, product = setup
    update(store, ns, product if ns == "growth_mandate" else project, **changes)
    assert reason in read(setup).draft_blockers


def test_live_legacy_empty_forecast_channels_and_decimal_wallet(setup):
    store, project, product = setup
    store.put("product_intake", product, {"product": {
        "id": product, "status": "CONFIRMED", "allowed_channels": [],
    }})
    store.put("customer_growth_balance_service_charges", "fee-1", {
        "project_id": project, "amount_micros": 1000, "category": "TELEGRAM_EXECUTION_FEE",
        "created_at": NOW.isoformat(),
    })
    result = read(setup)
    assert result.spendable_usd == Decimal("9.999") and result.fee_ceiling == 9999
    assert not result.draft_blockers and result.remaining_limit == 3
    assert result.reasons == ("telegram_tariff_incomplete",)


def test_new_pool_and_current_sender_drafts_reduce_only_work_quota(setup):
    from app.telegram_draft_capacity import telegram_draft_capacity_snapshot
    from app.telegram_processed_targets import POOL_DRAFTS

    store, project, product = setup
    update(store, AUTH, project, max_publishes_per_day=5)
    # Old current comments still have a live execution path. Fresh review-only
    # posts can reserve a slot without an executable plan; old orphan previews cannot.
    for current, age, group in ((True, 1, False), (True, 30, False), (False, 1, False),
                                (False, 1, True), (False, 30, True)):
        quota_action(store, product, project, now=NOW, current=current, age=age,
                     mode="STANDALONE_POST" if group else "COMMENT", telegram_group_review_only=group)
    for status, age in (("READY", 2), ("UNKNOWN", 25), ("RESERVED", 25)):
        store.put(POOL_DRAFTS, status, {
            "project_id": project, "product_id": product, "status": status, "id": status,
            "created_at": (NOW - timedelta(hours=age)).isoformat(),
        })
    result = read(setup)
    assert result.unresolved == result.confirmed_24h == 0
    assert result.drafts_24h == 4 and result.remaining_limit == 1
    assert result.spendable_usd == 10 and not result.draft_blockers
    snapshot = telegram_draft_capacity_snapshot(store, product, project, now=NOW)
    assert result.remaining_limit == snapshot.remaining
    for status in ("UNKNOWN", "RESERVED"):
        update(store, POOL_DRAFTS, status, created_at=NOW.isoformat())
        assert "telegram_limit_reached" in read(setup).draft_blockers


def test_lightweight_guard_detects_revocations_expiry_and_new_limits(setup, monkeypatch):
    from app.workspace_pool_limits import limits_still_valid

    store, project, product = setup
    result = read(setup)
    monkeypatch.setattr(store, "list_namespace", lambda *_a, **_k: pytest.fail("unexpected full capture"))
    assert limits_still_valid(store, project, result, now=NOW)
    assert not limits_still_valid(store, str(uuid4()), result, now=NOW)
    assert not limits_still_valid(store, project, result, now=result.valid_until)
    limit = "customer_growth_balance_launch_limits"
    store.put(limit, project, {"project_id": project, "limit_cents": 1})
    assert not limits_still_valid(store, project, result, now=NOW)
    store.delete(limit, project)
    update(store, "growth_mandate", product, status="PAUSED")
    assert not limits_still_valid(store, project, result, now=NOW)


def test_confirmed_publication_bound_to_rolling_window_and_project(setup):
    for age in (25, 24, 23):
        # The current project counts successful actions from every sender,
        # not just two currently considered authors.
        receipt(setup, "EXECUTED", age * 60, author=999 if age == 24 else 111)
    result = read(setup)
    assert result.confirmed_24h == 2 and result.remaining_limit == 1


def test_smaller_mandate_daily_headroom_includes_only_this_products_daily_spend(setup):
    store, _, product = setup
    update(store, "growth_mandate", product, max_autonomous_spend_per_day=1)
    for target, amount, age in ((product, "0.999", 0), (product, "3", 1), (str(uuid4()), "4", 0)):
        experiment = str(uuid4())
        store.put("distribution_experiment", experiment, {
            "id": experiment, "action_id": str(uuid4()), "product_id": target,
        })
        store.put("distribution_experiment_spend", experiment, {
            "experiment_id": experiment, "amount": amount, "category": "OPERATING_COST",
            "occurred_at": (NOW - timedelta(days=age)).isoformat(),
        })
    result = read(setup)
    assert result.spendable_usd == Decimal("0.001") and result.fee_ceiling == 1


def test_unknown_timing_or_future_confirmations_never_create_capacity(setup):
    store, project, product = setup
    store.put(GUARD, project, {"project_id": project, "history": [
        {"published_at": (NOW + timedelta(seconds=1)).isoformat()},
    ]})
    assert "telegram_history_invalid" in read(setup).draft_blockers
    store.delete(GUARD, project)
    update(store, "growth_mandate", product, effective_from="bad timestamp")
    assert "telegram_mandate_inactive" in read(setup).draft_blockers


def test_unavailable_delivery_does_not_shift_another_authors_slot(setup):
    receipt(setup, "UNAVAILABLE", 1, author=111)
    receipt(setup, "EXECUTED", 0, author=222)
    result = read(setup)
    assert not result.draft_blockers
    assert result.confirmed_24h == 1 and result.remaining_limit == 2
    assert result.slots[111][0] == NOW + timedelta(minutes=1)
    assert result.slots[222][0] == NOW + timedelta(minutes=90)


def test_other_project_receipt_does_not_consume_project_quota_but_preserves_account_cadence(setup):
    receipt(setup, "EXECUTED", 15, author=222, outside_project=True)
    result = read(setup)
    assert result.confirmed_24h == 0 and result.remaining_limit == 3
    assert result.slots[111][0] == NOW
    assert result.slots[222][0] == NOW + timedelta(minutes=75)


def test_new_running_experiment_stops_additional_drafts(setup):
    store, _, product = setup
    experiment = str(uuid4())
    update(store, "growth_mandate", product, max_concurrent_running_experiments=1)
    store.put("distribution_experiment", experiment, {
        "id": experiment, "product_id": product, "status": "RUNNING", "action_id": str(uuid4()),
    })
    assert "experiment_limit_reached" in read(setup).draft_blockers
