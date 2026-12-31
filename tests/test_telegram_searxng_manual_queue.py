"""A manual reservation may defer scheduled HTTP, but must never spend a second slot."""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from test_telegram_manual_sources import work as work
from test_telegram_searxng import _active, _measure
from test_telegram_searxng_google import _code, _fake
from test_telegram_searxng_operator import pilot_client as pilot_client

from app import telegram_searxng_comparison as probe
from app import telegram_searxng_google as google
from app import telegram_source_check as command
from app.config import get_settings
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, SearxngExpansion
from app.telegram_searxng_client import SearxngClient
from app.telegram_searxng_limits import PROJECT_GAP, SLOT
from app.telegram_searxng_operator import RECEIPTS
from app.telegram_searxng_priority import QUEUE
from tools.telegram_source_summary import summary


def _hold(c, delta=PROJECT_GAP):
    now = datetime.now(UTC)
    due = now + delta
    c.store.put(SEARXNG_RUN, c.key, {"next_attempt_at": due.isoformat()})
    return now, due


@pytest.mark.parametrize("selection", ["ALL", "SEARXNG"])
async def test_resume_one_web_step_only_and_keep_the_original_report(work, selection):
    c = work
    now, due = _hold(c)
    first = await command.execute_check(c.store, selection, "800")
    assert first["reports"][-1]["status"] == "QUEUED" and not c.web
    assert first == command.read_check(c.store, selection, report_id="800")
    assert "QUEUED" in summary(json.dumps(first).encode(), selection, "true")
    assert (await command.execute_check(c.store, selection, "800"))["state"] == "REPLAYED"
    assert (await command.execute_check(c.store, "SEARXNG", "801"))["state"] == "SKIPPED"
    assert not c.web and not c.store.get(SEARXNG_SERVICE, "instance")
    counts = len(c.transport.calls), c.catalog.await_count
    _measure(c.store, c.product, c.project, now)
    service = SearxngExpansion(c.store, enabled=True)
    await service.run_once(now=due - timedelta(microseconds=1))
    assert not c.web
    await service.run_once(now=due)
    await service.run_once(now=due)
    assert len(c.web) == 1 and not c.provider.calls
    assert (len(c.transport.calls), c.catalog.await_count) == counts
    final = command.read_check(c.store, selection, report_id="800")
    assert first["reports"][:-1] == final["reports"][:-1]
    assert final["reports"][-1]["status"] == "COMPLETED"
    assert final["reports"][-1]["added"] == 1 and final["reports"][-1]["attempted"]
    assert c.store.get(SEARXNG_RUN, c.key)["collection_only"] is True
    assert not c.store.list_namespace(QUEUE)


@pytest.mark.parametrize(("lead", "early"), [(10, False), (45, True), (60, True)])
async def test_only_non_conflicting_turns_for_other_projects(work, pilot_client, monkeypatch, lead, early):
    c = work
    now, due = _hold(c, timedelta(minutes=lead))
    product, project = _active(c.store)
    _measure(c.store, product, project, now)
    _fake(c, monkeypatch)
    code = _code(pilot_client)
    assert (await google.search(c.store, code, execute=True, run_id="801"))["state"] == "QUEUED"
    assert (await google.search(c.store, code, execute=True, run_id="802"))["state"] == "REPLAYED"
    assert len(c.store.list_namespace(QUEUE)) == 1
    service = SearxngExpansion(c.store, enabled=True)
    await service.run_once(now=now)
    assert len(c.web) == int(early)
    await service.run_once(now=due)
    assert len(c.web) == 1 + int(early)
    assert parse_qs(c.web[-1].content.decode())["engines"] == ["google"]
    assert not c.store.list_namespace(QUEUE)


async def test_unrelated_engine_pause_cannot_block_google(work, pilot_client, monkeypatch):
    c = work
    _, due = _hold(c)
    _fake(c, monkeypatch)
    until = (due + PROJECT_GAP).isoformat()
    c.store.put(SEARXNG_SERVICE, "instance", {"engine_waits": {"bing": until, "duckduckgo": until}})
    await google.search(c.store, _code(pilot_client), execute=True, run_id="803")
    await SearxngExpansion(c.store, enabled=True).run_once(now=due)
    assert len(c.web) == 1 and parse_qs(c.web[0].content.decode())["engines"] == ["google"]


