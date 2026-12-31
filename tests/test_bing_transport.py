"""Exercise the pinned SearXNG hand-offs without any live engine or external URLs."""

import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit
from xml.etree import ElementTree

import pytest

from infra.searxng.bing_transport import install


def _reply(phrase, body="<html/>", status=200):
    return SimpleNamespace(
        url="https://www.bing.com/search?" + urlencode({"q": phrase, "setlang": "en"}),
        status_code=status,
        content=body.encode(),
        html=lambda: ElementTree.fromstring(body),
    )


@pytest.fixture
def service():
    # As in searx.network.request(), the HTTP coroutine runs on another thread.
    loop = asyncio.new_event_loop()
    thread = Thread(target=loop.run_forever)
    thread.start()

    class Network:
        def patch_response(self, response, do_raise_for_httperror):
            if do_raise_for_httperror and response.status_code >= 400:
                raise PermissionError
            return response

        async def request(self, response):
            if response is None:
                raise TimeoutError
            return self.patch_response(response, True)

    class Processor:
        def _search_basic(self, query, params):
            self.calls += 1
            asyncio.run_coroutine_threadsafe(Network().request(self.reply), loop).result(2)
            return self.rows

    def make_query(preferences, form):
        return (SimpleNamespace(query=form["q"].strip(),
                                engine_data={form["engines"]: {"trace": form["engine_data-bing-trace"]}}),)

    def render(sq, rc):
        return json.dumps({"results": rc, "query": sq.query})

    webapp = SimpleNamespace(get_search_query_from_webapp=make_query,
                             webutils=SimpleNamespace(get_json_response=render))
    install(webapp, Processor, Network)

    def run(phrase, reply, rows=(), engine="bing", flag="1"):
        form = {"q": phrase, "format": "json", "engines": engine, "engine_data-bing-trace": flag}
        sq, = webapp.get_search_query_from_webapp(None, form)
        processor = Processor()
        processor.engine = SimpleNamespace(name=engine)
        processor.calls, processor.rows, processor.reply = 0, list(rows), reply
        try:
            found = processor._search_basic(sq.query, {"engine_data": sq.engine_data[engine]})
        except (TimeoutError, PermissionError):
            assert reply is None or reply.status_code >= 400
            found = []
        else:
            assert reply.status_code < 400 and found is processor.rows
        assert processor.calls == 1
        result = json.loads(webapp.webutils.get_json_response(sq, found))
        assert result["results"] == found
        return result.get("bing_trace")

    try:
        yield run
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
        loop.close()


def test_transport_observes_original_query_and_pre_post_links(service):
    phrase = 'site:t.me/s/ "Book club"'
    nested = base64.urlsafe_b64encode(b"https://t.me/s/hidden_sample/42").decode().rstrip("=")
    page = (
        '<html><input name="q" id="sb_form_q" value="rewritten"/>'
        '<p class="b_spelling">REDACT_ME</p>'
        '<a href="https://t.me/sample_books">Books</a>'
        '<a href="https://www.bing.com/ck/a?u=a1' + nested + '">Other</a>'
        '<a href="https://evil.example/?q=https://t.me/fake">Fake</a>'
        '<a href="https://t.me.evil.example/fake">Fake</a>'
        '<a href="https://www.bing.com/ck/a?u=a1%%">Malformed</a></html>'
    )
    # A wrapper not decoded by the engine is a Telegram reference in HTML only.
    rows = [{"url": "https://t.me/sample_books"}, {"url": "/ck/a?u=a1" + nested}]
    data = service(phrase, _reply(phrase, page), rows)
    assert data == {
        "http_status": 200, "request_q": "SAME", "page_q": "DIFFERENT",
        "correction": True, "html_tme": 2, "parsed_tme": 1,
    }
    # Compare with input before SearXNG normalizes whitespace, not the processed query.
    assert service(" extra ", _reply("extra"))["request_q"] == "DIFFERENT"


def test_http_failure_and_no_reply_are_distinct(service):
    assert service("x", _reply("y", status=429)) == {"http_status": 429, "request_q": "DIFFERENT"}
    assert service("x", None) is None
    ambiguous = _reply("x")
    ambiguous.url += "&q=x"
    trace = service("x", ambiguous)
    assert trace["request_q"] == trace["page_q"] == "UNKNOWN"
    assert trace["html_tme"] == trace["parsed_tme"] == 0


def test_parallel_requests_and_untrusted_flags_are_isolated(service):
    assert service("x", _reply("x"), engine="google") is None
    assert service("x", _reply("x"), flag='{"http_status":200}') is None

    def check(i):
        return service(str(i), _reply(str(i), f'<html><input id="sb_form_q" value="{i}"/></html>'))

    with ThreadPoolExecutor(max_workers=4) as pool:
        for trace in pool.map(check, range(16)):
            assert trace["request_q"] == trace["page_q"] == "SAME"


