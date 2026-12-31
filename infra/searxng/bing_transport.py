"""Private adapters for pinned SearXNG 83df62b08.

Observe opt-in Bing requests without changing the engine's network policy.
Google comparisons require a separate, single-attempt route.
"""

import base64
import json
import re
from contextvars import ContextVar
from threading import Lock
from urllib.parse import parse_qs, unquote_plus, urlsplit

# Mirror Partizan's narrow site-query allowlist inside the isolated container.
_TOPIC = r'"[a-zA-Zа-яА-ЯёЁ0-9][a-zA-Zа-яА-ЯёЁ0-9 ]{0,99}"'
_SITE = re.compile(
    rf'site:t\.me {_TOPIC} (?:чат|канал|группа|блог|сообщество|обсуждение|chat|channel|blog|group|'
    rf'community|discussion)|site:t\.me/s/ {_TOPIC}(?: (?:обсуждение|discussion))?'
)
_MAX_BODY = 2 * 1024 * 1024
_MAX_LINKS = 10_000
_CORRECTIONS = {"b_spelling", "b_spell", "b_misspell", "b_didyoumean"}
_GOOGLE_SEARCH = ("https", "www.google.com", "/search")
_GOOGLE_REDIRECTS = ("/url?", "https://www.google.com/url?")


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

    def trace(self, results):
        return self.summary


def _with_trace(original, key, capture):
    if isinstance(capture, _Capture) and capture.summary:
        try:
            data = json.loads(original)
            data[key] = capture.trace(data.get("results"))
            return json.dumps(data)
        except Exception:
            pass
    return original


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
        return _with_trace(original, "bing_trace", capture)

    webapp.get_search_query_from_webapp = prepare
    processor._search_basic = collect
    network.patch_response = receive
    webapp.webutils.get_json_response = serialize


def _google_telegram(href):
    """Count Google referrals, not arbitrary third-party links containing a q parameter."""
    if not isinstance(href, str) or len(href) > 8192:
        return False
    if href.startswith(_GOOGLE_REDIRECTS):
        try:
            values = parse_qs(urlsplit(href).query, keep_blank_values=True, max_num_fields=64).get("q", [])
        except ValueError:
            return False
        return len(values) == 1 and _telegram(values[0])
    return _telegram(href)


def _record_origin(origins, card, href):
    """Mirror the pinned engine's first title and unwrap_google_url for matched cards only."""
    if len(href) > 8192:
        return
    title = next((s for s in card.iter("span") if "CVA68e" in (s.get("class") or "")), None)
    if title is None or not any(text.strip() for text in title.itertext()):
        return
    try:
        # The engine follows the first nonempty q on *any* host. Only an
        # unambiguous Google wrapper counts as a Google referral.
        target = parse_qs(urlsplit(href).query, max_num_fields=64).get("q", [""])[0]
    except ValueError:
        return
    if target.startswith("http"):
        kind = "GOOGLE" if href.startswith(_GOOGLE_REDIRECTS) and _google_telegram(href) else "QUERY"
    else:
        target, kind = href, "DIRECT"
    if _telegram(target):
        origins[target] = kind if origins.get(target, kind) == kind else "MIXED"


def _google_page(capture, dom):
    # A fresh tree from the original body. Count card destinations before the
    # pinned engine discards cards without titles. Other anchors are separate.
    values = []
    origins = {}
    links = cards = 0
    for node in dom.iter():
        if node.get("name") == "q":
            if node.tag == "input" and node.get("value") is not None:
                values.append(node.get("value"))
            elif node.tag == "textarea" and node.text is not None:
                values.append(node.text)
        if node.tag == "a":
            links += _google_telegram(node.get("href"))
            if links > _MAX_LINKS:
                return {"html_status": "LINK_LIMIT"}
        if node.tag == "div" and "zMzFAb" in (node.get("class") or ""):
            for anchor in node.iter("a"):
                href = anchor.get("href")
                if href is not None and "fuLhoc" in (anchor.get("class") or ""):
                    cards += _google_telegram(href)
                    _record_origin(origins, node, href)
                    if cards > _MAX_LINKS or len(origins) > _MAX_LINKS:
                        return {"html_status": "LINK_LIMIT"}
                    break
    capture.origins = origins
    return {
        "html_status": "OK", "page_q": _same(values, capture.phrase),
        "html_tme": links, "html_card_tme": cards,
    }


