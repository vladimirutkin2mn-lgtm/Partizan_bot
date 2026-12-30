"""The shadow observes production decisions, never takes the production turn."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from test_autonomous_opportunity_refresh_adaptive import adaptive_refresh  # noqa: F401
from test_telegram_searxng import NOW, SIX, _active, _measure, _service

from app import telegram_search_shadow as shadow
from app.config import Settings
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_native_flood_wait import record_research_flood_wait
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE
from app.telegram_shadow_report import main

DAY = timedelta(days=1)


def _configure(monkeypatch, product, project, start=NOW, **overrides):
    config = dict(
        product=str(product), project=str(project), start=start.isoformat(), release="a" * 40,
        days=[{"tasks": ["COMMENT"], "slots": 1}] * 7,
        adaptive_minutes=10, verify_minutes=15, collect_minutes=30,
    )
    config.update(overrides)
    settings = SimpleNamespace(telegram_search_shadow_json=SecretStr(json.dumps(config)),
                               partizan_release_sha="a" * 40)
    monkeypatch.setattr(shadow, "get_settings", lambda: settings)
    return settings


@pytest.fixture
def pilot(monkeypatch):
    monkeypatch.setattr("app.telegram_searxng.get_settings", lambda: SimpleNamespace(
        telegram_searxng_enabled=True,
    ))
    store = MemoryRuntimeStateStore()
    product, project = _active(store)
    _configure(monkeypatch, product.id, project)
    return store, product, project


def _rows(store, at=NOW):
    report = shadow.report(store, now=at)
    assert report["status"] in {"OK", "FINISHED", "EMPTY"}
    return report["rows"]


def _non_shadow(store):
    return {k: v for k, v in store._payloads.items() if k[0] != shadow.JOURNAL}


async def test_production_turn_identical_and_report_is_private(monkeypatch, pilot, capsys):
    store, product, project = pilot
    control = MemoryRuntimeStateStore()
    control._payloads = deepcopy(store._payloads)
    _configure(monkeypatch, product.id, project)
    service, search = _service(store, return_value=("private_club",))
    result = await service.run_once(now=NOW)
    with monkeypatch.context() as off:
        off.setattr(shadow, "get_settings", lambda: SimpleNamespace(telegram_search_shadow_json=None))
        baseline, query = _service(control, return_value=("private_club",))
        assert await baseline.run_once(now=NOW) == result
        assert _non_shadow(store) == control._payloads
        assert control.get(shadow.JOURNAL, str(project)) is None
        assert query.await_args_list == search.await_args_list
    search.assert_awaited_once()
    row, = _rows(store)
    assert (row["a"], row["b"], row["reason"]) == ("COLLECT", "COLLECT", "GAP")
    assert row["attempted"] and row["reserved"] == 1 and row["released"] is None
    original = deepcopy(store._payloads)
    monkeypatch.setattr("app.telegram_shadow_report.get_runtime_store", lambda: store)
    with monkeypatch.context() as ctx:
        ctx.setattr("app.telegram_shadow_report.datetime", type("Clock", (datetime,), {
            "now": staticmethod(lambda tz: NOW),
        }))
        assert main([]) == 0
        data = json.loads(capsys.readouterr().out)
        assert data["summary"]["agreed"] == 1 and data["summary"]["b_observed"] is None
        assert main(["--html"]) == 0
        html = capsys.readouterr().out
        assert "Собрать адреса" in html
    assert store._payloads == original
    for secret in ("private_club", "secret content", "phone 55555", str(project), str(product.id)):
        assert secret not in html + str(data) + str(store.get(shadow.JOURNAL, str(project)))


async def test_known_group_surplus_cannot_cover_comment_and_b_cannot_release(pilot):
    store, product, project = pilot
    key = str(product.id)
    grant = "customer_telegram_automation_authorization"
    store.put(grant, str(project), {"max_publishes_per_day": 2})
    _measure(store, product, project, NOW, pending_groups=3)
    service, search = _service(store, return_value=("channel_one",))
    await service.run_once(now=NOW)
    _measure(store, product, project, NOW + SIX, pending_groups=3)
    await service.run_once(now=NOW + SIX)
    row = _rows(store, NOW + SIX)[-1]
    assert (row["covered"], row["a"], row["b"]) == (0, "COLLECT", "VERIFY")
    assert row["verification"] == "ENOUGH_TARGETS" and row["target"] == "COMMENT"
    assert row["reserved"] == 0 and row["released"] is None
    assert store.get(SEARXNG_RUN, key)["reserve_size"] == 1
    assert search.await_count == 2


async def test_one_observation_per_measurement_not_one_per_poll_and_no_stale_receipt(pilot):
    store, product, project = pilot
    service, search = _service(store, return_value=("channel_one",))
    await service.run_once(now=NOW)
    await service.run_once(now=NOW + timedelta(minutes=5))
    assert len(_rows(store, NOW + SIX)) == 1
    # Previous release and previous request are not receipts for this measurement.
    at = NOW + timedelta(minutes=10)
    _measure(store, product, project, at)
    await service.run_once(now=at)
    row = _rows(store, at)[-1]
    assert row["attempted"] is False and row["reserved"] is row["released"] is None
    assert row["a"] == row["b"] == "WAIT"
    search.assert_awaited_once()


async def test_verified_transfer_and_new_query_are_distinct_receipts(pilot):
    store, product, project = pilot
    service, search = _service(store, side_effect=[("channel_one",), ("new_channel",)])
    await service.run_once(now=NOW)
    _measure(store, product, project, NOW + SIX)
    await service.run_once(now=NOW + SIX)
    row = _rows(store, NOW + SIX)[-1]
    assert row["a"] == row["b"] == "VERIFY"
    assert row["attempted"] and row["reserved"] == row["released"] == 1
    assert search.await_count == 2


async def test_a_waits_b_can_request_backup_without_creating_a_request(monkeypatch, pilot):
    store, product, project = pilot
    days = [{"tasks": ["COMMENT"], "slots": 1, "backup": True}] * 7
    _configure(monkeypatch, product.id, project, days=days)
    _measure(store, product, project, NOW, ready=1, pending_groups=2)
    before = deepcopy(store._payloads)
    service, search = _service(store)
    assert await service.run_once(now=NOW) is None
    row, = _rows(store)
    assert (row["a"], row["b"], row["reason"], row["covered"]) == ("WAIT", "COLLECT", "BACKUP", 1)
    assert _non_shadow(store) == before
    search.assert_not_awaited()


@pytest.mark.parametrize("block", ["manual", "partial", "scope", "paused", "stale", "product",
                                  "wrong_project", "invalid", "not_started", "expired", "missing_mode"])
async def test_bad_evidence_is_never_an_invented_zero(monkeypatch, pilot, block):
    store, product, project = pilot
    at = NOW
    key = str(product.id)
    run = store.get(REFRESH_NAMESPACE, key)
    if block == "manual":
        store.put(REFRESH_NAMESPACE, key, {**run, "manual_search": True})
    elif block == "partial":
        _measure(store, product, project, NOW, ready=52)
    elif block == "scope":
        store.put(REFRESH_NAMESPACE, key, {**run, "telegram_searxng_scope": "other"})
    elif block == "paused":
        store.put("customer_telegram_automation_authorization", str(project), {"status": "PAUSED"})
    elif block == "stale":
        at += SIX
    elif block == "product":
        _configure(monkeypatch, uuid4(), project)
    elif block == "wrong_project":
        _configure(monkeypatch, product.id, uuid4())
    elif block == "invalid":
        _configure(monkeypatch, product.id, project, days=[{"tasks": ["ANY"], "slots": True}] * 7)
    elif block == "not_started":
        _configure(monkeypatch, product.id, project, NOW + DAY)
    elif block == "expired":
        at += 7 * DAY
        _measure(store, product, project, at)
    elif block == "missing_mode":
        _configure(monkeypatch, product.id, project, days=[{"tasks": ["STANDALONE_POST"], "slots": 1}] * 7)
    service, search = _service(store, return_value=())
    await service.run_once(now=at)
    if block == "partial":
        search.assert_not_awaited()
        assert store.get(SEARXNG_RUN, key) is None
    if block in ("partial", "missing_mode"):
        row, = _rows(store, at)
        assert row["b"] == "UNKNOWN" and row["covered"] is None
    else:
        assert store.list_namespace(shadow.JOURNAL) == []


async def test_flood_and_scheduled_verification_are_deadline_bounds(pilot):
    store, product, project = pilot
    expired = record_research_flood_wait(store, 60, now=NOW - SIX)
    record_research_flood_wait(store, 24 * 3600, now=NOW)
    before = deepcopy(store._payloads)
    assert shadow.observe_web(store, NOW).row.reason == "TOO_LATE"
    assert expired < NOW and store._payloads == before
    _measure(store, product, project, NOW + DAY)
    key = str(product.id)
    run = store.get(REFRESH_NAMESPACE, key)
    store.put(REFRESH_NAMESPACE, key, {**run, "next_attempt_at": (NOW + 2 * DAY).isoformat()})
    assert shadow.observe_web(store, NOW + DAY).row.reason == "TOO_LATE"


async def test_changed_plan_owner_or_scope_cannot_mix_history(monkeypatch, pilot):
    store, product, project = pilot
    service, _ = _service(store, return_value=())
    await service.run_once(now=NOW)
    assert shadow.report(store, now=NOW + 7 * DAY)["status"] == "FINISHED"
    saved = deepcopy(store.get(shadow.JOURNAL, str(project)))
    _configure(monkeypatch, product.id, project, collect_minutes=45)
    assert shadow.report(store, now=NOW)["status"] == "UNAVAILABLE"
    _configure(monkeypatch, product.id, project)
    ns = "customer_acquisition_projects"
    store.put(ns, str(project), {**store.get(ns, str(project)), "customer_account_id": str(uuid4())})
    assert shadow.report(store, now=NOW)["rows"] == []
    assert store.get(shadow.JOURNAL, str(project)) == saved


@pytest.mark.parametrize("fault", ["decision", "journal", "conflict", "transport"])
async def test_failure_does_not_change_or_retry_a(monkeypatch, pilot, fault):
    store, product, project = pilot
    if fault == "decision":
        monkeypatch.setattr(shadow, "decide", lambda **kw: 1 / 0)
    original = store.replace_snapshots

    def write(changes):
        if changes[0][0] == shadow.JOURNAL:
            if fault == "journal":
                raise RuntimeError("secret DB error")
            if fault == "conflict":
                return False
        return original(changes)

    monkeypatch.setattr(store, "replace_snapshots", write)
    service, search = _service(store, side_effect=RuntimeError() if fault == "transport" else None,
                               return_value=())
    result = await service.run_once(now=NOW)
    search.assert_awaited_once()
    assert result["attempted"] and store.get(SEARXNG_SERVICE, "instance")
    if fault == "transport":
        row, = _rows(store)
        assert row["attempted"] and row["reserved"] is None
    else:
        assert not store.list_namespace(shadow.JOURNAL)


def test_pilot_config_hidden_and_off_by_default(monkeypatch):
    monkeypatch.delenv("TELEGRAM_SEARCH_SHADOW_JSON", raising=False)
    assert Settings(_env_file=None).telegram_search_shadow_json is None
    settings = Settings(_env_file=None, telegram_search_shadow_json="private")
    assert "private" not in repr(settings)
    assert "telegram_search_shadow_json" not in settings.model_dump()


@pytest.mark.parametrize("change", ["none", "sender", "owner", "connection", "grant", "actions"])
async def test_first_pass_pins_supply_and_permissions(monkeypatch, adaptive_refresh, change):  # noqa: F811
    service, audience, project, product = adaptive_refresh
    store = service._store
    at = datetime.now(UTC)
    _configure(monkeypatch, product, project, at - SIX)
    key = str(product)
    ns = "customer_acquisition_projects"
    store.put(ns, str(project), {**store.get(ns, str(project)), "channel_preferences": {"TELEGRAM": "AUTO"}})
    store.put("product_intake", key, {"product": {"id": key, "status": "CONFIRMED", "name": "Books"}})
    store.put("icp_generation", key, {"product_id": key, "icps": [{"product_id": key, "title": "Book"}]})
    monkeypatch.setattr(service, "_prepare_saved_memberships_for_review", AsyncMock(return_value={}))
    monkeypatch.setattr(service, "_preflight_target", AsyncMock(
        return_value=TelegramOpportunityPreflightResult(status="READY"),
    ))
    audience.live = lambda: [
        SimpleNamespace(status="ACTIVE", freshness="FRESH", platform="TELEGRAM", kind="COMMENT",
                        url=f"https://t.me/{name}/1")
        for name in (("alpha", "bravo", "charlie", "delta", "echoo") if audience.adaptive_calls else ())
    ]
    original = audience.discover

    async def discover(*args, **kwargs):
        if change != "none":
            namespace, entity, patch = {
                "sender": ("customer_telegram_connection", str(project), {"telegram_user_id": 42}),
                "connection": ("customer_telegram_connection", str(project), {"project_id": str(uuid4())}),
                "grant": ("customer_telegram_automation_authorization", str(project),
                          {"project_id": str(uuid4())}),
                "owner": (ns, str(project), {"customer_account_id": str(uuid4())}),
                "actions": ("growth_mandate", key, {"allowed_actions": ["COMMENT", "REPLY"]}),
            }[change]
            store.put(namespace, entity, {**(store.get(namespace, entity) or {}), **patch})
        return await original(*args, **kwargs)

    monkeypatch.setattr(audience, "discover", discover)
    result, = await service.run_once(interval_seconds=21600, prospect_telegram=True,
                                     prepare_group_memberships=True)
    assert result["status"] == "REFRESHED" and result["telegram_draftable_target_count"] == 5
    if change != "none":
        assert not store.list_namespace(shadow.JOURNAL)
        return
    row, = _rows(store, datetime.now(UTC))
    assert row["a"] == row["b"] == "ADAPT" and row["covered"] == 0 and row["attempted"] is None
    assert len(audience.adaptive_calls) == 1


@pytest.mark.parametrize("change", ["status", "target", "project", "account", "action", "release"])
def test_no_web_receipt_after_silent_change_even_with_same_last_success(pilot, change):
    store, product, project = pilot
    sample = shadow.observe_web(store, NOW)
    assert sample is not None
    key = str(product.id)
    if change == "release":
        shadow.get_settings().partizan_release_sha = "b" * 40
    else:
        namespace, entity, patch = {
            "status": (REFRESH_NAMESPACE, key, {"status": "FAILED"}),
            "target": (REFRESH_NAMESPACE, key, {"telegram_target_selection": None}),
            "project": (REFRESH_NAMESPACE, key, {"telegram_preflight_project_id": str(uuid4())}),
            "account": ("customer_telegram_connection", str(project), {"telegram_user_id": 88}),
            "action": ("growth_mandate", key, {"allowed_actions": ["COMMENT", "STANDALONE_POST"]}),
        }[change]
        store.put(namespace, entity, {**store.get(namespace, entity), **patch})
    shadow.finish_web(store, sample, NOW)
    assert not store.list_namespace(shadow.JOURNAL)


def test_wrong_release_blocks_observer(pilot):
    store, _, _ = pilot
    shadow.get_settings().partizan_release_sha = "b" * 40
    assert shadow.observe_web(store, NOW) is None
    assert shadow.report(store, now=NOW)["status"] == "UNAVAILABLE"


def test_duplicate_completion_does_not_change_journal_or_leak_untrusted_rows(pilot):
    store, _, project = pilot
    sample = shadow.observe_web(store, NOW)
    shadow.finish_web(store, sample, NOW)
    first = deepcopy(store.get(shadow.JOURNAL, str(project)))
    shadow.finish_web(store, sample, NOW)
    assert first == store.get(shadow.JOURNAL, str(project))
    first["events"][sample.event]["reason"] = "private"
    store.put(shadow.JOURNAL, str(project), first)
    assert shadow.report(store, now=NOW) == {"status": "UNAVAILABLE", "rows": []}


def test_day_boundaries_and_new_window_do_not_reuse_past_observations(monkeypatch, pilot):
    store, product, project = pilot
    days = [{"tasks": ["COMMENT"], "slots": 1}] + [{"tasks": [], "slots": 0}] * 6
    settings = _configure(monkeypatch, product.id, project, days=days)

    def capture(at):
        _measure(store, product, project, at)
        sample = shadow.observe_web(store, at)
        assert sample
        shadow.finish_web(store, sample, at)

    capture(NOW)
    capture(NOW + DAY)
    first, second = _rows(store, NOW + DAY)
    assert first["reason"] == "GAP" and datetime.fromisoformat(first["deadline"]) == NOW + DAY
    assert second["reason"] == "NO_TASKS" and datetime.fromisoformat(second["deadline"]) == NOW + 2 * DAY
    settings.partizan_release_sha = "b" * 40
    assert shadow.report(store, now=NOW + DAY)["status"] == "UNAVAILABLE"
    end = NOW + 7 * DAY
    assert shadow.report(store, now=end)["status"] == "FINISHED"
    _configure(monkeypatch, product.id, project, start=end)
    assert shadow.report(store, now=end)["status"] == "EMPTY"
    capture(end)
    only, = _rows(store, end)
    assert datetime.fromisoformat(only["at"]) == end