@pytest.mark.parametrize("case", ["release", "mandate", "grant", "experiment", "disabled"])
async def test_stale_queued_web_does_not_resurrect(work, monkeypatch, case):
    c = work
    _, due = _hold(c)
    assert (await command.execute_check(c.store, "SEARXNG", "805"))["state"] == "QUEUED"
    snapshot = deepcopy(c.store._payloads)
    settings = get_settings()
    release = settings.partizan_release_sha
    if case == "release":
        monkeypatch.setattr(settings, "partizan_release_sha", "f" * 40)
    elif case == "mandate":
        c.store.put("growth_mandate", c.key, {**c.store.get("growth_mandate", c.key), "version": 999})
    elif case == "experiment":
        c.store.put(probe.ab.CONTROL, str(c.project), {"incomplete": True})
    elif case == "disabled":
        monkeypatch.setattr(settings, "telegram_searxng_enabled", False)
    else:
        c.store.put("customer_telegram_automation_authorization", str(c.project), {"status": "REVOKED"})
    await SearxngExpansion(c.store, enabled=settings.telegram_searxng_enabled).run_once(now=due)
    assert not c.store.list_namespace(QUEUE)
    assert not c.web and not c.store.get(SEARXNG_SERVICE, "instance")
    monkeypatch.setattr(settings, "partizan_release_sha", release)
    monkeypatch.setattr(settings, "telegram_searxng_enabled", True)
    for key in set(snapshot) | set(c.store._payloads):
        if key[0] not in (command.JOURNAL, QUEUE, RECEIPTS):
            if key in snapshot:
                c.store.put(*key, snapshot[key])
            else:
                c.store.delete(*key)
    await SearxngExpansion(c.store, enabled=True).run_once(now=due + SLOT)
    assert not c.web
    row, = command.read_check(c.store, "SEARXNG")["reports"]
    assert row["status"] == "FAILED" and row["attempted"] is False


async def test_crash_after_queued_claim_never_replays_across_workers(work, pilot_client, monkeypatch):
    c = work
    due = datetime.now(UTC) + SLOT
    c.store.put(SEARXNG_SERVICE, "instance", {"next_attempt_at": due.isoformat()})
    code = _code(pilot_client)
    await google.search(c.store, code, execute=True, run_id="806")
    started = asyncio.Event()

    async def interrupted(req):
        c.web.append(req)
        started.set()
        await asyncio.Event().wait()

    client = SearxngClient(httpx.MockTransport(interrupted))
    monkeypatch.setattr(probe, "SearxngClient", lambda: client)
    first = asyncio.create_task(SearxngExpansion(c.store, enabled=True).run_once(now=due))
    try:
        await asyncio.wait_for(started.wait(), 3)
        second = await SearxngExpansion(c.store, enabled=True).run_once(now=due)
        assert second["status"] == "ALREADY_CLAIMED" and not c.store.list_namespace(QUEUE)
        assert len(c.store.get(SEARXNG_SERVICE, "instance")["history"]) == 1
    finally:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
    await SearxngExpansion(c.store, enabled=True).run_once(now=due + PROJECT_GAP)
    assert (await google.search(c.store, code, execute=True, run_id="807"))["state"] == "REPLAYED"
    assert len(c.web) == 1


async def test_operator_arrives_between_scheduled_selection_and_claim(work, monkeypatch, pilot_client):
    """Submit through the actual service while a plan has selected a candidate but hasn't spent its slot."""
    c = work
    _fake(c, monkeypatch)
    now = datetime.now(UTC)
    _measure(c.store, c.product, c.project, now)
    code = _code(pilot_client)
    first = SearxngExpansion(c.store, enabled=True)
    original = first._request

    async def interleave(*args, **kwargs):
        accepted = await google.search(c.store, code, execute=True, run_id="810")
        assert accepted["state"] == "QUEUED"
        return await original(*args, **kwargs)

    monkeypatch.setattr(first, "_request", interleave)
    await first.run_once(now=now)
    assert not c.web and not c.store.get(SEARXNG_SERVICE, "instance")
    assert "QUEUED" in pilot_client.get("/operator/diagnostics/searxng?google=810").text
    await SearxngExpansion(c.store, enabled=True).run_once()
    assert len(c.web) == 1 and parse_qs(c.web[0].content.decode())["engines"] == ["google"]
    assert "COMPLETED" in pilot_client.get("/operator/diagnostics/searxng?google=810").text


async def test_web_queue_survives_other_reports_and_busy_scheduler(work):
    from app.database_advisory_lock import runtime_advisory_lock

    c = work
    with runtime_advisory_lock(c.store, "searxng_worker_lock", "instance"):
        assert (await command.execute_check(c.store, "SEARXNG", "820"))["state"] == "QUEUED"
    for run in range(821, 821 + command.HISTORY_SIZE + 1):
        await command.execute_check(c.store, "LINKS", str(run))
    assert command.read_check(c.store, "SEARXNG", report_id="820")["state"] == "QUEUED"
    await SearxngExpansion(c.store, enabled=True).run_once()
    assert len(c.web) == 1 and command.read_check(c.store, "SEARXNG", report_id="820")["state"] == "COMPLETED"