def test_no_fake_zero_on_broken_diagnostics(service):
    trace = service("x", _reply("x", "<malformed>"), [{"url": "https://t.me/valid_channel"}])
    assert trace["parsed_tme"] == 1 and "html_tme" not in trace
    assert "html_tme" not in service("x", _reply("x", "a" * 2_100_000))


def test_transport_ignores_ambiguous_page_and_foreign_host(service):
    reply = _reply("x", '<html><input id="sb_form_q" value="x"/><textarea id="sb_form_q">x</textarea></html>')
    reply.url = "https://www.bing.com.fake.invalid/search?q=x"
    trace = service("x", reply)
    assert "request_q" not in trace
    assert trace["page_q"] == "UNKNOWN"
    assert trace["correction"] is False
    assert service("x", _reply("x", '<textarea id="sb_form_q">x</textarea>'))["page_q"] == "SAME"


@pytest.fixture
def google():
    from infra.searxng.bing_transport import install_google

    calls = []
    web = SimpleNamespace(
        engines={"google": object()}, refs=["google"], request_error=None, status=200,
        webutils=SimpleNamespace(
            get_json_response=lambda sq, rc: json.dumps({"query": sq.query, "results": web.ordered})
        ),
        ordered=[],
        page="<html/>", rows=None, repeat=False,
        extra="&lr=lang_en&hl=en&adtest=on&lr=&adtest=preview&%6Cr=lang_ru&cr=",
        SearxParameterException=ValueError,
        sxng_request=SimpleNamespace(
            path="/partizan/google-compare-no-lr", args={},
            form={"engines": "google", "q": 'site:t.me/s/ "Books"', "language": "en",
                  "pageno": "1", "format": "json"},
        ),
    )

    def endpoint(path, endpoint, view_func, methods):
        assert path == web.sxng_request.path and methods == ["POST"]
        web.compare = view_func

    def prepare(preferences, form):
        return (SimpleNamespace(
            engine_data={}, query=form["q"], engineref_list=[SimpleNamespace(name=n) for n in web.refs],
        ),)

    class Network:
        async def call_client(self, stream, method, url, **kwargs):
            raise AssertionError("Normal retry loop should not run for the Google comparison")

        @staticmethod
        def extract_do_raise_for_httperror(kwargs):
            return kwargs.pop("raise_for_httperror", True)

        @staticmethod
        def extract_kwargs_clients(kwargs):
            return {"curl_options": kwargs.pop("curl_options")}

        async def get_client(self, **kwargs):
            assert kwargs == {"curl_options": {"once": 1}}
            return self

        async def request(self, method, url, **kwargs):
            calls.append(method)
            web.outbound = url
            assert kwargs["allow_redirects"] is False
            if web.request_error:
                raise web.request_error
            phrase = parse_qs(urlsplit(url).query)["q"][0]
            response = _reply(phrase, web.page.replace("PHRASE", phrase), web.status)
            response.url = getattr(web, "effective_url", url)
            return response

        def patch_response(self, response, check):
            assert response.status_code == web.status and check
            return "checked"

    class Processor:
        engine = SimpleNamespace(
            name="google", response_dom=lambda reply: ElementTree.fromstring(reply.content.lstrip())
        )

        def _search_basic(self, query, params):
            for _ in range(2 if web.repeat else 1):
                checked = asyncio.run(Network().call_client(
                    False, "GET", "https://www.google.com/search?" + urlencode({"q": query}) + web.extra,
                    curl_options={"once": 1},
                ))
            return web.rows if web.rows is not None else checked

    def run(form):
        try:
            sq, = web.get_search_query_from_webapp(None, form)
        except ValueError:
            return {"error": "wrong engine"}, 400
        try:
            rows = Processor()._search_basic(sq.query, {"engine_data": sq.engine_data.get("google", {})})
        finally:
            page = web.last = json.loads(web.webutils.get_json_response(sq, None))
        return page if web.rows is not None else rows

    def search():
        return run(web.sxng_request.form)

    web.app = SimpleNamespace(add_url_rule=endpoint)
    web.run = run
    web.search, web.get_search_query_from_webapp = search, prepare
    processors = {"google": Processor()}
    install_google(web, Processor, Network, processors)
    return web, processors, calls


def test_google_missing_or_wrong_selection_never_falls_back(google):
    web, processors, calls = google
    for registration in (web.engines, processors):
        saved = registration.pop("google")
        assert web.compare()[1] == 503
        registration["google"] = saved
    for wrong in (["bing"], ["bing", "duckduckgo"], ["google", "bing"], []):
        web.refs = wrong
        assert web.compare()[1] == 400
    web.refs = ["google"]
    web.sxng_request.args["category_general"] = "1"
    assert web.compare()[1] == 400
    web.sxng_request.path = "/search"
    assert web.search()[1] == 400
    assert not calls


