"""Private adapters for pinned SearXNG 83df62b08.

Observe opt-in Bing requests without changing the engine's network policy.
Google comparisons require a separate, single-attempt route.
"""

import base64
import json
import re
from contextvars import ContextVar
from urllib.parse import parse_qs, urlsplit

# Mirror Partizan's narrow site-query allowlist inside the isolated container.
_TOPIC = r'"[a-zA-Zа-яА-ЯёЁ0-9][a-zA-Zа-яА-ЯёЁ0-9 ]{0,99}"'
_SITE = re.compile(
    rf'site:t\.me {_TOPIC} (?:чат|канал|группа|блог|сообщество|обсуждение|chat|channel|blog|group|'
    rf'community|discussion)|site:t\.me/s/ {_TOPIC}(?: (?:обсуждение|discussion))?'
)
_MAX_BODY = 2 * 1024 * 1024
_MAX_LINKS = 10_000
_CORRECTIONS = {"b_spelling", "b_spell", "b_misspell", "b_didyoumean"}


def _same(values, phrase):
    if len(values) != 1:
        return "UNKNOWN"
    return "SAME" if values[0] == phrase else "DIFFERENT"


def _telegram(url, *, raw=False):
    """Count HTTPS t.me hrefs, including Bing's normal encoded referrals, without following any."""
    if not isinstance(url, str) or len(url) > 8192:
        return False
    try:
        if raw and url.startswith(("https://www.bing.com/ck/a?", "/ck/a?")):
            dest = parse_qs(urlsplit(url).query, max_num_fields=64).get("u", [])
            if len(dest) != 1 or not dest[0].startswith("a1"):
                return False
            code = dest[0][2:]
            url = base64.b64decode(code + "=" * (-len(code) % 4), altchars=b"-_", validate=True).decode()
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.netloc.lower() == "t.me"
    except ValueError:
        return False


def _observe(phrase, response, rows):
    status = response.status_code
    if type(status) is not int or not 100 <= status <= 599:
        return {}
    result = {"http_status": status}
    # SXNG_Response.url comes from libcurl EFFECTIVE_URL. The Bing engine disables redirects.
    try:
        url = urlsplit(response.url)
        if url.scheme == "https" and url.netloc == "www.bing.com" and url.path == "/search":
            queries = parse_qs(url.query, keep_blank_values=True, max_num_fields=64).get("q", [])
            result["request_q"] = _same(queries, phrase)
    except ValueError:
        pass
    if status != 200:
        return result
    if isinstance(rows, list) and len(rows) <= _MAX_LINKS:
        result["parsed_tme"] = sum(_telegram(row.get("url")) for row in rows if isinstance(row, dict))
    if len(response.content) > _MAX_BODY:
        return result
    try:
        # Inspect a separate tree. The engine can remove or normalize elements.
        dom = response.html()
        values = []
        correction = False
        count = 0
        for element in dom.iter():
            if element.get("id") == "sb_form_q":
                if element.tag == "input" and element.get("value") is not None:
                    values.append(element.get("value"))
                elif element.tag == "textarea" and element.text is not None:
                    values.append(element.text)
            if element.tag == "a" and _telegram(element.get("href"), raw=True):
                count += 1
            if _CORRECTIONS.intersection((element.get("class") or "").split()):
                correction = True
        if count <= _MAX_LINKS:
            result["html_tme"] = count
        result.update(page_q=_same(values, phrase), correction=correction)
    except Exception:
        # No DOM evidence is different from observing zero anchors.
        pass
    return result


class _Capture:
    def __init__(self, phrase):
        self.phrase = phrase
        self.summary = {}