async def test_distinct_manual_requests_keep_their_places_across_restarts(work, monkeypatch, pilot_client):
    c = work
    now, due = _hold(c)
    _measure(c.store, c.product, c.project, now)
    _fake(c, monkeypatch)
    code = _code(pilot_client)
    first = await google.search(c.store, code, execute=True, run_id="831")
    second = await command.execute_check(c.store, "SEARXNG", "832")
    assert first["state"] == second["state"] == "QUEUED"
    for when in (due, due + SLOT):
        await SearxngExpansion(c.store, enabled=True).run_once(now=when)
    assert len(c.web) == 1 and parse_qs(c.web[0].content.decode())["engines"] == ["google"]
    await SearxngExpansion(c.store, enabled=True).run_once(now=due + PROJECT_GAP)
    assert len(c.web) == 2 and command.read_check(c.store, "SEARXNG", report_id="832")["state"] == "COMPLETED"
    assert not c.store.list_namespace(QUEUE)


async def test_planned_collection_cannot_take_the_last_reserve_place(work, monkeypatch, pilot_client):
    c = work
    now = datetime.now(UTC)
    due = now + timedelta(minutes=110)
    _measure(c.store, c.product, c.project, now)
    _fake(c, monkeypatch)
    c.store.put(SEARXNG_RUN, c.key, {
        "scope": command._context(c.store).scope, "reserve_size": 49,
        "reserve": [{"handle": f"reserved_{i}"} for i in range(49)],
        "release_due": (now + timedelta(hours=6)).isoformat(),
    })
    c.store.put(SEARXNG_SERVICE, "instance", {"engine_waits": {"google": due.isoformat()}})
    code = _code(pilot_client)
    assert (await google.search(c.store, code, execute=True, run_id="840"))["state"] == "QUEUED"
    worker = SearxngExpansion(c.store, enabled=True)
    await worker.run_once(now=now)
    assert not c.web
    await worker.run_once(now=due)
    assert len(c.web) == 1 and parse_qs(c.web[0].content.decode())["engines"] == ["google"]
    assert c.store.get(SEARXNG_RUN, c.key)["reserve_size"] == 49



@pytest.mark.parametrize("mode", ["GOOGLE_SEARCH", "SEARXNG"])
async def test_scheduled_project_lock_allows_queueing_only(work, monkeypatch, pilot_client, mode):
    from app.database_advisory_lock import runtime_advisory_lock
    from app.telegram_search_requests import SEARCH_LOCK

    c = work
    _fake(c, monkeypatch)
    code = _code(pilot_client)
    with runtime_advisory_lock(c.store, SEARCH_LOCK, c.key):
        if mode == "SEARXNG":
            result = await command.execute_check(c.store, mode, "850")
        else:
            result = await google.search(c.store, code, execute=True, run_id="850")
        assert result["state"] == "QUEUED"
        await SearxngExpansion(c.store, enabled=True).run_once()
        assert not c.web
    await SearxngExpansion(c.store, enabled=True).run_once()
    assert len(c.web) == 1 and not c.store.list_namespace(QUEUE)


async def test_inflight_fill_then_release_runs_queued_google_before_next_planned_http(
    work, monkeypatch, pilot_client,
):
    c = work
    now = datetime.now(UTC)
    due = now + PROJECT_GAP
    _measure(c.store, c.product, c.project, now)
    _fake(c, monkeypatch)
    code = _code(pilot_client)
    c.store.put(SEARXNG_RUN, c.key, {
        "scope": command._context(c.store).scope, "reserve_size": 49,
        "reserve": [{"handle": f"reserved_{i}", "surface": "CHANNEL", "observed_at": now.isoformat(),
                     "engine": "bing", "query_kind": "CHANNEL", "language": "en"} for i in range(49)],
        "release_due": due.isoformat(),
    })

    async def scheduled_response(req):
        c.web.append(req)
        result = await google.search(c.store, code, execute=True, run_id="852")
        assert result["state"] == "QUEUED"
        return httpx.Response(200, json={"results": [{"url": "https://t.me/finalitem"}],
                                         "unresponsive_engines": []})

    client = SearxngClient(httpx.MockTransport(scheduled_response))
    first = SearxngExpansion(c.store, enabled=True, client=client)
    await first.run_once(now=now)
    assert len(c.web) == 1 and c.store.get(SEARXNG_RUN, c.key)["reserve_size"] == 50
    assert len(c.store.list_namespace(QUEUE)) == 1
    _measure(c.store, c.product, c.project, due)
    await SearxngExpansion(c.store, enabled=True).run_once(now=due)
    assert len(c.web) == 2 and parse_qs(c.web[-1].content.decode())["engines"] == ["google"]
    assert not c.store.list_namespace(QUEUE)
    assert c.store.get(SEARXNG_RUN, c.key)["reserve_size"] < 50
