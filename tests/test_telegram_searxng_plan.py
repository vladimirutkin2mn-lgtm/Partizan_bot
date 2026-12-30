"""Exercise the real worker and read-only project view with synthetic saved scans."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_telegram_searxng import GAPS, NOW, SIX, _active, _measure, _service

from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, current_plan
from app.telegram_searxng_limits import PROJECT_GAP, SLOT

GRANT = "customer_telegram_automation_authorization"


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr("app.telegram_searxng.get_settings", lambda: SimpleNamespace(
        telegram_searxng_enabled=True,
    ))
    return MemoryRuntimeStateStore()


def _view(store, project, at):
    return CustomerTelegramDiscoveryService(store).for_project(project, now=at)


@pytest.mark.parametrize("groups", [2, 3, 4])
async def test_full_group_queue_collects_channels_without_releasing_then_checks_one(store, groups):
    product, project = _active(store)
    key = str(product.id)
    store.put(GRANT, str(project), {"max_publishes_per_day": 2})
    _measure(store, product, project, NOW, pending_groups=groups)
    service, search = _service(store, return_value=("channel_one", "channel_two"))
    registry = TelegramCommunityRegistry(store)
    initial = _view(store, project, NOW)
    assert initial.last_searxng is None and initial.searxng_summary is None
    assert initial.searxng_plan == {
        "collection": "QUEUED", "verification": "ENOUGH_TARGETS",
        "formats": ["CHANNEL"], "channels": 0, "groups": groups, "daily": 2, "reserve_size": 0,
        "stock": {
            "ready": 0, "available": groups, "excluded": 0, "partial": False,
            "targets": [{"handle": f"group_{i}", "surface": "GROUP", "reason": "AVAILABLE"}
                        for i in range(groups)],
        },
    }
    assert store.get(SEARXNG_RUN, key) is None and store.get(SEARXNG_SERVICE, "instance") is None
    search.assert_not_awaited()

    result = await service.run_once(now=NOW)
    assert result["surface"] == "CHANNEL" and result["reserved_count"] == 2
    assert (await service.run_once(now=NOW + timedelta(minutes=5)))["status"] == "NOT_DUE"
    assert not registry.list_for_product(key)
    state = store.get(SEARXNG_RUN, key)
    plan = _view(store, project, NOW + SLOT).searxng_plan
    assert plan["collection"] == "WAITING" and plan["collection_after"] == (NOW + PROJECT_GAP).isoformat()
    assert plan["verification"] == "ENOUGH_TARGETS" and plan["reserve_size"] == 2
    assert store.get(SEARXNG_RUN, key) == state and "channel_one" not in str(plan)
    search.assert_awaited_once()

    # A second attempt rotates the template without targeting a group or promoting a lead.
    assert (await service.run_once(now=NOW + PROJECT_GAP))["surface"] == "CHANNEL"
    assert not registry.list_for_product(key)
    assert _view(store, project, NOW + SIX).searxng_plan["collection"] == "STALE_SCAN"
    assert await service.run_once(now=NOW + SIX) is None
    assert search.await_count == 2
    _measure(store, product, project, NOW + SIX, pending_groups=1)
    assert _view(store, project, NOW + SIX).searxng_plan["verification"] == "QUEUED"
    await service.run_once(now=NOW + SIX)
    assert len(registry.list_for_product(key)) == 1
    plan = _view(store, project, NOW + SIX).searxng_plan
    assert plan["verification"] == "WAITING" and plan["verification_after"] == (NOW + 2 * SIX).isoformat()
    assert plan["reserve_size"] == 1
    _measure(store, product, project, NOW + 2 * SIX, pending_groups=1)
    assert _view(store, project, NOW + 2 * SIX).searxng_plan["verification"] == "PENDING_CHECKS"
    await service.run_once(now=NOW + 2 * SIX)
    assert len(registry.list_for_product(key)) == 1


async def test_collection_only_miss_never_satisfies_the_paid_search_gate(store):
    product, project = _active(store)
    at = datetime.now(UTC)
    _measure(store, product, project, at, ready=3)
    service, search = _service(store, return_value=())
    result = await service.run_once(now=at)
    assert result["surface"] == "GROUP" and result["status"] == "NO_PUBLIC_LINKS"
    for daily in (3, 4):
        store.put(GRANT, str(project), {"max_publishes_per_day": daily})
        gate = service.pipeline_status(product, surface_gaps=GAPS)
        assert gate == {"status": "NOT_DUE", "attempted": False}
    search.assert_awaited_once()


async def test_available_formats_and_reserve_capacity_stop_free_collection(store):
    product, project = _active(store)
    key = str(product.id)
    _measure(store, product, project, NOW, ready=1, pending_groups=2)
    service, search = _service(store, return_value=())
    plan = _view(store, project, NOW).searxng_plan
    assert plan["collection"] == plan["verification"] == "ENOUGH_TARGETS"
    assert await service.run_once(now=NOW) is None
    _measure(store, product, project, NOW, pending_groups=3)
    store.put(SEARXNG_RUN, key, {
        "project_id": str(project), "scope": store.get(REFRESH_NAMESPACE, key)["telegram_searxng_scope"],
        "reserve_size": 50, "reserve": [{"handle": f"example_{i}", "surface": "CHANNEL"} for i in range(50)],
    })
    plan = _view(store, project, NOW).searxng_plan
    assert plan["collection"] == "RESERVE_FULL" and plan["verification"] == "ENOUGH_TARGETS"
    assert await service.run_once(now=NOW) is None
    search.assert_not_awaited()


async def test_disabled_format_does_not_open_collection(store):
    product, project = _active(store)
    key = str(product.id)
    mandate = store.get("growth_mandate", key)
    store.put("growth_mandate", key, {**mandate, "allowed_actions": ["REPLY"]})
    _measure(store, product, project, NOW, pending_groups=3)
    service, search = _service(store, return_value=())
    plan = _view(store, project, NOW).searxng_plan
    assert plan["formats"] == [] and "channels" not in plan and plan["groups"] == 3
    assert await service.run_once(now=NOW) is None
    search.assert_not_awaited()


def test_missing_evidence_unavailable_topics_and_pauses_are_not_empty_results(store, monkeypatch):
    product, project = _active(store, name="https://example.org", titles=("@someone",))
    key = str(product.id)
    plan = _view(store, project, NOW).searxng_plan
    assert plan["collection"] == "NO_QUERY" and plan["verification"] == "RESERVE_EMPTY"
    run = store.get(REFRESH_NAMESPACE, key)
    store.put(REFRESH_NAMESPACE, key, {**run, "telegram_target_selection": None})
    assert _view(store, project, NOW).searxng_plan == {
        "collection": "UNAVAILABLE", "verification": "UNAVAILABLE",
    }
    store.delete(REFRESH_NAMESPACE, key)
    assert _view(store, project, NOW).searxng_plan["collection"] == "AWAITING_SCAN"
    store.put(GRANT, str(project), {"status": "PAUSED"})
    assert _view(store, project, NOW).searxng_plan == {"collection": "PAUSED", "verification": "PAUSED"}
    monkeypatch.setattr("app.telegram_searxng.get_settings", lambda: SimpleNamespace(
        telegram_searxng_enabled=False,
    ))
    assert current_plan(store, product.id, project, now=NOW)["collection"] == "DISABLED"
    assert store.get(SEARXNG_RUN, key) is None and store.get(SEARXNG_SERVICE, "instance") is None


def test_ambiguous_project_or_unrelated_owner_has_no_counts(store):
    product, project = _active(store)
    other = str(uuid4())
    store.put(SEARXNG_RUN, str(product.id), {"project_id": other, "reserve_size": 10})
    assert _view(store, project, NOW).searxng_plan == {
        "collection": "UNAVAILABLE", "verification": "UNAVAILABLE",
    }
    store.put("customer_acquisition_projects", other, {"id": other, "product_id": str(product.id)})
    assert _view(store, project, NOW).searxng_plan is None


def test_partial_trace_and_inconsistent_reserve_do_not_report_false_zeroes(store):
    product, project = _active(store)
    _measure(store, product, project, NOW, ready=53, pending_groups=1)
    plan = _view(store, project, NOW).searxng_plan
    assert "channels" not in plan and "groups" not in plan
    assert plan["collection"] == plan["verification"] == "UNAVAILABLE"
    assert plan["stock"]["partial"] and len(plan["stock"]["targets"]) == 50
    key = str(product.id)
    store.put(SEARXNG_RUN, key, {
        "project_id": str(project), "scope": store.get(REFRESH_NAMESPACE, key)["telegram_searxng_scope"],
        "reserve_size": 2,
    })
    assert _view(store, project, NOW).searxng_plan == {
        "collection": "UNAVAILABLE", "verification": "UNAVAILABLE",
    }