def _observe_google(capture, response, rows, engine):
    status = response.status_code
    if type(status) is not int or not 100 <= status <= 599:
        return {}
    result = {"http_status": status}
    try:
        # EFFECTIVE_URL, not the request we intended to send.
        url = urlsplit(response.url)
        if (url.scheme, url.netloc, url.path) == _GOOGLE_SEARCH:
            args = parse_qs(url.query, keep_blank_values=True, max_num_fields=64)
            result.update(request_q=_same(args.get("q", []), capture.phrase), lr_present="lr" in args)
            if args.get("hl") in (["en"], ["ru"]):
                result["hl"] = args["hl"][0]
    except (TypeError, ValueError):
        pass
    if status != 200:
        return result
    if isinstance(rows, list) and len(rows) <= _MAX_LINKS:
        # EngineResults contains typed MainResults plus legacy suggestion dictionaries.
        urls = [row.get("url") if isinstance(row, dict) else getattr(row, "url", None) for row in rows]
        result.update(parsed_count=sum(bool(url) for url in urls), parsed_tme=sum(map(_telegram, urls)))
    try:
        if len(response.content) > _MAX_BODY:
            result["html_status"] = "TOO_LARGE"
        else:
            # Use the pinned Google parser's XML declaration handling on a separate tree.
            result.update(_google_page(capture, engine.response_dom(response)))
    except Exception:
        # A broken or missing DOM must not turn into a zero or erase transport evidence.
        result["html_status"] = "PARSE_ERROR"
    return result


class _Comparison(_Capture):
    def __init__(self, phrase):
        super().__init__(phrase)
        self.ticket = Lock()  # One acquisition for this query, even if dispatched twice.
        self.origins = {}

    def trace(self, results):
        # SearXNG can reorder and merge results. Join on exact output URL,
        # leaving all source addresses inside this request's private lookup.
        if self.origins and isinstance(results, list):
            labels = [
                self.origins.get(row["url"]) if isinstance(row, dict)
                and isinstance(row.get("url"), str) else None
                for row in results[:100]
            ]
            if any(labels):
                return {**self.summary, "origins": labels}
        return self.summary


def install_google(webapp, processor, network, processors):
    """A dedicated, one-call path. A stale image has no such route and cannot fall back."""
    path = "/partizan/google-compare-no-lr"
    make_query = webapp.get_search_query_from_webapp
    search = processor._search_basic
    call_client = network.call_client
    render = webapp.webutils.get_json_response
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
            sq.engine_data.setdefault("google", {})["comparison"] = _Comparison(form["q"])
        elif "google" in names or "google" in map(str.strip, form.get("engines", "").split(",")):
            raise webapp.SearxParameterException("engines", "disabled")
        return prepared

    def collect(self, query, params):
        if self.engine.name != "google":
            return search(self, query, params)
        capture = params["engine_data"].get("comparison")
        if (not isinstance(capture, _Comparison) or query != capture.phrase
                or not capture.ticket.acquire(blocking=False)):
            raise ValueError("Missing comparison authorization")
        slot = {"query": query, "reply": None}
        token = pending.set(slot)
        rows = None
        try:
            rows = search(self, query, params)
            return rows
        finally:
            pending.reset(token)
            response = slot.pop("reply")
            if response is not None:
                try:
                    capture.summary = _observe_google(capture, response, rows, self.engine)
                except Exception:
                    pass

    def serialize(sq, rc):
        original = render(sq, rc)
        capture = sq.engine_data.get("google", {}).get("comparison")
        return _with_trace(original, "google_trace", capture)

    async def once(self, stream, method, url, **kwargs):
        current = pending.get()
        if current is None:
            return await call_client(self, stream, method, url, **kwargs)
        # Network.call_client reconnects after a disconnect even with retries=0.
        # Use its own client and error policy, but spend the ticket before sending.
        query = current.pop("query", None)
        parts = urlsplit(url)
        if (not query or method.upper() != "GET" or stream or kwargs.get("params")
                or (parts.scheme, parts.netloc, parts.path) != _GOOGLE_SEARCH
                or parse_qs(parts.query, keep_blank_values=True, max_num_fields=64).get("q") != [query]):
            raise ValueError("Unexpected comparison request")
        # Remove only the language restriction. Preserve the exact q encoding,
        # interface language, blank values, and both adtest entries in order.
        filtered = "&".join(
            part for part in parts.query.split("&") if unquote_plus(part.partition("=")[0]) != "lr"
        )
        url = parts._replace(query=filtered).geturl()
        check = self.extract_do_raise_for_httperror(kwargs)
        client = await self.get_client(**self.extract_kwargs_clients(kwargs))
        kwargs["allow_redirects"] = False
        response = await client.request("GET", url, **kwargs)
        if "reply" in current:
            current["reply"] = response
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
    webapp.webutils.get_json_response = serialize
