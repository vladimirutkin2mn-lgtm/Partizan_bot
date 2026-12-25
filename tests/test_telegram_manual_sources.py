"""Exercise the operator command, quota guards and evidence using only synthetic transports."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs
from uuid import UUID

import httpx
import pytest
import test_telegram_manual_native as native_checks
from test_autonomous_opportunity_refresh import _mandate
from test_product_card_revisions import Provider, seed
from test_telegram_search_requests import bind_search_owner

from app import telegram_manual_sources as manual
from app import telegram_source_check as command
from app import workspace_llm_cost_pilot as pilot
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.config import get_settings
from app.customer_live_opportunities import CUSTOMER_PROJECT_NAMESPACE as PROJECT
from app.customer_live_opportunity_routes import ManualSearchRequest
from app.database_advisory_lock import runtime_advisory_lock
from app.icp_agent import ICPEngine
from app.icp_service import InMemoryICPService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_native_flood_wait import record_research_flood_wait
from app.telegram_research import TelegramResearchConnector
from app.telegram_search_requests import (
    REFRESH_NAMESPACE,
    REQUEST_NAMESPACE,
    SEARCH_LOCK,
    TelegramSearchRequests,
)
from app.telegram_search_sources import SOURCES
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, SearxngExpansion, saved_context
from app.telegram_searxng_client import SearxngClient
from app.telegram_searxng_history import HISTORY
from app.telegram_tgstat_catalog import TGSTAT_CATALOG_RUN_NAMESPACE, TGStatCatalogError
from tools.telegram_source_summary import summary


@pytest.fixture
async def work(monkeypatch):
    store = MemoryRuntimeStateStore()
    _, project, product = await seed(store)
    key = str(product.id)
    owner = bind_search_owner(store, project)
    monkeypatch.setattr(pilot, "_PRODUCT_ID", key)
    monkeypatch.setattr(pilot, "_PROJECT_ID", str(project))
    account = owner["customer_account_id"]
    access_key = f"{account}:{project}"
    store.put("customer_account_project_access", access_key, {
        **store.get("customer_account_project_access", access_key), "account_id": account,
        "project_id": str(project),
    })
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
    return SimpleNamespace(
        requests=TelegramSearchRequests(store), project=project, store=store, key=key, product=product,
        catalog=catalog, transport=transport, web=calls, provider=provider,
        prior=prior, mandate=mandate, owner=owner, registry=adapter._registry,
    )


async def check(c, source, run="123"):
    original = c.requests.view(c.project)
    result = await command.execute_check(c.store, source, run, public=False)
    assert not c.provider.calls
    assert c.store.get(REFRESH_NAMESPACE, c.key) == c.prior
    assert not c.store.get(REQUEST_NAMESPACE, c.key)
    assert c.requests.view(c.project) == original
    assert result == command.read_check(c.store, source, public=False, report_id=run)
    public = command.read_check(c.store, source)
    rendered = summary(json.dumps(public).encode(), source, "false")
    assert all(name not in rendered for name in ("samplecode", "codelead", "CodeCoach", "t.me/", c.key))
    return {r["source"]: r for r in result["reports"]}


@pytest.mark.parametrize("source", SOURCES)
async def test_operator_controls_are_not_workspace_inputs(work, source):
    c = work
    with pytest.raises(ValueError):
        ManualSearchRequest(request_id=UUID(int=1), source=source)
    assert not {"options", "reports", "source"}.intersection(c.requests.view(c.project).model_dump())
    reports = await check(c, source)
    assert list(reports) == [source]
    row = reports[source]
    assert row["status"] in {"COMPLETED", "SKIPPED"}, row
    assert c.catalog.await_count == int(source == "TGSTAT")
    assert len(c.transport.calls) == int(source == "NATIVE")
    assert len(c.web) == int(source == "SEARXNG")
    assert row["attempted"] is (source in {"TGSTAT", "NATIVE", "SEARXNG"})
    if source == "SEARXNG":
        assert (row["checked"], row["found"], row["added"]) == (3, 1, 1)
        assert row["query"] == parse_qs(c.web[0].content.decode())["q"][0]
        assert row["handles"] == ["samplecode"]
        assert row["engine"] == "duckduckgo" and row["http_status"] == 200
        assert row["rejected"] == {"DUPLICATE": 1, "NOT_TELEGRAM": 1}
        assert row["rows"][0] == {"rank": 1, "reason": "RESERVED", "url": "https://t.me/samplecode"}
        state = c.store.get(SEARXNG_RUN, c.key)
        assert state["collection_only"] and not state["measured_at"] and state["reserve_size"] == 1
        assert "last_result" not in state and c.store.get(HISTORY, c.key) is None
    if source == "TGSTAT":
        assert (row["category"], row["surface"], row["found"], row["added"]) == ("tech", "CHANNEL", 1, 1)
        assert row["handles"] == ["codelead"]
        assert not c.store.get(TGSTAT_CATALOG_RUN_NAMESPACE, c.key)["audience_scope"]
    if source == "SIMILAR":
        assert row["reason"] == "SIMILAR_NO_ELIGIBLE_SEED"
    if source == "NATIVE":
        assert row["query"] and row["added"] == 0
    if source == "LINKS":
        assert row["status"] == "COMPLETED" and not row["attempted"]


async def test_all_six_report_errors_skips_and_no_fabricated_zeros(work):
    c = work
    c.catalog.side_effect = TGStatCatalogError("TGSTAT_HTTP_429", retry_after_seconds=120000)
    start = datetime.now(UTC)
    reports = await check(c, "ALL")
    assert set(reports) == set(SOURCES)
    failed = reports["TGSTAT"]
    assert failed["status"] == "FAILED" and failed["reason"] == "TGSTAT_HTTP_429"
    assert failed["attempted"] and "added" not in failed and failed["http_status"] == 429
    assert datetime.fromisoformat(failed["retry_at"]) >= start + timedelta(seconds=120000)
    assert reports["SEARXNG"]["added"] == 1
    assert reports["SIMILAR"]["reason"] == "SIMILAR_NO_ELIGIBLE_SEED"
    assert reports["LINKS"]["status"] == reports["NATIVE"]["status"] == "COMPLETED"
    assert not reports["LINKS"]["attempted"] and len(c.transport.calls) == 1
    assert command.read_check(c.store, "ALL")["state"] == "PARTIAL"
    assert command.read_check(c.store, "TGSTAT")["state"] == "FAILED"
    assert (await command.execute_check(c.store, "TGSTAT", "123"))["state"] == "REPLAYED"
    assert c.catalog.await_count == 1


async def test_flood_shared_limits_and_read_only_history(work):
    c = work
    wait = record_research_flood_wait(c.store, 3600)
    first = await check(c, "LINKS")
    await check(c, "SEARXNG", "124")
    assert command.read_check(c.store, "ALL")["state"] == "NO_DATA"
    third = await check(c, "ALL", "125")
    assert len(c.web) == c.catalog.await_count == 1 and not c.transport.calls
    for source in ("NATIVE", "SIMILAR", "POSTS"):
        assert third[source]["reason"] == "FLOOD_WAIT" and not third[source]["attempted"]
        assert datetime.fromisoformat(third[source]["retry_at"]) == wait
    for source in ("SEARXNG", "LINKS"):
        assert third[source]["reason"] == "COOLDOWN" and not third[source]["attempted"]
    before = deepcopy(c.store._payloads)
    assert command.read_check(c.store, "LINKS", report_id="123", public=False)["reports"] == [first["LINKS"]]
    assert command.read_check(c.store, "LINKS", report_id="125")["state"] == "SKIPPED"
    assert before == c.store._payloads


@pytest.mark.parametrize("change", ["pause", "access", "audience", "removed", "busy", "binding", "inactive"])
async def test_blocked_requests_never_call_providers_or_publish(work, change, monkeypatch):
    c = work
    if change == "pause":
        c.store.put(PROJECT, str(c.project), {**c.owner, "status": "PAUSED"})
    elif change == "access":
        bind_search_owner(c.store, c.project)
    elif change == "audience":
        c.store.delete("icp_generation", c.key)
    elif change == "removed":
        c.store.delete(PROJECT, str(c.project))
    elif change == "busy":
        c.requests.enqueue(c.project, UUID(int=1))
    elif change == "binding":
        monkeypatch.setattr(get_settings(), "workspace_llm_cost_operator_account_id", UUID(int=1))
    elif change == "inactive":
        c.store.put(PROJECT, str(c.project), {**c.owner, "channel_preferences": {"TELEGRAM":"OFF"}})
    before = deepcopy(c.store._payloads)
    assert (await command.execute_check(c.store, "ALL", "126"))["state"] == "BLOCKED"
    assert c.store._payloads == before
    assert not c.catalog.called and not c.web and not c.transport.calls and not c.provider.calls


async def test_shared_lock_duplicate_and_invalid_source_are_safe(work):
    c = work
    with runtime_advisory_lock(c.store, SEARCH_LOCK, c.key):
        result = await command.execute_check(c.store, "ALL", "130")
        assert result["reason"] == "SEARCH_IN_PROGRESS"
    c.store.put(command.RECEIPTS, "130", {"at": datetime.now(UTC).isoformat()})
    assert (await command.execute_check(c.store, "ALL", "130"))["state"] == "REPLAYED"
    for source in (None, "UNKNOWN", "PAID", ""):
        with pytest.raises(ValueError):
            await command.execute_check(c.store, source, "131")
    assert not c.catalog.called and not c.web and not c.transport.calls


async def test_searxng_shared_wait_stale_session_and_full_reserve(work):
    c = work
    service = SearxngExpansion(c.store, enabled=True)
    context = saved_context(c.store, c.key, str(c.project))
    due = datetime.now(UTC) + timedelta(hours=1)
    c.store.put(SEARXNG_SERVICE, "instance", {"next_attempt_at": due.isoformat()})
    assert (await service.collect_manual(context))["status"] == "COOLDOWN"
    c.store.put(SEARXNG_RUN, c.key, {"scope": context.scope, "reserve_size": 50})
    assert (await service.collect_manual(context))["status"] == "RESERVE_FULL"
    bind_search_owner(c.store, c.project)
    assert (await service.collect_manual(context))["status"] == "STALE_SCOPE"
    assert not c.web


async def test_private_results_rechecked_on_read_and_not_sent_to_actions(work):
    c = work
    await check(c, "SEARXNG")
    row = c.store.get(command.JOURNAL, c.key)
    web = row["runs"][0]["reports"][0]
    web.update(query="private text", headers="private data", seed="share", handles=["trialbot"])
    web["rows"][0]["url"] = "https://t.me/+private"
    c.store.put(command.JOURNAL, c.key, row)
    private = json.dumps(command.read_check(c.store, "SEARXNG", public=False))
    assert "private" not in private and "trialbot" not in private
    public = json.dumps(command.read_check(c.store, "SEARXNG"))
    assert all(word not in public for word in ("handles", "query", "seed", "rows", "samplecode"))
    saved = c.store.get("icp_generation", c.key)
    saved["icps"][0]["title"] = "Changed"
    c.store.put("icp_generation", c.key, saved)
    assert command.read_check(c.store, "SEARXNG")["state"] == "NO_DATA"


async def test_pause_mid_batch_keeps_incurred_interval_and_stops_remaining_sources(work, monkeypatch):
    c = work

    async def pause(*args, **kwargs):
        c.store.put(PROJECT, str(c.project), {**c.owner, "status": "PAUSED"})
        return {"status": "COMPLETED", "reason": "POSTS_CHECKED", "attempted": True}

    monkeypatch.setattr(manual, "run_posts", pause)
    assert (await command.execute_check(c.store, "ALL", "124"))["state"] == "BLOCKED"
    assert not c.web and not c.catalog.called and not c.transport.calls
    saved = command.read_check(c.store, "ALL")
    assert saved["state"] == "BLOCKED" and saved["reason"] == "PAUSED"
    assert [r["source"] for r in saved["reports"]] == ["POSTS"]
    c.store.put(PROJECT, str(c.project), c.owner)
    assert (await check(c, "POSTS", "125"))["POSTS"]["reason"] == "COOLDOWN"


async def test_all_with_valid_seed_cannot_spend_the_same_telegram_slot_twice(work, monkeypatch):
    c = work
    monkeypatch.setattr(native_checks, "NOW", datetime.now(UTC) - timedelta(hours=2))
    native_checks.seed(c)
    reports = await check(c, "ALL")
    assert reports["SIMILAR"]["attempted"] and reports["SIMILAR"]["status"] == "COMPLETED"
    assert reports["NATIVE"]["reason"] == "COOLDOWN" and not reports["NATIVE"]["attempted"]
    assert c.transport.calls == [(17, "reader_seed17")]


def cli_args():
    return ["--expected-release", "d" * 40, "--target", "femdom", "--source", "ALL", "--public"]


@pytest.mark.parametrize("value", ["app_env", "runtime_storage", "partizan_release_sha"])
def test_cli_denies_nonproduction_and_mismatched_release(monkeypatch, value):
    config = dict(app_env="production", runtime_storage="database", partizan_release_sha="d" * 40)
    config[value] = "wrong"
    monkeypatch.setattr(command, "get_settings", lambda: SimpleNamespace(**config))
    monkeypatch.setattr(command, "get_runtime_store", lambda: pytest.fail("must fail before store access"))
    assert command.main(cli_args()) == 2


def test_cli_defaults_to_read_only_and_explicit_run_requires_id(work, monkeypatch, capsys):
    for key, value in (("app_env", "production"), ("runtime_storage", "database"),
                       ("partizan_release_sha", "d" * 40)):
        monkeypatch.setattr(get_settings(), key, value)
    monkeypatch.setattr(command, "get_runtime_store", lambda: work.store)
    before = deepcopy(work.store._payloads)
    assert command.main(cli_args() + ["--request-id", "130"]) == 0
    assert "NO_DATA" in summary(capsys.readouterr().out.encode(), "ALL", "false")
    assert work.store._payloads == before
    with pytest.raises(SystemExit):
        command.main(cli_args() + ["--execute"])
    assert command.main(cli_args() + ["--execute", "--request-id", "131"]) == 0
    assert "SEARXNG" in summary(capsys.readouterr().out.encode(), "ALL", "true")
    assert len(work.web) == 1
    assert command.main(cli_args() + ["--execute", "--request-id", "131"]) == 0
    assert "REPLAYED" in summary(capsys.readouterr().out.encode(), "ALL", "true")
    assert len(work.web) == 1
