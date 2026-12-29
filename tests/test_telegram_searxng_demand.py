"""Local stock estimates use the actual saved Telegram selection contract."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_searxng_demand import Demand, demand_for
from app.telegram_target_selection import SelectionTrace, TelegramSelectionRow

NOW = datetime(2026, 12, 25, 10, tzinfo=UTC)
BOTH = ("CHANNEL", "GROUP")
REFRESH = "autonomous_opportunity_refresh"
GRANT = "customer_telegram_automation_authorization"
CONNECTION = "customer_telegram_connection"


def _target(handle, mode="CHANNEL_COMMENT", reason="ELIGIBLE", access="READY", **fields):
    return TelegramSelectionRow(handle=handle, mode=mode, access=access, reason=reason, **fields)


def _save(store, product, project, rows, daily=None):
    trace = SelectionTrace()
    for i, row in enumerate(rows):
        trace.include((row.mode, str(i)), row)
    store.put(REFRESH, str(product), {
        "status": "REFRESHED", "product_id": str(product), "telegram_preflight_project_id": str(project),
        "attempted_at": (NOW - timedelta(minutes=10)).isoformat(), "last_success_at": NOW.isoformat(),
        "telegram_draftable_target_count": trace.eligible_count,
        "telegram_target_selection": trace.snapshot().model_dump(mode="json"),
    })
    if daily is not None:
        store.put(GRANT, str(project), {
            "status": "ENABLED", "project_id": str(project), "max_publishes_per_day": daily,
        })


@pytest.fixture
def context():
    return {"store": MemoryRuntimeStateStore(), "project_id": uuid4(), "product_id": uuid4()}


@pytest.mark.parametrize(("channels", "groups", "daily", "gaps", "needed"), [
    (0, 0, None, BOTH, 1),
    (0, 0, 10, BOTH, 3),
    (1, 0, 3, ("GROUP",), 2),
    (0, 1, 3, ("CHANNEL",), 2),
    (1, 1, 3, BOTH, 1),
    (0, 3, 3, ("CHANNEL",), 0),
    (4, 0, 2, ("GROUP",), 0),
    (5, 1, 3, (), 0),
    (45, 5, 10, (), 0),
])
def test_stock_separates_collection_from_verification(context, channels, groups, daily, gaps, needed):
    rows = [_target(f"channel_{i}") for i in range(channels)]
    rows += [_target(f"group_{i}", "GROUP_REPLY") for i in range(groups)]
    _save(context["store"], context["product_id"], context["project_id"], rows, daily)
    demand = demand_for(**context, allowed=BOTH, now=NOW)
    assert demand == Demand(gaps, channels, groups, daily or 1)
    assert demand.needed == needed
    assert demand.ready == channels + groups


def test_unverified_reservations_are_not_confirmed_supply_or_evidence_of_shortage(context):
    rows = [
        _target("open_post"),
        _target("restored_post", reason="PENDING", comment_review="RESTORED"),
        _target("old_post", reason="PENDING", comment_review="ARCHIVED_NO_PLAN"),
        _target("sent_post", reason="PROCESSED"),
        _target("blocked_post", reason="NO_WRITE_ACCESS", access="NO_WRITE_ACCESS"),
        _target("unknown_post", reason="AUDIENCE_UNCONFIRMED"),
        _target("bad_context", "STANDALONE_POST", "GROUP_DRAFT_PENDING", draft_reason="UNSUITABLE_CONTEXT"),
        _target("new_group", "STANDALONE_POST", "GROUP_DRAFT_AVAILABLE", draft_reason="NEW"),
        _target("held_group", "STANDALONE_POST", "GROUP_DRAFT_PENDING", draft_reason="RECENT"),
        _target("held_group", "GROUP_REPLY", "PENDING"),
    ]
    _save(context["store"], context["product_id"], context["project_id"], rows, 5)
    for allowed, channels, groups in [(BOTH, 1, 0), (("CHANNEL",), 1, 0), (("GROUP",), 0, 0)]:
        demand = demand_for(**context, now=NOW, allowed=allowed)
        assert (demand.channels, demand.groups) == (channels, groups)
        assert demand.stock.partial and demand.needed == 0
        assert all(t.surface in allowed for t in demand.stock.targets)
        assert len([t for t in demand.stock.targets if t.handle == "held_group"]) == int("GROUP" in allowed)


def test_truncated_scan_does_not_authorize_more_research(context):
    rows = [_target(f"channel_{i}") for i in range(52)]
    rows += [_target(f"group_{i}", "GROUP_REPLY") for i in range(5)]
    _save(context["store"], context["product_id"], context["project_id"], rows, 10)
    demand = demand_for(**context, now=NOW, allowed=BOTH)
    assert demand.stock.partial and demand.needed == 0
    assert demand.stock.count("CHANNEL") == 50


@pytest.mark.parametrize("change", [
    {"status": "FAILED"}, {"product_id": "wrong"}, {"telegram_preflight_project_id": "wrong"},
    {"attempted_at": (NOW + timedelta(minutes=1)).isoformat()}, {"last_success_at": "unknown"},
    {"telegram_target_selection": None}, {"telegram_draftable_target_count": False},
    {"telegram_draftable_target_count": 1}, {"telegram_preflight_ready": False},
    {"telegram_target_selection": {"total": 0, "partial": False, "targets": []}},
])
def test_missing_or_unreliable_information_does_not_signal_zero(context, change):
    store, key = context["store"], str(context["product_id"])
    assert demand_for(**context, now=NOW, allowed=BOTH) is None
    _save(store, context["product_id"], context["project_id"], [])
    store.put(REFRESH, key, {**store.get(REFRESH, key), **change})
    assert demand_for(**context, now=NOW, allowed=BOTH) is None


def test_stock_is_valid_for_one_refresh_interval_only(context):
    _save(context["store"], context["product_id"], context["project_id"], [])
    assert demand_for(**context, allowed=BOTH, now=NOW - timedelta(seconds=1)) is None
    assert demand_for(**context, allowed=BOTH, now=NOW + timedelta(hours=6)) is None
    assert demand_for(**context, allowed=BOTH, now=NOW + timedelta(minutes=359)).ready == 0


@pytest.mark.parametrize(("namespace", "record"), [
    (GRANT, {"status": "PAUSED"}), (GRANT, {"revoked_at": NOW.isoformat()}),
    (GRANT, {"max_publishes_per_day": 0}), (GRANT, {"max_publishes_per_day": 11}),
    (GRANT, {"max_publishes_per_day": True}), (GRANT, {"max_publishes_per_day": "3"}),
    (GRANT, {"authorized_at": NOW.isoformat()}), (CONNECTION, {"connected_at": NOW.isoformat()}),
    (CONNECTION, {"project_id": "wrong"}),
])
def test_invalid_or_changed_publisher_cannot_claim_previous_scan(context, namespace, record):
    store = context["store"]
    _save(store, context["product_id"], context["project_id"], [])
    store.put(namespace, str(context["project_id"]), record)
    assert demand_for(**context, now=NOW, allowed=BOTH) is None


def test_two_formats_of_the_same_group_cover_one_publication(context):
    rows = [_target("same_group", mode) for mode in ("GROUP_REPLY", "STANDALONE_POST")]
    _save(context["store"], context["product_id"], context["project_id"], rows, daily=2)
    assert demand_for(**context, now=NOW, allowed=BOTH) == Demand(("CHANNEL",), 0, 1, 2)
