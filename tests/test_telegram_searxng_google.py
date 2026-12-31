"""Standalone Google uses the current approved phrase, never a historical Bing row."""

import asyncio
import json
import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from test_telegram_manual_sources import PROJECT, cli_args
from test_telegram_manual_sources import work as work
from test_telegram_searxng_comparison import _elapsed as _elapsed_bing
from test_telegram_searxng_comparison import baseline as baseline
from test_telegram_searxng_operator import PATH
from test_telegram_searxng_operator import pilot_client as pilot_client

from app import telegram_searxng_comparison as probe
from app import telegram_source_check as command
from app.config import get_settings
from app.database_advisory_lock import runtime_advisory_lock
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, scheduled_searxng
from app.telegram_searxng_client import SearxngClient, _extract, clean_google_trace
from app.telegram_searxng_google import GOOGLE_PAGES, search
from app.telegram_searxng_operator import PAGES, RECEIPTS, read_attempts
from tools.telegram_source_summary import summary

QUERY = 'site:t.me/s/ "CodeCoach"'


def _list(client):
    response = client.get(PATH + "?google=queries")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    return response.text


def _code(client):
    matched = re.findall(r'en · site:t.me/s/ "CodeCoach" · ([a-f0-9]{24})$', _list(client), re.M)
    assert len(matched) == 1
    return matched[0]


def test_private_queries_without_prior_search(work, pilot_client):
    code = _code(pilot_client)
    assert _code(pilot_client) == code
    assert not work.web and work.store.get(PAGES, work.key) is None
    assert work.store.get(SEARXNG_RUN, work.key) is None
    assert work.store.get(SEARXNG_SERVICE, "instance") is None
    assert not work.store.list_namespace(RECEIPTS)
    for param in ("queries&offset=0", "queries&google=12", "0", "foo", "1&mode=manual"):
        assert pilot_client.get(PATH + "?google=" + param).status_code == 400
    assert pilot_client.get(PATH + "?google=12").status_code == 404
    pilot_client.cookies.clear()
    assert pilot_client.get(PATH + "?google=queries").status_code == 401


def _elapsed(c):
    past = (datetime.now(UTC) - timedelta(hours=4)).isoformat()
    prior = c.store.get(SEARXNG_RUN, c.key)
    c.store.put(SEARXNG_RUN, c.key, {**prior, "next_attempt_at": past})
    c.store.put(SEARXNG_SERVICE, "instance", {"history": [{"at": past, "engine": "google"}]})


def _fake(c, monkeypatch, mode="ok"):
    def reply(req):
        c.web.append(req)
        if mode == "timeout":
            raise httpx.ReadTimeout("secret")
        if mode == "changed":
            c.store.put(PROJECT, str(c.project), {**c.owner, "status": "PAUSED"})
        rows = [{"engine": "google", "url": url, "title": "Books"} for url in (
            "https://t.me/s/bookshelf/17?secret", "https://t.me/bookshelf",
            "https://other.example/book?secret", "https://t.me/+secret",
        )]
        errors = [["google", mode]] if mode in ("CAPTCHA", "Timeout") else []
        return httpx.Response(200, json={
            "query": parse_qs(req.content.decode())["q"][0], "unresponsive_engines": errors,
            "results": [] if mode == "empty" else rows,
            "google_trace": {"request_q": "SAME", "lr_present": mode == "lr", "http_status": 200,
                             "parsed_count": len(rows), "hl": "en", "secret": True},
        })

    monkeypatch.setattr(probe, "SearxngClient", lambda: SearxngClient(httpx.MockTransport(reply)))