def install(webapp, processor, network):
    """Install once per Granian worker, after SearXNG initialization."""
    make_query = webapp.get_search_query_from_webapp
    search = processor._search_basic
    patch_response = network.patch_response
    render = webapp.webutils.get_json_response
    # run_coroutine_threadsafe propagates the engine worker's context to the HTTP task.
    pending = ContextVar("bing_reply", default=None)

    def prepare(preferences, form):
        prepared = make_query(preferences, form)
        if form.get("engines") == "bing" and form.get("format") == "json":
            data = prepared[0].engine_data.get("bing", {})
            if data.get("trace") == "1":
                # Only an internal object can authorize output; never trust form-supplied fields.
                data["trace"] = _Capture(form["q"])
        return prepared

    def receive(self, response, do_raise_for_httperror):
        slot = pending.get()
        if slot is not None and "reply" in slot:
            slot["reply"] = response
        # Observe even a 429 before SearXNG converts it to an engine exception.
        return patch_response(self, response, do_raise_for_httperror)

    def collect(self, query, params):
        capture = params.get("engine_data", {}).get("trace")
        if self.engine.name != "bing" or not isinstance(capture, _Capture):
            return search(self, query, params)
        slot = {"reply": None}
        token = pending.set(slot)
        rows = None
        try:
            rows = search(self, query, params)
            return rows
        finally:
            pending.reset(token)
            # Drop the response from any inherited event-loop contexts, even on timeout.
            response = slot.pop("reply")
            if response is not None:
                try:
                    capture.summary = _observe(capture.phrase, response, rows)
                except Exception:
                    # An observer failure must not discard engine results or mask an error.
                    pass

    def serialize(sq, rc):
        original = render(sq, rc)
        capture = sq.engine_data.get("bing", {}).get("trace")
        if isinstance(capture, _Capture) and capture.summary:
            try:
                return json.dumps({**json.loads(original), "bing_trace": capture.summary})
            except Exception:
                pass
        return original

    webapp.get_search_query_from_webapp = prepare
    processor._search_basic = collect
    network.patch_response = receive
    webapp.webutils.get_json_response = serialize


def install_google(webapp, processor, network, processors):
    """A dedicated, one-call path. A stale image has no such route and cannot fall back."""
    path = "/partizan/google-compare"
    make_query = webapp.get_search_query_from_webapp
    search = processor._search_basic
    call_client = network.call_client
    ticket = object()
    pending = ContextVar("google_comparison", default=None)

    def ready():
        return webapp.engines.get("google") is not None and processors.get("google") is not None

    def compare():
        # pre_request has already merged query parameters and the POST form.
        req = webapp.sxng_request
        form = req.form
        if (req.args or set(form) != {"q", "language", "engines", "pageno", "format"}
                or form["engines"] != "google" or form["format"] != "json" or form["pageno"] != "1"
                or form["language"] not in ("ru", "en") or not _SITE.fullmatch(form["q"])):
            return {"error": "invalid comparison"}, 400
        if not ready():
            return {"error": "comparison unavailable"}, 503
        return webapp.search()

    def prepare(preferences, form):
        prepared = make_query(preferences, form)
        sq = prepared[0]
        names = [ref.name for ref in sq.engineref_list]
        if webapp.sxng_request.path == path:
            if names != ["google"] or sq.query != form.get("q") or not ready():
                raise webapp.SearxParameterException("engines", "unavailable")
            sq.engine_data.setdefault("google", {})["comparison"] = ticket
        elif "google" in names or "google" in map(str.strip, form.get("engines", "").split(",")):
            raise webapp.SearxParameterException("engines", "disabled")
        return prepared

    def collect(self, query, params):
        if self.engine.name != "google":
            return search(self, query, params)
        if params["engine_data"].get("comparison") is not ticket:
            raise ValueError("Missing comparison authorization")
        token = pending.set({"query": query})
        try:
            return search(self, query, params)
        finally:
            pending.reset(token)

    async def once(self, stream, method, url, **kwargs):
        current = pending.get()
        if current is None:
            return await call_client(self, stream, method, url, **kwargs)
        # Network.call_client reconnects after a disconnect even with retries=0.
        # Use its own client and error policy, but spend the ticket before sending.
        query = current.pop("query", None)
        parts = urlsplit(url)
        if (not query or method.upper() != "GET" or stream
                or (parts.scheme, parts.netloc, parts.path) != ("https", "www.google.com", "/search")
                or parse_qs(parts.query, keep_blank_values=True).get("q") != [query]):
            raise ValueError("Unexpected comparison request")
        check = self.extract_do_raise_for_httperror(kwargs)
        client = await self.get_client(**self.extract_kwargs_clients(kwargs))
        kwargs["allow_redirects"] = False
        response = await client.request("GET", url, **kwargs)
        checked = self.patch_response(response, check)
        # Google handles 302 as CAPTCHA. Other redirects and partial pages
        # must not become a successful comparison, even with parsable HTML.
        if response.status_code not in (200, 302):
            raise ValueError("Incomplete Google response")
        return checked

    webapp.app.add_url_rule(path, "partizan_google_compare", compare, methods=["POST"])
    webapp.get_search_query_from_webapp = prepare
    processor._search_basic = collect
    network.call_client = once