@pytest.mark.parametrize("status", [204, 206, 301, 303, 307, 308])
def test_google_incomplete_or_redirected_http_never_supplies_results(google, status):
    web, _, calls = google
    web.status = status
    with pytest.raises(ValueError, match="Incomplete Google response"):
        web.compare()
    assert calls == ["GET"]
    assert web.last["google_trace"] == {
        "http_status": status, "request_q": "SAME", "lr_present": False, "hl": "en",
    }


def test_google_one_checked_response_and_no_reconnect(google):
    web, _, calls = google
    assert web.compare() == "checked"
    expected = urlencode({"q": web.sxng_request.form["q"]}) + "&hl=en&adtest=on&adtest=preview&cr="
    assert web.outbound == "https://www.google.com/search?" + expected
    assert calls == ["GET"]
    web.request_error = ConnectionError("disconnected")
    with pytest.raises(ConnectionError):
        web.compare()
    assert calls == ["GET", "GET"]
    assert "google_trace" not in web.last


def test_google_trace_distinguishes_anchors_cards_results_and_suggestions(google):
    web, _, calls = google
    web.page = (
        '<html><textarea name="q">PHRASE</textarea>'
        '<div class="zMzFAb extra"><a class="fuLhoc" href="/url?q=https%3A%2F%2Ft.me%2Fbooks">'
        'REDACT_ME</a><a class="fuLhoc" href="https://t.me/other"/></div>'
        '<div class="zMzFAb"><a class="fuLhoc" href="https://www.google.com/url?q=https://t.me/s/test"/>'
        '</div><a href="https://t.me/footer"/>'
        '<a href="https://foreign.example/?q=https://t.me/unrelated"/>'
        '<a href="/url?q=https://t.me/not_unique&amp;q=https://external.example"/>'
        '<a href="https://t.me.example/unrelated"/><a href="https://[bad.host"/></html>'
    )
    web.rows = [SimpleNamespace(url="https://t.me/books"), {"url": "https://other.example"},
                {"suggestion": "REDACT_ME"}]
    assert web.compare()["google_trace"] == {
        "http_status": 200, "request_q": "SAME", "lr_present": False, "hl": "en",
        "html_status": "OK",
        "page_q": "SAME", "html_tme": 4, "html_card_tme": 2, "parsed_count": 2, "parsed_tme": 1,
    }
    assert calls == ["GET"]


def test_google_observes_actual_url_and_omits_missing_evidence(google):
    web, _, _ = google
    web.effective_url = "https://www.google.com/search?q=different&hl=ru&lr="
    web.page = "<malformed>"
    web.rows = web.ordered = [{"url": "https://t.me/books"}]
    assert web.compare()["google_trace"] == {
        "http_status": 200, "request_q": "DIFFERENT", "lr_present": True, "hl": "ru",
        "parsed_count": 1, "parsed_tme": 1, "html_status": "PARSE_ERROR",
    }
    web.page = "<html/>".ljust(2 * 1024 * 1024)
    web.effective_url = "https://foreign.example/search?q=different"
    assert web.compare()["google_trace"] == {
        "http_status": 200, "parsed_tme": 1, "parsed_count": 1, "html_status": "OK",
        "page_q": "UNKNOWN", "html_tme": 0, "html_card_tme": 0,
    }
    web.page += " "
    page = web.compare()
    assert page["results"] == web.ordered
    assert page["google_trace"] == {
        "http_status": 200, "parsed_tme": 1, "parsed_count": 1, "html_status": "TOO_LARGE",
    }


def test_google_trace_uses_engine_dom_for_leading_xml(google):
    web, _, calls = google
    web.page = (
        '  <?xml version="1.0" encoding="utf-8"?><html><textarea name="q">PHRASE</textarea>'
        '<div class="zMzFAb"><a class="fuLhoc" href="https://t.me/books"/>'
        '<span class="CVA68e">REDACT_ME</span></div></html>'
    )
    web.rows = web.ordered = [{"url": "https://t.me/books"}]
    page = web.compare()
    assert page["results"] == web.ordered
    assert page["google_trace"] == {
        "http_status": 200, "request_q": "SAME", "lr_present": False, "hl": "en",
        "html_status": "OK", "page_q": "SAME", "html_tme": 1, "html_card_tme": 1,
        "parsed_count": 1, "parsed_tme": 1, "origins": ["DIRECT"],
    }
    assert calls == ["GET"]