def test_cli_and_private_page_without_bing(work, pilot_client, monkeypatch, capsys):
    c = work
    _fake(c, monkeypatch)
    for key, value in (("app_env", "production"), ("runtime_storage", "database"),
                       ("partizan_release_sha", "d" * 40)):
        monkeypatch.setattr(get_settings(), key, value)
    monkeypatch.setattr(command, "get_runtime_store", lambda: c.store)
    code = _code(pilot_client)
    args = [*cli_args(), "--request-id", "341"]
    with pytest.raises(SystemExit):
        command.main([*args, "--google-query", code])
    args[args.index("ALL")] = "GOOGLE_SEARCH"
    for bad in ([], ["--google-query", QUERY], ["--google-query", code, "--bing-attempt", code],
                ["--google-query", code, "--report-id", "345"]):
        with pytest.raises(SystemExit):
            command.main([*args, *bad])
    args.extend(["--google-query", code])
    before = deepcopy(c.store._payloads)
    assert command.main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"state": "READY", "reason": None}
    assert c.store._payloads == before and not c.web
    assert command.main([*args, "--execute"]) == 0
    raw = capsys.readouterr().out.encode()
    assert json.loads(raw) == {"state": "COMPLETED", "reason": None, "checked": 4, "found": 1}
    rendered = summary(raw, "GOOGLE_SEARCH", "true")
    assert "уникальных адресов 1" in rendered and "Bing" not in rendered and code not in rendered
    assert command.main(args) == 0 and capsys.readouterr().out.encode() == raw
    req, = c.web
    assert req.url.path == "/partizan/google-compare-no-lr"
    assert parse_qs(req.content.decode()) == {
        "q": [QUERY], "engines": ["google"], "language": ["en"], "pageno": ["1"], "format": ["json"],
    }
    private = pilot_client.get(PATH + "?google=341").text
    assert "341" in _list(pilot_client) and QUERY in private and "Google #4" in private
    assert "(DUPLICATE)" in private and "(PRIVATE)" in private and "(NOT_TELEGRAM)" in private
    assert "https://t.me/s/bookshelf/17" in private and "lr · отсутствует" in private
    assert all(text not in private for text in ("secret", "Bing", code, "только у Google"))
    assert not c.provider.calls and not c.transport.calls and not c.catalog.called
    assert c.store.get(PAGES, c.key) is None
    assert set(c.store.get(SEARXNG_RUN, c.key)) == {"next_attempt_at"}
    assert [x["engine"] for x in c.store.get(SEARXNG_SERVICE, "instance")["history"]] == ["google"]


async def test_genuine_new_run_only_after_completion_and_quota(work, pilot_client, monkeypatch):
    c = work
    _fake(c, monkeypatch)
    code = _code(pilot_client)
    assert (await search(c.store, code, execute=True, run_id="111"))["state"] == "COMPLETED"
    new = _code(pilot_client)
    assert code != new
    assert (await search(c.store, new, execute=True, run_id="112"))["reason"] == "COOLDOWN"
    _elapsed(c)
    for old, run in ((code, "112"), (new, "111")):
        assert (await search(c.store, old, execute=True, run_id=run))["state"] == "REPLAYED"
    assert len(c.web) == 1
    assert (await search(c.store, new, execute=True, run_id="112"))["state"] == "REPLAYED"
    await scheduled_searxng(c.store)
    assert (await search(c.store, new))["state"] == "COMPLETED"
    assert len(c.web) == 2
    assert "Google #1" in pilot_client.get(PATH + "?google=111").text


@pytest.mark.parametrize("mode", ["timeout", "Timeout", "changed", "save_failed"])
async def test_unknown_survives_history_loss_and_new_run(work, pilot_client, monkeypatch, mode):
    c = work
    code = _code(pilot_client)
    _fake(c, monkeypatch, mode)
    if mode == "save_failed":
        replace = c.store.replace_snapshots
        monkeypatch.setattr(c.store, "replace_snapshots", lambda changes: not c.web and replace(changes))
    assert await search(c.store, code, execute=True, run_id="901") == {"state": "FAILED", "reason": "UNKNOWN"}
    c.store.put(PROJECT, str(c.project), c.owner)
    assert "UNKNOWN" in pilot_client.get(PATH + "?google=901").text
    c.store.delete(GOOGLE_PAGES, c.key)
    _elapsed(c)
    assert f"en · {QUERY} · UNKNOWN" in _list(pilot_client)
    assert (await search(c.store, code, execute=True, run_id="902"))["state"] == "REPLAYED"
    assert c.store.get(RECEIPTS, "902") is None and len(c.web) == 1


@pytest.mark.parametrize(("mode", "reason"), [
    ("CAPTCHA", "CAPTCHA"), ("empty", "NO_PARSED_RESULTS"), ("lr", "UNVERIFIED"),
])
async def test_failed_observation_has_no_counts(work, pilot_client, monkeypatch, mode, reason):
    _fake(work, monkeypatch, mode)
    output = await search(work.store, _code(pilot_client), execute=True, run_id="903")
    assert output == {"state": "FAILED", "reason": reason}
    assert reason in pilot_client.get(PATH + "?google=903").text
    if mode == "CAPTCHA":
        assert set(work.store.get(SEARXNG_SERVICE, "instance")["engine_waits"]) == {"google"}
    assert len(work.web) == 1


