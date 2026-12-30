"""Exercise the pinned SearXNG hand-offs without any live engine or external URLs."""

import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlencode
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
        SearxParameterException=ValueError,
        sxng_request=SimpleNamespace(
            path="/partizan/google-compare", args={},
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
            assert kwargs["allow_redirects"] is False
            if web.request_error:
                raise web.request_error
            return SimpleNamespace(status_code=web.status)

        def patch_response(self, response, check):
            assert response.status_code == web.status and check
            return "checked"

    class Processor:
        engine = SimpleNamespace(name="google")

        def _search_basic(self, query, params):
            return asyncio.run(Network().call_client(
                False, "GET", "https://www.google.com/search?" + urlencode({"q": query}),
                curl_options={"once": 1},
            ))

    def search():
        try:
            sq, = web.get_search_query_from_webapp(None, web.sxng_request.form)
        except ValueError:
            return {"error": "wrong engine"}, 400
        return Processor()._search_basic(sq.query, {"engine_data": sq.engine_data.get("google", {})})

    web.app = SimpleNamespace(add_url_rule=endpoint)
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


def test_google_one_checked_response_and_no_reconnect(google):
    web, _, calls = google
    assert web.compare() == "checked"
    assert calls == ["GET"]
    web.request_error = ConnectionError("disconnected")
    with pytest.raises(ConnectionError):
        web.compare()
    assert calls == ["GET", "GET"]


@pytest.mark.parametrize("updates", [
    {"engines": "google,bing"}, {"categories": "general"}, {"q": '!bing site:t.me "Books"'},
    {"format": "html"}, {"language": "all"}, {"pageno": "2"}, {"engine_data-bing-trace": "1"},
])
def test_google_rejects_mixed_or_unapproved_forms(google, updates):
    web, _, calls = google
    web.sxng_request.form.update(updates)
    assert web.compare()[1] == 400
    assert not calls
