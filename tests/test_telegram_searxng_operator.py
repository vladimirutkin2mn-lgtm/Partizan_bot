"""Exercise the real pilot path from a synthetic SearXNG response to private review."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from test_telegram_manual_sources import work as work
from test_telegram_searxng import _measure

from app import telegram_searxng_report as report
from app import telegram_source_check as command
from app import workspace_llm_cost_pilot as pilot
from app.config import get_settings
from app.customer_account import CUSTOMER_ACCOUNT_SESSION_COOKIE, CustomerAccountService
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE as PROJECT
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.main import app
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, SearxngExpansion
from app.telegram_searxng_client import SearxngClient
from app.telegram_searxng_history import ATTEMPTS, HISTORY, WINDOW
from app.telegram_searxng_operator import PAGES, read_attempts
from tools.telegram_source_summary import summary

PATH = "/operator/diagnostics/searxng"


def _page(c, monkeypatch, hits, *, errors=None):
    def respond(request):
        c.web.append(request)
        return httpx.Response(200, json={
            "results": hits, "unresponsive_engines": errors or [], "query": "wrong echo",
        })

    fake = SearxngClient(httpx.MockTransport(respond))
    monkeypatch.setattr("app.telegram_searxng.SearxngClient", lambda: fake)


@pytest.fixture
def pilot_client(work, monkeypatch):
    c = work
    owner = UUID(c.owner["customer_account_id"])
    monkeypatch.setattr(get_settings(), "workspace_llm_cost_operator_account_id", owner)
    monkeypatch.setattr(get_settings(), "workspace_llm_cost_project_id", c.project)
    monkeypatch.setattr(report, "get_runtime_store", lambda: c.store)
    token = CustomerAccountService(c.store)._create_session(owner)
    client = TestClient(app)
    client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, token)
    return client


@pytest.mark.parametrize("mode", ["manual", "scheduled"])
async def test_ten_external_results_are_reviewable_without_repeating_the_query(
    work, monkeypatch, pilot_client, mode,
):
    c = work
    _page(c, monkeypatch, [
        {"title": f"<em>Книга</em> {n}", "url": f"https://example.org/books/{n}?token=hidden#hidden",
         "content": f"Аннотация {n} https://t.me/+hidden", "extra": "hidden"}
        for n in range(1, 11)
    ])
    if mode == "manual":
        result = await command.execute_check(c.store, "SEARXNG", "501")
        assert "NOT_TELEGRAM 10" in summary(json.dumps(result).encode(), "SEARXNG", "true")
        assert result == command.read_check(c.store, "SEARXNG", report_id="501")
        assert c.store.get(HISTORY, c.key) is None
        assert "last_result" not in c.store.get(SEARXNG_RUN, c.key)
        assert (await command.execute_check(c.store, "SEARXNG", "502"))["state"] == "SKIPPED"
        assert pilot_client.get(PATH + "?run_id=502").status_code == 404
    else:
        _measure(c.store, c.product, c.project, datetime.now(UTC))
        result = await SearxngExpansion(c.store, enabled=True).run_once()
        assert result["status"] == "NO_PUBLIC_LINKS"
        assert c.store.get(command.JOURNAL, c.key) is None
        assert c.store.get(HISTORY, c.key)["attempts"][0]["result_count"] == 10
    assert "hidden" not in str(c.store.get(PAGES, c.key))
    for value in [result, c.store.get(SEARXNG_RUN, c.key), c.store.get(SEARXNG_SERVICE, "instance"),
                  c.store.get(HISTORY, c.key), c.store.get(command.JOURNAL, c.key),
                  CustomerTelegramDiscoveryService(c.store).for_project(c.project).model_dump()]:
        assert "Аннотация" not in str(value) and "example.org/books" not in str(value)
    before = deepcopy(c.store._payloads)
    attempt, = read_attempts(c.store)
    assert attempt["mode"] == mode and attempt["query"] == parse_qs(c.web[0].content.decode())["q"][0]
    assert attempt["result_count"] == 10 and attempt["found_count"] == attempt["reserved_count"] == 0
    assert attempt["results"] == [
        {"rank": n, "url": f"https://example.org/books/{n}", "title": f"Книга {n}",
         "snippet": f"Аннотация {n} [REDACTED]", "snippet_check": "NONE", "redirect_hint": False,
         "decisions": [{"reason": "NOT_TELEGRAM"}]}
        for n in range(1, 11)
    ]
    if mode == "manual":
        saved = command.read_check(c.store, "SEARXNG", public=False, report_id="501")
        assert saved["reports"][0]["results"] == attempt["results"]
        assert pilot_client.get(PATH + "?run_id=501").status_code == 200
    text = pilot_client.get(PATH + "?mode=" + mode).text
    assert text.count("NOT_TELEGRAM") == 10 and text.count("Аннотация") == 10
    assert "wrong echo" not in text and "hidden" not in text and attempt["query"] in text
    assert len(c.web) == 1 and not c.catalog.called and not c.provider.calls and not c.transport.calls
    assert c.store._payloads == before


async def test_web_hit_groups_multiple_final_decisions_under_original_page(work, monkeypatch):
    c = work
    c.store.put(SEARXNG_RUN, c.key, {
        "scope": command._context(c.store).scope, "rotation": {"step": 4}, "reserve_size": 0,
    })
    _page(c, monkeypatch, [
        {"url": "https://forum.test/books", "title": "One", "content":
            "See https://t.me/BookOne https://t.me/+hidden https://t.me/BookTwo"},
        {"url": "https://t.me/BookOne", "title": "Two"}, {"url": "https://t.me/BookBot", "title": "hidden"},
    ])
    await command.execute_check(c.store, "ALL", "100")
    entry, = read_attempts(c.store)
    assert entry["query_kind"] == "WEB" and entry["run_id"] == "100"
    assert entry["found_count"] == entry["reserved_count"] == 2
    one, two, three = entry["results"]
    assert one["url"] == "https://forum.test/books"
    assert one["decisions"] == [
        {"reason": "DUPLICATE", "url": "https://t.me/bookone"}, {"reason": "PRIVATE"},
        {"reason": "RESERVED", "url": "https://t.me/booktwo"},
    ]
    assert two["url"] == "https://t.me/bookone" and two["decisions"][0]["reason"] == "RESERVED"
    assert three == {"rank": 3, "decisions": [{"reason": "BOT"}]}
    assert "hidden" not in str(c.store.get(PAGES, c.key))


@pytest.mark.parametrize("error", [True, False])
async def test_empty_and_engine_failure_are_distinct_and_do_not_copy_hits(work, monkeypatch, error):
    c = work
    _page(c, monkeypatch, [{"url": "https://forum.test/error"}] if error else [],
          errors=[["duckduckgo", "CAPTCHA secret"]] if error else [])
    await command.execute_check(c.store, "SEARXNG", "101")
    entry, = read_attempts(c.store)
    assert entry["query"] and "secret" not in str(entry)
    if error:
        assert entry["detail"] == "CAPTCHA" and "result_count" not in entry and "results" not in entry
    else:
        assert entry["result_count"] == 0 and entry["results"] == []


async def test_scope_access_and_content_revalidated_before_display(work, pilot_client, monkeypatch):
    c = work
    assert pilot_client.get(PATH).status_code == 404
    await command.execute_check(c.store, "SEARXNG", "501")
    saved = c.store.get(PAGES, c.key)
    row = saved["attempts"][0]
    row.update(query="hidden", payload="hidden")
    row["previews"][0].update(url="https://t.me/+hidden", title="hidden")
    row["previews"][2].update(url="https://forum.test/news?token=hidden", content="hidden", title="@hidden")
    c.store.put(PAGES, c.key, saved)
    assert "hidden" not in str(read_attempts(c.store))
    assert "hidden" not in pilot_client.get(PATH).text
    for key in ("scope", "project_id", "product_id"):
        c.store.put(PAGES, c.key, {**saved, key: "foreign"})
        assert not read_attempts(c.store)
    c.store.put(PAGES, c.key, saved)
    assert not read_attempts(c.store, owner=uuid4())
    assert pilot_client.get(PATH).status_code == 200
    other = str(uuid4())
    c.store.put(PROJECT, other, {"id": other, "product_id": c.key})
    assert pilot_client.get(PATH).status_code == 404
    c.store.delete(PROJECT, other)
    for field in ({"archived_at": "yesterday"}, {"customer_account_id": other}, {"deleted_at": "now"}):
        c.store.put(PROJECT, str(c.project), {**c.owner, **field})
        assert not read_attempts(c.store)
    c.store.put(PROJECT, str(c.project), c.owner)
    monkeypatch.setattr(pilot, "_PRODUCT_ID", other)
    assert not read_attempts(c.store)


async def test_other_products_do_not_collect_operator_pages(work, monkeypatch):
    c = work
    _measure(c.store, c.product, c.project, datetime.now(UTC))
    monkeypatch.setattr(pilot, "_PRODUCT_ID", str(uuid4()))
    result = await SearxngExpansion(c.store, enabled=True).run_once()
    assert result["status"] == "RESERVED" and not c.store.get(PAGES, c.key)


async def test_journal_is_bounded_and_expires_without_new_search(work):
    c = work
    await command.execute_check(c.store, "SEARXNG", "501")
    saved = c.store.get(PAGES, c.key)
    entry, = saved["attempts"]
    c.store.put(PAGES, c.key, {**saved, "attempts": [entry] * (ATTEMPTS + 1)})
    assert len(read_attempts(c.store)) == ATTEMPTS
    entry["started_at"] = (datetime.now(UTC) - WINDOW - timedelta(seconds=1)).isoformat()
    assert not read_attempts(c.store) and len(c.web) == 1


@pytest.mark.parametrize("case", ["ok", "expired", "timeout", "refused", "conflict", "revoked", "offline"])
async def test_operator_evidence_respects_live_web_receipts(work, monkeypatch, case):
    """Exercise both journals, shared reservation and real A/B accounting on a synthetic HTTP turn."""
    from app import telegram_search_ab as ab
    from app.telegram_search_experiment import Plan, Requests
    from app.telegram_search_requests import REFRESH_NAMESPACE

    c = work
    project = str(c.project)
    now = datetime.now(UTC)
    monkeypatch.setattr(ab, "_pilot_binding", lambda *_: "e" * 64)
    plan = Plan(
        scope="e" * 64, objective="NEW_COMMUNITIES", seed=0, start=now, pairs=1, minutes=360,
        caps=Requests(native=0, similar=0, tgstat=0, paid=0, web=2),
        budget_usd_cents=0, attribution_minutes=0,
    )
    trial = ab._Trial(release="a" * 40, inventory="b" * 64, plan=plan)
    c.store.put(ab.CONTROL, project, ab._pack(trial))
    tag = ab.tag(ab.current(c.store, c.key, project, now))
    _measure(c.store, c.product, c.project, now)
    run = c.store.get(REFRESH_NAMESPACE, c.key)
    c.store.put(REFRESH_NAMESPACE, c.key, {**run, "telegram_ab_window": tag})
    get = c.store.get

    def without_pages(namespace, key):
        if namespace == PAGES:
            raise RuntimeError("no private history")
        return get(namespace, key)

    def respond(request):
        c.web.append(request)
        if case == "expired":
            monkeypatch.setattr(ab, "_pilot_binding", lambda *_: None)
        if case == "timeout":
            raise httpx.ReadTimeout("indeterminate")
        if case == "refused":
            return httpx.Response(429)
        if case == "conflict":
            monkeypatch.setattr(c.store, "replace_snapshots", lambda _: False)
        if case == "revoked":
            access_key = f'{c.owner["customer_account_id"]}:{project}'
            c.store.delete("customer_account_project_access", access_key)
        if case == "offline":
            monkeypatch.setattr(c.store, "get", without_pages)
        return httpx.Response(200, json={"unresponsive_engines": [], "results": [
            {"url": "https://t.me/BookOne", "title": "Книги"},
            {"url": "https://www.bing.com/ck/a?u=hidden", "content": "См. https://t.me/BookTwo"},
        ]})

    client = SearxngClient(httpx.MockTransport(respond))
    await SearxngExpansion(c.store, client=client, enabled=True).run_once(now=now)
    saved = get(ab.CONTROL, project)
    counts = saved["counts"][tag]
    confirmed = case in ("ok", "refused", "revoked", "offline")
    committed = case not in ("expired", "conflict")
    assert len(c.web) == 1 and counts["reserved"] == {"web": 1}
    assert counts["confirmed"] == ({"web": 1} if confirmed else {})
    assert saved["pending"] == ({} if confirmed else {"web": tag})
    assert bool(get(HISTORY, c.key)) == committed
    assert bool(get(PAGES, c.key)) == (case in ("ok", "refused", "timeout"))
    assert get(SEARXNG_RUN, c.key)["reserve_size"] == int(case in ("ok", "revoked", "offline"))
    if case == "ok":
        item = read_attempts(c.store)[0]["results"][1]
        assert item["snippet_check"] == "PUBLIC_LINK" and item["redirect_hint"] is True
        assert item["decisions"] == [{"reason": "NOT_TELEGRAM"}]
        assert "BookTwo" not in str(item) and "hidden" not in str(item)
        assert "snippet_check" not in str(get(HISTORY, c.key))


async def test_corrupt_private_timestamp_does_not_block_a_new_turn(work):
    c = work
    ctx = command._context(c.store)
    c.store.put(PAGES, c.key, {
        "scope": ctx.scope, "product_id": c.key, "project_id": str(c.project),
        "attempts": [{"started_at": "0001-01-01T00:00:00+10:00"}],
    })
    _measure(c.store, c.product, c.project, datetime.now(UTC))
    result = await SearxngExpansion(c.store, enabled=True).run_once()
    assert result["status"] == "RESERVED" and len(c.web) == 1
    assert len(c.store.get(PAGES, c.key)["attempts"]) == 1
    assert read_attempts(c.store)[0]["result_count"] == 3


async def test_private_report_counts_only_checked_site_descriptions(work, monkeypatch, pilot_client):
    c = work
    _page(c, monkeypatch, [
        {"url": "https://www.bing.com/ck/a?u=hidden", "content": "See https://t.me/BookOne"},
        {"url": "https://example.org/2", "content": "See https://t.me/+hidden"},
        {"url": "https://example.org/3"},
        {"url": "https://example.org/4", "content": "x" * 2049},
    ])
    public = await command.execute_check(c.store, "SEARXNG", "501")
    text = pilot_client.get(PATH).text
    assert "Внешних позиций в разборе · 4. Описаний проверено · 2. С публичной ссылкой · 1." in text
    assert "нет описания" in text and "длиннее лимита" in text
    assert "Возможна переадресация" in text and "Ссылки в описании не отбираются" in text
    assert not any(s in text for s in ("hidden", "BookOne"))
    assert not any(s in str(public) for s in ("snippet_check", "redirect_hint", "example.org"))
    assert not c.store.get(SEARXNG_RUN, c.key)["reserve_size"]
    saved = c.store.get(PAGES, c.key)
    for hit in saved["attempts"][0]["previews"]:
        hit.update(snippet_check="hidden", redirect_hint="hidden")
    c.store.put(PAGES, c.key, saved)
    text = pilot_client.get(PATH).text
    assert "Описаний проверено · 0. С публичной ссылкой · —." in text
    assert "hidden" not in text and "Возможна переадресация" not in text
    assert len(c.web) == 1