@pytest.mark.parametrize("block", [
    "key", "busy", "disabled", "full", "experiment", "owner", "scope", "manual", "release",
])
async def test_refusals_preserve_state(work, pilot_client, monkeypatch, block):
    c = work
    _fake(c, monkeypatch)
    code = _code(pilot_client)
    if block == "key":
        code = "f" * 24
    if block == "busy":
        with runtime_advisory_lock(c.store, "searxng_worker_lock", "instance"):
            result = await search(c.store, code, execute=True, run_id="120")
        assert result["state"] == "QUEUED" and not c.web
        await scheduled_searxng(c.store)
        assert len(c.web) == 1
        return
    if block == "disabled":
        monkeypatch.setattr(get_settings(), "telegram_searxng_enabled", False)
    if block == "full":
        c.store.put(SEARXNG_RUN, c.key, {"scope": command._context(c.store).scope, "reserve_size": 50})
    if block == "experiment":
        c.store.put(probe.ab.CONTROL, str(c.project), {"stopped": False})
    if block == "owner":
        monkeypatch.setattr(get_settings(), "workspace_llm_cost_operator_account_id", None)
    if block == "scope":
        mandate = c.store.get("growth_mandate", c.key)
        c.store.put("growth_mandate", c.key, {**mandate, "version": 1000})
        assert code not in _list(pilot_client)
    if block == "release":
        monkeypatch.setattr(get_settings(), "partizan_release_sha", "a" * 40)
        assert code not in _list(pilot_client)
    if block == "manual":
        until = (datetime.now(UTC) + timedelta(minutes=13)).isoformat()
        c.store.put(command.JOURNAL, c.key, {"limits": {"SEARXNG": until}})
    before = deepcopy(c.store._payloads)
    for execute in (False, True):
        result = await search(c.store, code, execute=execute, run_id="120")
        if block == "manual" and execute:
            assert result["state"] == "QUEUED" and result["retry_at"] == until
            assert not c.web and c.store.get(SEARXNG_SERVICE, "instance") is None
            return
        assert result["state"] in ("BLOCKED", "SKIPPED")
        assert before == c.store._payloads
    assert not c.web and before == c.store._payloads


@pytest.mark.parametrize("first", ["paired", "single", "old_success"])
async def test_same_query_across_modes(work, baseline, pilot_client, monkeypatch, first):
    c = work
    _elapsed_bing(c)
    bing, = read_attempts(c.store)
    code, = re.findall(rf'^{bing["language"]} · {re.escape(bing["query"])} · ([a-f0-9]{{24}})$',
                       _list(pilot_client), re.M)
    _fake(c, monkeypatch, "ok" if first == "old_success" else "timeout")
    if first == "single":
        assert (await search(c.store, code, execute=True, run_id="201"))["reason"] == "UNKNOWN"
        _elapsed(c)
        result = await probe.compare(c.store, bing["baseline"], execute=True, run_id="202")
        assert result["state"] == "REPLAYED"
    else:
        result = await probe.compare(c.store, bing["baseline"], execute=True, run_id="201")
        _elapsed(c)
        assert code not in _list(pilot_client)
        assert (await search(c.store, code, execute=True, run_id="202"))["state"] == "BLOCKED"
        if first == "old_success":
            assert result["state"] == "COMPLETED"
            new, = re.findall(rf'^{bing["language"]} · {re.escape(bing["query"])} · ([a-f0-9]{{24}})$',
                              _list(pilot_client), re.M)
            assert (await search(c.store, new, execute=True, run_id="203"))["state"] == "COMPLETED"
            assert "Bing" not in pilot_client.get(PATH + "?google=203").text
        else:
            assert result["reason"] == "UNKNOWN"
    assert len(c.web) == (3 if first == "old_success" else 2)


