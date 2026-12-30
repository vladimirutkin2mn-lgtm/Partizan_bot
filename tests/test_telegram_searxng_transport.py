"""Exercise the real worker, private projection and response to a simulated engine."""
import json
from urllib.parse import parse_qs

import httpx
import pytest
from test_telegram_manual_sources import work as work
from test_telegram_searxng_operator import PATH
from test_telegram_searxng_operator import pilot_client as pilot_client

from app import telegram_source_check as command
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE
from app.telegram_searxng_client import SearxngClient
from app.telegram_searxng_history import HISTORY
from app.telegram_searxng_operator import PAGES, read_attempts


@pytest.mark.parametrize("blocked", [True, False])
async def test_actual_trace_follows_one_attempt_and_stays_private(work, monkeypatch, pilot_client, blocked):
    c = work
    c.store.put(SEARXNG_RUN, c.key, {"scope": command._context(c.store).scope,
                                    "reserve_size": 0, "engine": "duckduckgo"})
    trace = {"request_q": "SAME", "page_q": "DIFFERENT", "correction": True,
             "http_status": 403 if blocked else 200, "html_tme": 4, "parsed_tme": 0}

    def respond(request):
        form = parse_qs(request.content.decode())
        c.web.append(form)
        return httpx.Response(200, json={
            "results": [] if blocked else [{"url": "https://example.org", "engine": "bing"}],
            "query": form["q"][0] if blocked else "a different query",
            "unresponsive_engines": [["bing", "access denied"]] if blocked else [],
            "bing_trace": {**trace, "raw_html": "secret"},
        })

    fake = SearxngClient(httpx.MockTransport(respond))
    monkeypatch.setattr("app.telegram_searxng.SearxngClient", lambda: fake)
    public = await command.execute_check(c.store, "SEARXNG", "123")
    assert len(c.web) == 1 and c.web[0]["engine_data-bing-trace"] == ["1"]
    entry, = read_attempts(c.store)
    assert entry["bing_trace"] == {**trace, "input_q": "SAME" if blocked else "DIFFERENT"}
    assert entry["http_status"] == 200
    assert entry["status"] == ("ENGINE_BLOCKED" if blocked else "NO_PUBLIC_LINKS")
    for ns in (SEARXNG_RUN, SEARXNG_SERVICE, HISTORY, command.JOURNAL):
        assert "bing_trace" not in str(c.store.get(ns, "instance" if ns == SEARXNG_SERVICE else c.key))
    assert "bing_trace" not in json.dumps(public)
    if not blocked:
        output = pilot_client.get(PATH).text
        assert "Фраза в ответе SearXNG и план Partizan · отличается" in output
        assert "Запрос к Bing и план Partizan · совпадает" in output
    raw = c.store.get(PAGES, c.key)
    assert "secret" not in str(raw)
    assert f'HTTP Bing · {trace["http_status"]}' in pilot_client.get(PATH).text
    raw["attempts"][0]["bing_trace"].update(request_q="hidden", http_status=True, html_tme=-1)
    c.store.put(PAGES, c.key, raw)
    item, = read_attempts(c.store)
    assert not {"request_q", "http_status", "html_tme"}.intersection(item["bing_trace"])
    assert "hidden" not in pilot_client.get(PATH).text


async def test_unknown_trace_is_not_a_zero_and_other_engines_cannot_supply_one():
    def respond(req):
        assert b"trace" not in req.content
        return httpx.Response(200, json={
            "results": [], "unresponsive_engines": [], "bing_trace": {"http_status": 200},
        })

    client = SearxngClient(httpx.MockTransport(respond))
    for engine, capture in (("bing", False), ("duckduckgo", True)):
        page = await client.search_with_evidence(
            query='site:t.me "Books" blog', language="en", engine=engine, capture=capture,
        )
        assert not page.bing_trace
