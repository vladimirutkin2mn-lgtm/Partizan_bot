"""Exercise the real queue, source guards and reports using only synthetic transports."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
import test_telegram_manual_native as native_checks
from test_autonomous_opportunity_refresh import _mandate
from test_product_card_revisions import Provider, seed
from test_telegram_search_requests import SCHEDULED, bind_search_owner

from app import telegram_manual_sources as manual
from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.config import get_settings
from app.customer_live_opportunities import CUSTOMER_PROJECT_NAMESPACE as PROJECT
from app.icp_agent import ICPEngine
from app.icp_service import InMemoryICPService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_native_flood_wait import record_research_flood_wait
from app.telegram_research import TelegramResearchConnector
from app.telegram_search_requests import REFRESH_NAMESPACE, REQUEST_NAMESPACE, TelegramSearchRequests
from app.telegram_search_sources import SOURCES
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, SearxngExpansion, saved_context
from app.telegram_searxng_client import SearxngClient
from app.telegram_tgstat_catalog import TGSTAT_CATALOG_RUN_NAMESPACE, TGStatCatalogError


@pytest.fixture
async def work(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, project, product = await seed(store)
    key = str(product.id)
    owner = bind_search_owner(store, project)
    owner.update(channel_preferences={"TELEGRAM": "AUTO"}, launch_unlocked=True)
    store.put(PROJECT, str(project), owner)
    mandate = _mandate().model_copy(update={"product_id": product.id})
    store.put("growth_mandate", key, mandate.model_dump(mode="json"))
    provider = Provider(ICPEngine(None)._fallback_generation(product.model_dump(mode="json")))
    monkeypatch.setattr("app.icp_service.get_llm_provider", lambda: provider)
    await InMemoryICPService(store).generate(product)
    provider.calls.clear()
    now = datetime.now(UTC)
    prior = {"product_id": key, "status": "REFRESHED", "last_success_at": now.isoformat(),
             "next_attempt_at": (now + timedelta(hours=3)).isoformat(),
             "next_attempt_reason": "NORMAL_DISCOVERY_INTERVAL"}
    store.put(REFRESH_NAMESPACE, key, prior)

    calls = []
    def page(request):
        calls.append(request)
        return httpx.Response(200, json={"results": [
            {"url": "https://t.me/samplecode"}, {"url": "https://t.me/samplecode/4"},
            {"url": "https://other.test/sample"},
        ], "unresponsive_engines": []})

    catalog = AsyncMock(return_value=[{"username": "codelead", "title": "Code group", "type": "channel"}])
    monkeypatch.setattr("app.telegram_tgstat_catalog.TGStatPublicCatalog.fetch", catalog)
    fake = SearxngClient(httpx.MockTransport(page))
    monkeypatch.setattr("app.telegram_searxng.SearxngClient", lambda: fake)
    monkeypatch.setattr(get_settings(), "telegram_searxng_enabled", True)
    monkeypatch.setattr(get_settings(), "telegram_catalog_discovery_enabled", True)
    transport = native_checks.Transport()
    connector = TelegramResearchConnector(transport)
    monkeypatch.setattr("app.telegram_manual_native.get_telegram_research_connector", lambda: connector)
    adapter = CommunityFirstTelegramDiscoveryAdapter(store=store, research_connector=connector)
    monkeypatch.setattr(manual, "CommunityFirstTelegramDiscoveryAdapter", lambda **kw: adapter)
    discovery = AsyncMock()
    service = AutonomousOpportunityRefreshService(store=store, audience_service=SimpleNamespace(
        discover=discovery,
    ))
    monkeypatch.setattr(service, "_search_segments", AsyncMock(side_effect=AssertionError("full refresh")))
    return SimpleNamespace(
        requests=TelegramSearchRequests(store), project=project, store=store, key=key, product=product,
        catalog=catalog, transport=transport, service=service, web=calls,
        discover=discovery, provider=provider,
        prior=prior, mandate=mandate, owner=owner, registry=adapter._registry,
    )


def options(view):
    return {entry.source: entry for entry in view.options}


async def check(c, mode):
    rid = uuid4()
    queued = c.requests.enqueue(c.project, rid, source=mode)
    assert queued.state == "QUEUED" and queued.source == mode, queued
    assert not any(o.can_request for o in queued.options)
    assert c.requests.enqueue(c.project, uuid4(), source="ALL") == queued
    assert c.requests.enqueue(c.project, rid, source=mode) == queued
    before = deepcopy(c.store._payloads)
    assert c.requests.view(c.project) == queued
    assert c.store._payloads == before
    (row,) = await c.service.run_once(**SCHEDULED)
    assert row["status"] == "MANUAL_SOURCES" and row["source"] == mode
    assert not c.discover.called and not c.service._search_segments.called and not c.provider.calls
    assert c.store.get(REFRESH_NAMESPACE, c.key) == c.prior
    return c.requests.view(c.project)


@pytest.mark.parametrize("source", SOURCES)
async def test_exactly_one_source_and_no_ordinary_pass_even_when_timer_fires(work, source):
    c = work
    c.prior["next_attempt_at"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    c.store.put(REFRESH_NAMESPACE, c.key, c.prior)
    view = await check(c, source)
    assert view.state == "COMPLETED", view.reports
    (report,) = view.reports
    assert report.source == source
    assert c.catalog.await_count == int(source == "TGSTAT")
    assert len(c.transport.calls) == int(source == "NATIVE")
    assert len(c.web) == int(source == "SEARXNG")
    assert report.attempted is (source in {"TGSTAT", "NATIVE", "SEARXNG"})
    if source == "SEARXNG":
        assert (report.checked, report.found, report.added) == (3, 1, 1)
        assert report.query == parse_qs(c.web[0].content.decode())["q"][0]
        assert report.engine == "duckduckgo"
        state = c.store.get(SEARXNG_RUN, c.key)
        assert state["collection_only"] and not state["measured_at"] and state["reserve_size"] == 1
        assert not options(view)[source].can_request
    if source == "TGSTAT":
        assert (report.category, report.surface, report.found, report.added) == ("tech", "CHANNEL", 1, 1)
        assert not c.store.get(TGSTAT_CATALOG_RUN_NAMESPACE, c.key)["audience_scope"]
    if source == "SIMILAR":
        assert report.reason == "SIMILAR_NO_ELIGIBLE_SEED"
    if source == "NATIVE":
        assert report.query and report.added == 0
        assert not options(view)["SIMILAR"].can_request
    if source == "LINKS":
        assert report.status == "COMPLETED" and not report.attempted
        assert options(view)["TGSTAT"].can_request and not options(view)[source].can_request


async def test_all_six_report_individually_and_share_live_limits(work):
    c = work
    c.catalog.side_effect = TGStatCatalogError("TGSTAT_HTTP_429", retry_after_seconds=120000)
    start = datetime.now(UTC)
    view = await check(c, "ALL")
    reports = {r.source: r for r in view.reports}
    assert set(reports) == set(SOURCES)
    assert reports["TGSTAT"].status == "FAILED" and reports["TGSTAT"].reason == "TGSTAT_HTTP_429"
    assert reports["TGSTAT"].attempted and reports["TGSTAT"].added is None
    assert reports["TGSTAT"].retry_at >= start + timedelta(seconds=120000)
    assert reports["SEARXNG"].added == 1
    assert reports["SIMILAR"].reason == "SIMILAR_NO_ELIGIBLE_SEED"
    assert reports["LINKS"].status == reports["NATIVE"].status == "COMPLETED"
    assert not reports["LINKS"].attempted and len(c.transport.calls) == 1
    assert not options(view)["SIMILAR"].can_request
    assert not options(view)["SEARXNG"].can_request
    assert view.can_request
    assert c.requests.enqueue(c.project, uuid4(), source="TGSTAT") == view
    # Even after switching to another mode, the accepted UUID can never enqueue a new job.
    assert c.requests.enqueue(c.project, view.request_id, source="POSTS") == view


async def test_flood_and_retry_do_not_block_local_or_web_checks_and_switches_preserve_limits(work):
    c = work
    wait = record_research_flood_wait(c.store, 3600)
    view = c.requests.view(c.project)
    assert not view.can_request
    for source in ("NATIVE", "SIMILAR", "POSTS"):
        assert options(view)[source].retry_at == wait
        assert c.requests.enqueue(c.project, uuid4(), source=source) == view
    first = await check(c, "LINKS")
    assert not options(first)["LINKS"].can_request
    second = await check(c, "SEARXNG")
    assert options(second)["LINKS"] == options(first)["LINKS"]
    assert [r.source for r in second.reports] == ["SEARXNG", "LINKS"]
    third = await check(c, "ALL")
    assert len(c.web) == c.catalog.await_count == 1 and not c.transport.calls
    by_source = {r.source: r for r in third.reports}
    assert by_source["SEARXNG"].reason == "COOLDOWN" and not by_source["SEARXNG"].attempted
    assert by_source["NATIVE"].reason == "FLOOD_WAIT" and not by_source["NATIVE"].attempted


@pytest.mark.parametrize("change", ["pause", "owner", "audience", "unknown", "interrupted"])
async def test_changed_or_interrupted_request_never_falls_back_to_an_ordinary_pass(work, change):
    c = work
    assert c.requests.enqueue(c.project, uuid4(), source="ALL").state == "QUEUED"
    if change == "pause":
        c.store.put(PROJECT, str(c.project), {**c.owner, "status": "PAUSED"})
    elif change == "owner":
        bind_search_owner(c.store, c.project)
    elif change == "audience":
        saved = c.store.get("icp_generation", c.key)
        saved["icps"][0]["title"] = "Changed"
        c.store.put("icp_generation", c.key, saved)
    else:
        row = c.store.get(REQUEST_NAMESPACE, c.key)
        row.update({"source": "UNKNOWN"} if change == "unknown" else {"state": "RUNNING"})
        c.store.put(REQUEST_NAMESPACE, c.key, row)
    await c.service.run_once(**SCHEDULED)
    saved = c.store.get(REQUEST_NAMESPACE, c.key)
    assert saved["state"] == ("FAILED" if change == "interrupted" else "CANCELLED")
    assert not c.catalog.called and not c.web and not c.transport.calls
    assert not c.service._search_segments.called


async def test_searxng_shared_wait_stale_session_and_full_reserve(work):
    c = work
    service = SearxngExpansion(c.store, enabled=True)
    context = saved_context(c.store, c.key, str(c.project))
    due = datetime.now(UTC) + timedelta(hours=1)
    c.store.put(SEARXNG_SERVICE, "instance", {"next_attempt_at": due.isoformat()})
    assert options(c.requests.view(c.project))["SEARXNG"].retry_at == due
    assert (await service.collect_manual(context))["status"] == "COOLDOWN"
    c.store.put(SEARXNG_RUN, c.key, {"scope": context.scope, "reserve_size": 50})
    assert (await service.collect_manual(context))["status"] == "RESERVE_FULL"
    bind_search_owner(c.store, c.project)
    assert (await service.collect_manual(context))["status"] == "STALE_SCOPE"
    assert not c.web


async def test_saved_evidence_scoped_and_sanitized(work):
    c = work
    view = await check(c, "SEARXNG")
    row = c.store.get(REQUEST_NAMESPACE, c.key)
    row["source_reports"]["SEARXNG"].update(query="private text", headers="private data")
    c.store.put(REQUEST_NAMESPACE, c.key, row)
    assert c.requests.view(c.project) == view
    bind_search_owner(c.store, c.project)
    assert not c.requests.view(c.project).reports
    assert not (await check(c, "LINKS")).reports[0].query
    assert [r.source for r in c.requests.view(c.project).reports] == ["LINKS"]


async def test_pause_mid_batch_keeps_incurred_interval_and_stops_remaining_sources(work, monkeypatch):
    c = work

    async def pause(*args, **kwargs):
        c.store.put(PROJECT, str(c.project), {**c.owner, "status": "PAUSED"})
        return {"status": "COMPLETED", "reason": "POSTS_CHECKED", "attempted": True}

    monkeypatch.setattr(manual, "run_posts", pause)
    c.requests.enqueue(c.project, uuid4(), source="ALL")
    await c.service.run_once(**SCHEDULED)
    assert not c.web and not c.catalog.called and not c.transport.calls
    assert not c.requests.view(c.project).reports
    c.store.put(PROJECT, str(c.project), c.owner)
    view = c.requests.view(c.project)
    assert view.state == "CANCELLED" and not options(view)["POSTS"].can_request
    assert len(view.reports) == 1


async def test_second_request_yields_to_overdue_schedule_and_remains_scoped(work):
    c = work
    await check(c, "LINKS")
    queued = c.requests.enqueue(c.project, uuid4(), source="POSTS")
    row = c.store.get(REQUEST_NAMESPACE, c.key)
    assert row["binding"]["source"] == "POSTS"
    assert queued.state == "QUEUED" and not c.requests.claim(c.mandate, datetime.now(UTC), scheduled_due=True)
    assert c.requests.view(c.project) == queued
    c.store.put(REFRESH_NAMESPACE, c.key, {**c.prior, "attempted_at": datetime.now(UTC).isoformat()})
    assert c.requests.claim(c.mandate, datetime.now(UTC), scheduled_due=True)["source"] == "POSTS"


async def test_malformed_or_downgraded_worker_binding_cannot_start_full_search(work):
    c = work
    c.requests.enqueue(c.project, uuid4(), source="TGSTAT")
    row = c.store.get(REQUEST_NAMESPACE, c.key)
    assert row["binding"] != c.requests._scope(c.project, datetime.now(UTC)).binding
    row.pop("source")
    c.store.put(REQUEST_NAMESPACE, c.key, row)
    await c.service.run_once(**SCHEDULED)
    assert c.store.get(REQUEST_NAMESPACE, c.key)["state"] == "CANCELLED"
    assert not c.service._search_segments.called and not c.catalog.called


async def test_all_with_valid_seed_cannot_spend_the_same_telegram_slot_twice(work, monkeypatch):
    c = work
    monkeypatch.setattr(native_checks, "NOW", datetime.now(UTC) - timedelta(hours=2))
    native_checks.seed(c)
    view = await check(c, "ALL")
    reports = {r.source: r for r in view.reports}
    assert reports["SIMILAR"].attempted and reports["SIMILAR"].status == "COMPLETED"
    assert reports["NATIVE"].reason == "COOLDOWN" and not reports["NATIVE"].attempted
    assert c.transport.calls == [(17, "reader_seed17")]


async def test_ordinary_and_isolated_requests_preserve_each_others_limits_and_reports(work):
    c = work
    c.requests.enqueue(c.project, uuid4())
    row = c.requests.claim(c.mandate, datetime.now(UTC))
    c.requests.finish(c.key, row, "COMPLETED", datetime.now(UTC))
    legacy = c.requests.view(c.project)
    assert not legacy.can_request and options(legacy)["LINKS"].can_request
    result = await check(c, "LINKS")
    assert legacy.retry_at == result.retry_at and not result.can_request
    assert not options(result)["LINKS"].can_request
    c.store.put(REQUEST_NAMESPACE, c.key, {**c.store.get(REQUEST_NAMESPACE, c.key), "retry_at": None})
    ordinary = c.requests.enqueue(c.project, uuid4())
    assert ordinary.source is None and ordinary.reports == result.reports
    assert ordinary.state == "QUEUED"