async def test_private_evidence_checked_again_on_read(work, pilot_client, monkeypatch):
    c = work
    _fake(c, monkeypatch)
    code = _code(pilot_client)
    assert (await search(c.store, code, execute=True, run_id="201"))["state"] == "COMPLETED"
    snapshot = c.store.get(GOOGLE_PAGES, c.key)
    row = snapshot["attempts"][0]
    row["google"]["trace"]["request_q"] = "DIFFERENT"
    c.store.put(GOOGLE_PAGES, c.key, snapshot)
    assert "UNVERIFIED" in pilot_client.get(PATH + "?google=201").text
    row["query"] = "unapproved"
    c.store.put(GOOGLE_PAGES, c.key, snapshot)
    assert pilot_client.get(PATH + "?google=201").status_code == 404
    assert "unapproved" not in _list(pilot_client)


@pytest.mark.parametrize("field", ["query", "run_id", "at", "receipt"])
async def test_result_bound_to_the_claimed_phrase_and_run(work, pilot_client, monkeypatch, field):
    c = work
    _fake(c, monkeypatch)
    code = _code(pilot_client)
    assert (await search(c.store, code, execute=True, run_id="773"))["state"] == "COMPLETED"
    snapshot = c.store.get(GOOGLE_PAGES, c.key)
    row = snapshot["attempts"][0]
    if field == "query":
        row["query"] = QUERY + " discussion"
        assert f'en · {row["query"]} · ' in _list(pilot_client)
    if field == "run_id":
        row["google"]["run_id"] = "774"
    if field == "at":
        row["google"]["at"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    if field == "receipt":
        c.store.delete(RECEIPTS, "g-code:" + code)
    c.store.put(GOOGLE_PAGES, c.key, snapshot)
    assert pilot_client.get(PATH + "?google=" + row["google"]["run_id"]).status_code == 404
    assert (await search(c.store, code))["state"] != "COMPLETED"
    assert len(c.web) == 1


async def test_interrupted_worker_holds_the_only_slot(work, pilot_client, monkeypatch):
    c = work
    start = asyncio.Event()

    async def wait_for_response(req):
        c.web.append(req)
        start.set()
        await asyncio.Event().wait()

    client = SearxngClient(httpx.MockTransport(wait_for_response))
    monkeypatch.setattr(probe, "SearxngClient", lambda: client)
    code = _code(pilot_client)
    task = asyncio.create_task(search(c.store, code, execute=True, run_id="161"))
    try:
        await asyncio.wait_for(start.wait(), timeout=3)
        assert f"en · {QUERY} · UNKNOWN" in _list(pilot_client)
        second = await search(c.store, code, execute=True, run_id="162")
        assert second["reason"] == "SEARCH_IN_PROGRESS"
        assert (await command.execute_check(c.store, "ALL", "163"))["reason"] == "SEARCH_IN_PROGRESS"
        assert not c.store.get_many(RECEIPTS, ["162", "163"])
        assert len(c.store.get(SEARXNG_SERVICE, "instance")["history"]) == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    _elapsed(c)
    assert (await search(c.store, code, execute=True, run_id="164"))["state"] == "REPLAYED"
    assert f"en · {QUERY} · UNKNOWN" in _list(pilot_client) and len(c.web) == 1


async def test_google_invalid_addresses_explained_in_private_report(work, pilot_client, monkeypatch):
    cases = (
        ("http:///url?url=https%3A%2F%2Ft.me%2Fhiddenlink", "WRAPPER_URL"),
        ("/url?q=hiddenlink", "WRAPPER_Q"),
        ("http://t.me/s/hiddenlink", "HTTP_TELEGRAM"),
        ("//other.example/hiddenlink", "NO_SCHEME"),
        ("tg://resolve?domain=hiddenlink", "SCHEME"),
        ("https://t.me:443/hiddenlink", "AUTHORITY"),
        ("https://t.me/x?hiddenlink", "HANDLE"),
        ("https://t.me/hiddenlink/wrong", "PATH"),
        ("https://t.me/hiddenlink\n", "CONTROL"),
        ("https://t.me/hiddenlink?" + "x" * 2048, "TOO_LONG"),
    )

    def reply(req):
        work.web.append(req.url.path)
        rows = [
            {"engine": "google", "url": url, "title": f"Книги {i}",
             "content": f"Глава {i} https://t.me/+hiddenlink"}
            for i, (url, _) in enumerate(cases, 1)
        ]
        return httpx.Response(200, json={
            "query": QUERY, "unresponsive_engines": [], "results": rows,
            "google_trace": {"request_q": "SAME", "lr_present": False, "http_status": 200,
                             "html_status": "OK", "html_tme": 0, "html_card_tme": 0, "page_q": "SAME"},
        })

    monkeypatch.setattr(probe, "SearxngClient", lambda: SearxngClient(httpx.MockTransport(reply)))
    code = _code(pilot_client)
    assert await search(work.store, code, execute=True, run_id="810") == {
        "state": "COMPLETED", "reason": None, "checked": 10, "found": 0,
    }
    saved = work.store.get(GOOGLE_PAGES, work.key)
    google = saved["attempts"][0]["google"]
    assert google["links"] == [None] * 10
    assert "hiddenlink" not in str(work.store._payloads)
    assert [item.get("url_issue") for item in google["positions"]] == [issue for _, issue in cases]
    report = pilot_client.get(PATH + "?google=810").text
    assert "Разбор HTML · выполнен" in report and "в HTML · 0" in report
    assert "hiddenlink" not in report and report.count("(INVALID)") == 10
    for rank, (block, (_, issue)) in enumerate(zip(report.split("Google #")[1:], cases, strict=True), 1):
        assert block.startswith(f"{rank} · Книги {rank}\n")
        assert f"Описание · Глава {rank}" in block and f"({issue})" in block

    # Recheck retained data, including old rows lacking any detail and a damaged receipt.
    legacy, forged, injected = google["positions"][:3]
    legacy.clear()
    legacy.update(rank=1, reason="INVALID")
    forged.update(url_issue=["hiddenlink"], title="hiddenlink")
    injected.update(url="https://t.me/hiddenlink", title="hiddenlink")
    google["positions"][3].update(snippet="https://t.me/+hiddenlink", content="hiddenlink")
    google["positions"][4].update(title="Клуб 8–999–111–22–33", snippet="Код доступа 4321")
    google["trace"].update(html_status="PARSE_ERROR", origins=["DIRECT"] * 10)
    work.store.put(GOOGLE_PAGES, work.key, saved)
    report = pilot_client.get(PATH + "?google=810").text
    assert "hiddenlink" not in report and "Детали адреса · нет данных" in report
    assert "999" not in report and "4321" not in report
    assert "Разбор HTML · ошибка" in report and "в HTML · нет данных" in report
    assert "Книги 10" in report and "Книги 1\n" not in report
    assert (await search(work.store, code, execute=True, run_id="810"))["state"] == "REPLAYED"
    assert work.web == ["/partizan/google-compare-no-lr"]
    assert not work.provider.calls and not work.transport.calls and not work.catalog.called


@pytest.mark.parametrize(("url", "issue"), [
    ("https://[", "AUTHORITY"), ("https://bad@t.me/bookshelf", "AUTHORITY"),
    ("https://t.me/s/missing__name", "HANDLE"), ("https://t.me/bookshelf/0", "PATH"),
    ("https:///unknown", "NO_HOST"), ("http://example.org/", "HTTP"),
    ("http:///url?url=redacted&q=redacted", "WRAPPER"), ("https://t.me/with space", "SEPARATOR"),
])
def test_invalid_diagnostics_are_google_only(url, issue):
    response = {"results": [{"url": url, "title": "Books"}]}
    normal = _extract(response, web=False, capture=True)
    google = _extract(response, web=False, capture=True, google=True)
    assert normal.rows == [{"rank": 1, "reason": "INVALID"}] and normal.previews == [{"rank": 1}]
    assert google.rows == [{**normal.rows[0], "url_issue": issue}]
    assert google.previews == [{"rank": 1, "title": "Books"}]
    assert normal.handles == google.handles == ()


def test_google_html_status_preserves_legacy_and_discards_inconsistent_counters():
    legacy = {"http_status": 200, "html_tme": 0, "html_card_tme": 0, "page_q": "SAME", "parsed_tme": 2}
    assert clean_google_trace(legacy) == legacy
    for status in ("LINK_LIMIT", "PARSE_ERROR", "TOO_LARGE"):
        clean = clean_google_trace({**legacy, "html_status": status, "origins": ["DIRECT"]})
        assert clean == {"http_status": 200, "html_status": status, "parsed_tme": 2}
        assert clean_google_trace(clean) == clean
    for status in ("OK", "unknown", [], None):
        clean = clean_google_trace({**legacy, "html_status": status, "html_tme": False})
        assert clean == {"http_status": 200, "parsed_tme": 2}
