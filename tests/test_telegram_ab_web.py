"""Offline real queue turns, using a fake transport and an isolated quota ledger."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_telegram_searxng import NOW, SIX, _active, _measure, _service

from app import telegram_search_ab as ab
from app import workspace_llm_cost_pilot as scope
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_native_flood_wait import record_research_flood_wait
from app.telegram_search_experiment import Plan, Requests, Window
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, _context, current_plan
from app.telegram_searxng_client import SearxngError


@pytest.fixture()
def pilot(monkeypatch):
    monkeypatch.setattr("app.telegram_searxng.get_settings", lambda: SimpleNamespace(
        telegram_searxng_enabled=True,
    ))
    store = MemoryRuntimeStateStore()
    product, project = _active(store)
    key = str(product.id)
    plan = Plan(
        scope="e" * 64, objective="NEW_COMMUNITIES", seed=1, start=NOW, pairs=2, minutes=360,
        caps=Requests(native=0, similar=0, tgstat=0, paid=0, web=2),
        budget_usd_cents=0, attribution_minutes=0,
    )
    p = SimpleNamespace(
        store=store, key=key, product=product, project=project,
        window=Window(plan=plan, start=NOW, end=NOW + SIX, arm="B"),
        finished=Mock(),
        reserve=Mock(side_effect=lambda store, *_, changes: store.replace_snapshots(changes)),
    )
    monkeypatch.setattr(ab, "current", lambda store, k, scope, now: p.window if (
        k == key and scope == str(project)
    ) else None)
    monkeypatch.setattr(ab, "reserve_request", p.reserve)
    monkeypatch.setattr(ab, "finish_request", p.finished)
    return p


def _scan(p, *, ready=False, **extra):
    _measure(p.store, p.product, p.project, NOW, ready=2 if ready else 0, pending_groups=int(ready))
    run = p.store.get(REFRESH_NAMESPACE, p.key)
    p.store.put(REFRESH_NAMESPACE, p.key, {**run, "telegram_ab_window": ab.tag(p.window), **extra})


@pytest.mark.parametrize("arm, ready, expected", [("A", True, 0), ("A", False, 1), ("B", True, 1)])
async def test_same_stock_different_policy_both_arms_use_one_shared_slot(pilot, arm, ready, expected):
    p = pilot
    p.window = p.window.model_copy(update={"arm": arm})
    _scan(p, ready=ready)
    worker, search = _service(p.store, return_value=())
    if arm == "B":
        assert current_plan(p.store, p.key, p.project, now=NOW)["collection"] == "UNAVAILABLE"
    await worker.run_once(now=NOW)
    await worker.run_once(now=NOW + timedelta(minutes=45))
    assert p.finished.call_count == p.reserve.call_count == search.await_count == expected
    if expected:
        assert p.reserve.call_args.args == (p.store, p.window, "web", NOW)
        p.finished.assert_called_once_with(p.store, p.window, "web", NOW)
        assert len(p.store.get(SEARXNG_SERVICE, "instance")["history"]) == 1
        assert p.store.get(SEARXNG_RUN, p.key)["collection_only"] is (arm == "B")


@pytest.mark.parametrize("block", [
    "manual", "old", "stale_tag", "disabled", "flood", "early", "queue", "corrupt", "scope", "failed",
])
async def test_window_rejects_stale_measurements_pauses_and_short_lead_times(pilot, block):
    p = pilot
    _scan(p, **{
        "manual": {"manual_search": True},
        "old": {"attempted_at": (NOW - timedelta(seconds=1)).isoformat()},
        "stale_tag": {"telegram_ab_window": "yesterday"},
        "scope": {"telegram_searxng_scope": "obsolete"},
        "early": {"next_attempt_at": (NOW + SIX - timedelta(minutes=29)).isoformat()},
        "failed": {"status": "RUNNING"},
    }.get(block, {}))
    if block == "disabled":
        p.window = None
    if block == "flood":
        record_research_flood_wait(p.store, 60, now=NOW)
    if block in {"queue", "corrupt"}:
        run = p.store.get(REFRESH_NAMESPACE, p.key)
        p.store.put(SEARXNG_RUN, p.key, {
            "scope": run["telegram_searxng_scope"], "reserve_size": 1,
            "release_due": (NOW + SIX).isoformat(), "reserve": [{}] if block == "queue" else [],
        })
    worker, search = _service(p.store, return_value=())
    await worker.run_once(now=NOW)
    search.assert_not_awaited()
    p.reserve.assert_not_called()
    assert p.store.get(SEARXNG_SERVICE, "instance") is None


async def test_b_verifies_only_one_batch_before_collecting_again(pilot):
    p = pilot
    _scan(p, ready=True)
    handles = ("first_chat", "second_chat", "third_chat", "fourth_chat")
    worker, search = _service(p.store, return_value=handles)
    await worker.run_once(now=NOW)
    assert p.store.get(SEARXNG_RUN, p.key)["reserve_size"] == 4
    _scan(p, ready=True, next_attempt_at=(NOW + SIX - timedelta(minutes=14)).isoformat())
    later = NOW + timedelta(hours=2)
    await worker.run_once(now=later)
    assert p.store.get(SEARXNG_RUN, p.key)["reserve_size"] == 4
    _scan(p, ready=True)
    await worker.run_once(now=later)
    assert p.store.get(SEARXNG_RUN, p.key)["reserve_size"] == 1
    records = TelegramCommunityRegistry(p.store).list_for_product(p.key)
    assert len(records) == 3
    assert all(r["metadata"]["searxng_observed_at"] == NOW.isoformat() for r in records)
    await worker.run_once(now=later + timedelta(minutes=1))
    assert p.reserve.call_count == search.await_count == 1


@pytest.mark.parametrize("case", ["before", "after", "revoke", "timeout", "backoff"])
async def test_recheck_before_and_after_send_and_retain_unknown_attempt(pilot, case):
    p = pilot
    _scan(p)

    def claim(store, *_, changes):
        if case == "before":
            p.window = None
        return store.replace_snapshots(changes)

    def reply(**_):
        if case == "timeout":
            raise SearxngError("TIMEOUT")
        if case == "backoff":
            raise SearxngError("RATE_LIMITED", http_status=429)
        if case == "revoke":
            p.store.put("customer_telegram_automation_authorization", str(p.project), {"status": "REVOKED"})
        else:
            p.window = None
        return ("late_handle",)

    p.reserve.side_effect = claim
    worker, search = _service(p.store, side_effect=reply)
    await worker.run_once(now=NOW)
    assert search.await_count == int(case != "before")
    assert p.store.get(SEARXNG_RUN, p.key)["reserve_size"] == 0
    assert p.finished.call_count == int(case == "backoff")
    if case == "backoff":
        assert p.store.get(SEARXNG_SERVICE, "instance")["next_attempt_at"] == (NOW + 4 * SIX).isoformat()


@pytest.mark.parametrize("blocked", [False, True])
async def test_no_priority_bonus_for_b_and_denied_quota_leaves_turn_available(pilot, blocked):
    p = pilot
    _scan(p, ready=not blocked)
    other, project = _active(p.store, name="Second")
    if blocked:
        _measure(p.store, other, project, NOW, ready=1)
        p.reserve.side_effect = None
        p.reserve.return_value = False
    worker, search = _service(p.store, return_value=())
    await worker.run_once(now=NOW)
    assert p.reserve.call_count == int(blocked)
    assert search.await_count == 1
    assert p.store.get(SEARXNG_RUN, str(other.id))["status"] == "NO_PUBLIC_LINKS"
    assert p.store.get(SEARXNG_RUN, p.key) is None


async def test_manual_collection_does_not_inherit_the_experiment(pilot):
    p = pilot
    _scan(p)
    worker, search = _service(p.store, return_value=())
    context = _context(p.store, p.key, str(p.project), NOW)
    await worker.collect_manual(context, now=NOW)
    search.assert_awaited_once()
    p.reserve.assert_not_called()
    p.finished.assert_not_called()
    assert p.store.get(SEARXNG_RUN, p.key)["collection_only"]


async def test_recheck_binding_before_registry_write(pilot, monkeypatch):
    p = pilot
    _scan(p, ready=True)
    worker, search = _service(p.store, return_value=("first_chat",))
    await worker.run_once(now=NOW)
    original = TelegramCommunityRegistry.research_rows_if_new

    def switch(self, **kwargs):
        rows = original(self, **kwargs)
        p.window = None
        return rows

    monkeypatch.setattr(TelegramCommunityRegistry, "research_rows_if_new", switch)
    await worker.run_once(now=NOW + timedelta(hours=2))
    search.assert_awaited_once()
    assert p.store.get(SEARXNG_RUN, p.key)["reserve_size"] == 1
    assert not TelegramCommunityRegistry(p.store).list_for_product(p.key)


async def test_b_full_pending_batch_blocks_more_collection_even_with_empty_reserve(pilot):
    p = pilot
    _scan(p)
    worker, search = _service(p.store, return_value=("first_chat", "second_chat", "third_chat"))
    await worker.run_once(now=NOW)
    await worker.run_once(now=NOW + timedelta(hours=2))
    assert p.store.get(SEARXNG_RUN, p.key)["reserve_size"] == 0
    await worker.run_once(now=NOW + timedelta(hours=3))
    search.assert_awaited_once()
    assert p.reserve.call_count == 1


@pytest.mark.parametrize("outcome", ["timeout", "known", "cas_failed"])
async def test_shared_ledger_rejects_carryover_and_unresolved_attempts(monkeypatch, outcome):
    """Only stub identity and transport. Use actual windows, CAS, counts and source locks."""
    monkeypatch.setattr("app.telegram_searxng.get_settings", lambda: SimpleNamespace(
        telegram_searxng_enabled=True,
    ))
    store = MemoryRuntimeStateStore()
    product, project = _active(store)
    key, owner = str(product.id), str(project)
    monkeypatch.setattr(scope, "_PRODUCT_ID", key)
    monkeypatch.setattr(scope, "_PROJECT_ID", owner)
    monkeypatch.setattr(ab, "_pilot_binding", lambda *_: "e" * 64)
    plan = Plan(
        scope="e" * 64, objective="NEW_COMMUNITIES", seed=0, start=NOW, pairs=1, minutes=360,
        caps=Requests(native=0, similar=0, tgstat=0, paid=0, web=2),
        budget_usd_cents=0, attribution_minutes=0,
    )
    trial = ab._Trial(release="a" * 40, inventory="b" * 64, plan=plan)
    store.put(ab.CONTROL, owner, ab._pack(trial))
    first = ab.current(store, key, owner, NOW)
    assert first.arm == "B"
    _measure(store, product, project, NOW)
    run = store.get(REFRESH_NAMESPACE, key)
    store.put(REFRESH_NAMESPACE, key, {**run, "telegram_ab_window": ab.tag(first)})

    def reply(**_):
        if outcome == "timeout":
            raise SearxngError("TIMEOUT")
        if outcome == "cas_failed":
            monkeypatch.setattr(store, "replace_snapshots", lambda _: False)
        return ()

    worker, search = _service(store, side_effect=reply)
    original = store.replace_snapshots
    await worker.run_once(now=NOW)
    monkeypatch.setattr(store, "replace_snapshots", original)
    saved = store.get(ab.CONTROL, owner)
    counts = saved["counts"][ab.tag(first)]
    assert counts["reserved"] == {"web": 1}
    assert counts["confirmed"] == ({"web": 1} if outcome == "known" else {})
    assert saved["pending"] == ({} if outcome == "known" else {"web": ab.tag(first)})
    second = ab.current(store, key, owner, first.end)
    assert second.arm == "A"
    # Even a recent scan with the old tag cannot be dispatched in the next window.
    _measure(store, product, project, first.end)
    fresh = store.get(REFRESH_NAMESPACE, key)
    store.put(REFRESH_NAMESPACE, key, {**fresh, "telegram_ab_window": ab.tag(first)})
    await worker.run_once(now=first.end)
    search.assert_awaited_once()
    store.put(REFRESH_NAMESPACE, key, {**fresh, "telegram_ab_window": ab.tag(second)})
    await worker.run_once(now=first.end)
    assert search.await_count == (2 if outcome == "known" else 1)