def test_google_link_limit_keeps_parsed_results_without_partial_html_evidence(google, monkeypatch):
    monkeypatch.setattr("infra.searxng.bing_transport._MAX_LINKS", 1)
    web, _, calls = google
    web.page = (
        '<html><textarea name="q">PHRASE</textarea>'
        '<div class="zMzFAb"><a class="fuLhoc" href="https://t.me/books"/>'
        '<span class="CVA68e">REDACT_ME</span></div><a href="https://t.me/books"/></html>'
    )
    web.rows = web.ordered = [{"url": "https://t.me/books"}]
    page = web.compare()
    assert page["results"] == web.ordered
    assert page["google_trace"] == {
        "http_status": 200, "request_q": "SAME", "lr_present": False, "hl": "en",
        "html_status": "LINK_LIMIT", "parsed_count": 1, "parsed_tme": 1,
    }
    assert calls == ["GET"]


def test_google_card_origins_follow_exact_serialized_results_after_sorting_and_merging(google):
    web, _, calls = google

    def card(href, title="Books"):
        return (
            f'<div class="zMzFAb"><a class="fuLhoc" href="{href}"/>'
            f'<span class="CVA68e"><b>{title}</b></span></div>'
        )

    web.page = (
        "<html>" + card("https://t.me/direct") + card("/url?q=https%3A%2F%2Ft.me%2Fwrapped")
        + card("https://foreign.example/REDACT_ME?q=https://t.me/indirect")
        + card("https://t.me/merged") + card("https://www.google.com/url?q=https://t.me/merged")
        + card("https://foreign.example/?q=https://t.me/direct", title=" ")
        + card("/url?q=https://t.me/ambiguous&amp;q=https://example.org")
        + card("https://t.me/other?q=https://t.me/nested") + '<a href="https://t.me/footer"/></html>'
    )
    web.rows = [SimpleNamespace(url="https://t.me/" + path) for path in (
        "direct", "wrapped", "indirect", "merged", "merged", "ambiguous", "nested"
    )]
    web.ordered = [{"url": "https://t.me/" + path} for path in (
        "indirect", "merged", "wrapped", "direct", "footer", "direct/2", "ambiguous", "nested"
    )]
    page = web.compare()
    assert page["results"] == web.ordered
    assert page["google_trace"]["origins"] == [
        "QUERY", "MIXED", "GOOGLE", "DIRECT", None, None, "QUERY", "QUERY",
    ]
    assert page["google_trace"]["html_card_tme"] == 5
    assert page["google_trace"]["parsed_tme"] == 7
    assert "REDACT_ME" not in json.dumps(page) and "https://" not in json.dumps(page["google_trace"])
    assert calls == ["GET"]


def test_google_card_origins_bounded_and_absent_without_a_match(google):
    web, _, _ = google
    web.page = (
        '<div class="zMzFAb"><a class="fuLhoc" href="https://t.me/direct"/>'
        '<a class="fuLhoc" href="https://t.me/second"/><span class="CVA68e">Book</span></div>'
    )
    web.rows = [{"url": "https://t.me/direct"}]
    web.ordered = [{"url": "https://t.me/second"}] * 100 + web.rows
    assert "origins" not in web.compare()["google_trace"]
    web.ordered.insert(0, web.rows[0])
    assert web.compare()["google_trace"]["origins"] == ["DIRECT"] + [None] * 99


def test_google_single_ticket_rejects_duplicate_requests_and_ambiguous_query(google):
    web, _, calls = google
    web.extra = "&q=alternate"
    with pytest.raises(ValueError, match="Unexpected comparison request"):
        web.compare()
    assert not calls
    web.extra, web.repeat = "&hl=en", True
    with pytest.raises(ValueError, match="Unexpected comparison request"):
        web.compare()
    assert calls == ["GET"]


def test_google_concurrent_traces_are_scoped_to_their_queries(google):
    web, _, calls = google
    web.page, web.rows = '<html><textarea name="q">PHRASE</textarea></html>', []
    forms = [{**web.sxng_request.form, "q": f'site:t.me/s/ "Book {i}"'} for i in range(12)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for form, page in zip(forms, pool.map(web.run, forms), strict=True):
            assert page["query"] == form["q"]
            assert page["google_trace"]["request_q"] == page["google_trace"]["page_q"] == "SAME"
    assert len(calls) == len(forms)


@pytest.mark.parametrize("updates", [
    {"engines": "google,bing"}, {"categories": "general"}, {"q": '!bing site:t.me "Books"'},
    {"format": "html"}, {"language": "all"}, {"pageno": "2"}, {"engine_data-bing-trace": "1"},
])
def test_google_rejects_mixed_or_unapproved_forms(google, updates):
    web, _, calls = google
    web.sxng_request.form.update(updates)
    assert web.compare()[1] == 400
    assert not calls
