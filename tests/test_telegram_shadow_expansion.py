"""The discovery objective has no publication plan or execution rights."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from test_autonomous_opportunity_refresh_adaptive import adaptive_refresh  # noqa: F401
from test_telegram_search_shadow import _configure, _non_shadow, _rows, pilot  # noqa: F401
from test_telegram_searxng import NOW, SIX, _measure, _service

from app import telegram_search_shadow as shadow
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE as REGISTRY
from app.telegram_native_flood_wait import record_research_flood_wait
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng import SEARXNG_RUN
from app.telegram_shadow_policy import expand
from app.telegram_shadow_report import _output, render_html


def _expand(monkeypatch, product, project, start=NOW, **overrides):
    settings = _configure(monkeypatch, product.id, project, start)
    config = json.loads(settings.telegram_search_shadow_json.get_secret_value())
    del config["days"]
    config.update(objective="NEW_COMMUNITIES")
    config.update(overrides)
    settings.telegram_search_shadow_json = SecretStr(json.dumps(config))
    return settings


async def test_growth_continues_after_plan_is_full_without_spending(monkeypatch, pilot):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    _measure(store, product, project, NOW, ready=4, pending_groups=2)
    before = deepcopy(store._payloads)
    service, search = _service(store)
    assert await service.run_once(now=NOW) is None
    search.assert_not_awaited()
    assert _non_shadow(store) == before
    row, = _rows(store)
    assert (row["a"], row["b"], row["reason"]) == ("WAIT", "COLLECT", "EXPAND")
    assert row["tasks"] is row["covered"] is None
    assert datetime.fromisoformat(row["deadline"]) == NOW + timedelta(days=7)
    _measure(store, product, project, NOW + SIX, ready=6, pending_groups=3)
    await service.run_once(now=NOW + SIX)
    search.assert_not_awaited()
    assert len(_rows(store, NOW + SIX)) == 2


@pytest.mark.parametrize(("changes", "action", "reason"), [
    ({}, "COLLECT", "EXPAND"),
    ({"stage": "ADAPTIVE"}, "ADAPT", "EXPAND"),
    ({"reserve": 2, "pending": 2}, "VERIFY", "EXPAND"),
    ({"pending": 3}, "WAIT", "PENDING"),
    ({"reserve": 1, "verify": "WAITING"}, "WAIT", "VERIFY_BLOCKED"),
    ({"collect": "WAITING"}, "WAIT", "COLLECT_BLOCKED"),
    ({"paused": True}, "WAIT", "FLOOD_WAIT"),
    ({"minutes_left": 9}, "WAIT", "TOO_LATE"),
])
def test_expansion_respects_independent_search_limits(changes, action, reason):
    inputs = dict(stage="WEB", reserve=0, pending=0, batch_size=3, verify="QUEUED",
                  collect="QUEUED", paused=False, minutes_left=10, lead_minutes=10)
    assert expand(**(inputs | changes)) == (action, reason)


@pytest.mark.parametrize("config", [
    {"objective": "typo"}, {"days": [{"tasks": [], "slots": 0}] * 7},
    {"release": "b" * 40}, {"verify_minutes": 0}, {"start": NOW + SIX},
])
def test_invalid_or_mixed_config_stays_off(monkeypatch, pilot, config):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project, **config)
    assert shadow.observe_web(store, NOW) is None
    assert shadow.report(store, now=NOW)["status"] == "UNAVAILABLE"
    assert not store.list_namespace(shadow.JOURNAL)


async def test_reserve_verification_does_not_depend_on_publish_cap(monkeypatch, pilot):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    store.put("customer_telegram_automation_authorization", str(project), {"max_publishes_per_day": 1})
    service, search = _service(store, return_value=("private_club",))
    await service.run_once(now=NOW)
    _measure(store, product, project, NOW + SIX, ready=1, pending_groups=2)
    store.put(REGISTRY, "held", {"id": "held", "product_id": str(product.id), "metadata": {
        "searxng_released_at": NOW.isoformat(), "native_research_status": "NOT_CHECKED", "handle": "another",
    }})
    before = deepcopy(_non_shadow(store))
    await service.run_once(now=NOW + SIX)
    row = _rows(store, NOW + SIX)[-1]
    assert (row["a"], row["b"]) == ("WAIT", "VERIFY")
    assert _non_shadow(store) == before
    assert store.get(SEARXNG_RUN, str(product.id))["reserve_size"] == 1
    search.assert_awaited_once()


def test_shared_flood_wait_is_deduplicated_clipped_and_not_attributed(monkeypatch, pilot):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    record_research_flood_wait(store, 120, now=NOW - timedelta(seconds=60))
    record_research_flood_wait(store, 90, now=NOW + timedelta(seconds=30))
    start = NOW + timedelta(seconds=31)
    prior = deepcopy(store._payloads)
    first = shadow.observe_web(store, start)
    assert first.row.reason == "FLOOD_WAIT" and first.row.b == "WAIT" and store._payloads == prior
    shadow.finish_web(store, first, start)
    assert shadow.report(store, now=start)["flood"] == {"events": 2, "starts": 1, "samples": 1, "seconds": 31}
    later = NOW + timedelta(minutes=5)
    _measure(store, product, project, later)
    sample = shadow.observe_web(store, later)
    assert sample.row.reason == "EXPAND"
    shadow.finish_web(store, sample, later)
    result = shadow.report(store, now=later)
    assert result["flood"] == {"events": 2, "starts": 1, "samples": 2, "seconds": 120}
    assert _output(result)["summary"]["growth_a"]["shared_flood_wait"] == result["flood"]
    assert "Общая сессия" in render_html(result)


def _register(store, product, peer, seen=NOW):
    store.put(REGISTRY, str(peer), {
        "id": str(peer), "product_id": str(product.id), "first_seen_at": seen.isoformat(),
        "native_snapshot": {"telegram_entity_id": peer, "native_research_status": "VERIFIED"},
    })


def _complete(store, product, project, at, peers, *, mutate=False):
    key, scope = str(product.id), str(project)
    _measure(store, product, project, at)
    context = shadow._context(store, key, scope, at)
    binding = shadow._Binding(shadow._binding(store, shadow._pilot(), context.scope), True)
    record = store.get(REFRESH_NAMESPACE, key)
    sample = shadow.observe_adaptive(store, key, scope, None, at, binding)
    if mutate:
        store.put(REFRESH_NAMESPACE, key, {**record, "status": "FAILED"})
    for _ in range(2):
        shadow.finish_adaptive(store, sample, False, at, record=record, peers=peers)


def test_one_count_per_community_even_across_modes_and_refreshes(monkeypatch, pilot):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    for peer in (9312345, 6, 7):
        _register(store, product, peer)
    _register(store, product, 8, NOW - SIX)
    _complete(store, product, project, NOW, ({9312345, 8}, {6}))
    _complete(store, product, project, NOW + SIX, ({9312345}, {6, 7, 9312345}))
    _complete(store, product, project, NOW + SIX * 2, ({9312345}, {6, 7}), mutate=True)
    data = shadow.report(store, now=NOW + SIX * 2)
    assert len(data["rows"]) == 2
    assert [r["communities"] for r in data["rows"]] == [2, 1]
    assert data["rows"][0]["channels"] == 1
    counts = _output(data)["summary"]
    assert counts["growth_a"]["additions"]["communities"] == {"observed": 2, "sum": 3}
    assert counts["b_observed"] is None
    assert counts["growth_a"]["cost"]["actual_cost_per_community_usd"] is None
    assert counts["growth_a"]["requests"]["tgstat_requests"]["sum"] is None
    public = render_html(data) + str(data)
    journal = store.get(shadow.JOURNAL, str(project))
    assert "9312345" not in str(journal) and str(product.id) not in public
    assert not any(token in public for token in journal["ledger"]["channels"])
    assert "контрольном плане" not in public and "Расширение базы" in public


def test_missing_identity_masks_one_category_and_forbids_ratio(monkeypatch, pilot):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    _register(store, product, 10)
    monkeypatch.setattr(shadow, "costs_allowed", lambda *_: True)
    monkeypatch.setattr(shadow, "search_receipts", lambda *a, **k: {
        "window_llm_estimated_usd": "0.12", "window_llm_priced": 2, "window_llm_observed": 2,
    })
    _complete(store, product, project, NOW, ({11}, {10}))
    result = shadow.report(store, now=NOW)
    row, = result["rows"]
    assert row["channels"] is None and row["groups"] == 1 and not row["complete"]
    cost = _output(result)["summary"]["growth_a"]["cost"]
    assert cost["window_llm_estimated_usd"] == "0.12"
    assert cost["window_llm_estimated_per_community_usd"] is None
    monkeypatch.setattr(shadow, "costs_allowed", lambda *_: False)
    assert "0.12" not in str(shadow.report(store, now=NOW))


def test_cost_never_turns_into_a_charge_or_a_b_result(monkeypatch, pilot):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    _register(store, product, 1)
    _register(store, product, 2)
    monkeypatch.setattr(shadow, "costs_allowed", lambda *_: True)
    monkeypatch.setattr(shadow, "search_receipts", lambda *a, **k: {
        "window_llm_estimated_usd": "0.000123", "window_llm_priced": 2, "window_llm_observed": 2,
        "native_requests": 1, "tgstat_requests": 0,
    })
    _complete(store, product, project, NOW, ({1}, {2}))
    result = _output(shadow.report(store, now=NOW))["summary"]
    stats = result["growth_a"]
    assert stats["requests"]["native_requests"]["sum"] == 1
    assert stats["requests"]["tgstat_requests"]["sum"] == 0
    assert stats["cost"]["window_llm_estimated_per_community_usd"] == "0.0000615"
    assert stats["cost"]["actual_billed_usd"] is None and result["b_observed"] is None


async def test_full_refresh_with_several_posts_of_one_peer(monkeypatch, adaptive_refresh):  # noqa: F811
    service, audience, project, product = adaptive_refresh
    store, prod = service._store, SimpleNamespace(id=product)
    now = datetime.now(UTC)
    _expand(monkeypatch, prod, project, now - SIX)
    key, pid = str(product), str(project)
    store.put("customer_acquisition_projects", pid, {
        "id": pid, "product_id": key, "channel_preferences": {"TELEGRAM": "AUTO"},
    })
    store.put("product_intake", key, {"product": {"id": key, "status": "CONFIRMED", "name": "Books"}})
    store.put("icp_generation", key, {"product_id": key, "icps": [{"product_id": key, "title": "Book"}]})
    monkeypatch.setattr(service, "_prepare_saved_memberships_for_review", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "_preflight_target", AsyncMock(
        return_value=TelegramOpportunityPreflightResult(status="READY"),
    ))
    _register(store, prod, 56, now)
    audience.live = lambda: [
        SimpleNamespace(status="ACTIVE", freshness="FRESH", platform="TELEGRAM", kind="COMMENT",
                        url=f"https://t.me/onebook/{i}") for i in range(1, 6)
    ]
    original = audience.snapshot

    def snapshot(*args):
        data = original(*args)
        for item in data.opportunities:
            item.metadata["telegram_entity_id"] = 56
        return data

    monkeypatch.setattr(audience, "snapshot", snapshot)
    result, = await service.run_once(interval_seconds=21600, prospect_telegram=True,
                                     prepare_group_memberships=True)
    assert result["status"] == "REFRESHED" and result["telegram_draftable_target_count"] == 5
    row, = _rows(store, datetime.now(UTC))
    assert row["a"] == "WAIT" and row["b"] == "ADAPT"
    assert (row["channels"], row["groups"], row["communities"]) == (1, None, 1)
    assert not audience.adaptive_calls and audience.discover_calls == 1


def test_malformed_flood_evidence_cannot_be_a_measured_zero(monkeypatch, pilot):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    store.put("telegram_research_flood_wait", "invalid", {
        "id": "invalid", "recorded_at": NOW.isoformat(), "status": "TELEGRAM_FLOOD_WAIT",
        "blocked_until": (NOW + timedelta(seconds=120)).isoformat(), "seconds": 42,
    })
    sample = shadow.observe_web(store, NOW)
    assert sample.row.reason == "FLOOD_WAIT"
    shadow.finish_web(store, sample, NOW)
    flood = shadow.report(store, now=NOW)["flood"]
    assert flood["partial"] and flood["events"] is flood["seconds"] is None


def test_partial_gain_and_duplicate_do_not_hide_known_or_unknown(monkeypatch, pilot):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    _register(store, product, 22)
    _complete(store, product, project, NOW, ({22, 23}, set()))
    _complete(store, product, project, NOW + SIX, ({22, None}, set()))
    data = shadow.report(store, now=NOW + SIX)
    first, second = data["rows"]
    assert first["channels"] == first["communities"] == 1 and not first["complete"]
    assert second["channels"] is second["communities"] is None and not second["complete"]
    assert _output(data)["summary"]["growth_a"]["additions"]["communities"]["sum"] == 1


@pytest.mark.parametrize("change", ["joins", "mode", "recovered", "status"])
def test_changed_permissions_without_reauthorization(monkeypatch, pilot, change):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    scope = str(project)
    auth = "customer_telegram_automation_authorization"
    owner = "customer_acquisition_projects"
    store.put(auth, scope, {"allow_community_joins": True, "status": "ENABLED", "max_publishes_per_day": 3})
    first = shadow.observe_web(store, NOW)
    shadow.finish_web(store, first, NOW)
    before = deepcopy(store.get(shadow.JOURNAL, scope))
    _measure(store, product, project, NOW + SIX)
    later = shadow.observe_web(store, NOW + SIX)
    assert later is not None
    namespace, patch = {
        "joins": (auth, {"allow_community_joins": False}),
        "mode": (owner, {"channel_publisher_modes": {"TELEGRAM": "POOL"}}),
        "recovered": (owner, {"access_recovered_at": NOW.isoformat()}),
        "status": (auth, {"status": "PENDING"}),
    }[change]
    store.put(namespace, scope, {**store.get(namespace, scope), **patch})
    shadow.finish_web(store, later, NOW + SIX)
    assert store.get(shadow.JOURNAL, scope) == before
    assert shadow.report(store, now=NOW + SIX)["status"] == "UNAVAILABLE"


async def test_partial_stock_logs_unknown_without_acting_on_the_reserve(monkeypatch, pilot):  # noqa: F811
    store, product, project = pilot
    _expand(monkeypatch, product, project)
    service, search = _service(store, return_value=("another_chat",))
    await service.run_once(now=NOW)
    assert store.get(SEARXNG_RUN, str(product.id))["reserve_size"] == 1
    at = NOW + SIX
    _measure(store, product, project, at, ready=52)
    before = deepcopy(_non_shadow(store))
    for _ in range(2):
        assert await service.run_once(now=at) is None
    search.assert_awaited_once()
    assert _non_shadow(store) == before
    _, row = _rows(store, at)
    assert (row["a"], row["b"], row["reason"]) == ("WAIT", "UNKNOWN", "INCOMPLETE")
    assert row["collection"] == row["verification"] == "NA"
    assert row["covered"] is None and row["attempted"] is False and row["released"] is None
