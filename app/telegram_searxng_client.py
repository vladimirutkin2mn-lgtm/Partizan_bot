"""One private SearXNG request. Retain only public Telegram addresses and bounded diagnostics."""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from app.telegram_public_post_links import excluded_link_reason, is_community_candidate

_SEARCH = "http://searxng:8080/search"
_COMPARE = "http://searxng:8080/partizan/google-compare-no-lr"
_TIMEOUT = 8.0
_MAX_BYTES = 256 * 1024
_MAX_HANDLES = 20
_MAX_ROWS = 100
SNIPPET_LIMIT = 2048
# SearXNG interprets special query tokens before the engine and language form fields.
_TOPIC = r'"[a-zA-Zа-яА-ЯёЁ0-9][a-zA-Zа-яА-ЯёЁ0-9 ]{0,99}"'
_SITE = re.compile(
    rf'site:t\.me {_TOPIC} (?:чат|канал|группа|блог|сообщество|обсуждение|chat|channel|blog|group|'
    rf'community|discussion)|site:t\.me/s/ {_TOPIC}(?: (?:обсуждение|discussion))?'
)
_WEB = re.compile(
    rf'{_TOPIC} (?:"(?:наш телеграм|telegram community|чат участников|telegram group)"'
    r'|"t\.me" "(?:мероприятия|чат|events|group)")'
)
_TELEGRAM = re.compile(r"https://(?:t\.me|telegram\.me)/", re.I | re.ASCII)
_HANDLE = re.compile(r"[a-z][a-z0-9_]{4,31}")
_PUBLIC = re.compile(
    _TELEGRAM.pattern + rf"(?P<path>(?:s/)?{_HANDLE.pattern}(?:/[1-9][0-9]{{0,14}})?)/?"
    r"(?:[?#][^\s\\]*)?",
    re.I | re.ASCII,
)
_BOT_ACTION = re.compile(r"[?&](?:start(?:app|group|channel)?|game|attach|startattach)(?:=|&|$)", re.I)
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


@dataclass(frozen=True, slots=True)
class SearxngEvidence:
    handles: tuple[str, ...]
    result_count: int
    rows: list[dict]
    truncated: bool
    # Never mix the original search hits with the public Telegram link decisions.
    previews: list[dict] = field(default_factory=list, repr=False)
    bing_trace: dict = field(default_factory=dict, repr=False)
    google_trace: dict = field(default_factory=dict, repr=False)


def clean_trace(raw) -> dict:
    """The probe is optional. Never copy provider text, URLs or headers to storage."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in ("input_q", "request_q", "page_q"):
        if raw.get(key) in ("SAME", "DIFFERENT", "UNKNOWN"):
            out[key] = raw[key]
    if type(raw.get("correction")) is bool:
        out["correction"] = raw["correction"]
    for key, low, high in (("http_status", 100, 599), ("html_tme", 0, 10000), ("parsed_tme", 0, 10000)):
        if type(raw.get(key)) is int and low <= raw[key] <= high:
            out[key] = raw[key]
    return out


def clean_google_trace(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = clean_trace(raw)
    out.pop("correction", None)
    if type(raw.get("lr_present")) is bool:
        out["lr_present"] = raw["lr_present"]
    if raw.get("hl") in ("en", "ru"):
        out["hl"] = raw["hl"]
    origins = raw.get("origins")
    if (isinstance(origins, list) and 0 < len(origins) <= _MAX_ROWS
            and all(v in (None, "DIRECT", "GOOGLE", "QUERY", "MIXED") for v in origins)):
        out["origins"] = origins
    for key in ("html_card_tme", "parsed_count"):
        if type(raw.get(key)) is int and 0 <= raw[key] <= 10000:
            out[key] = raw[key]
    if "html_status" in raw:
        # Old adapters emitted counters without a status. A failed new probe must
        # never display partial counters (including a misleading zero) or origins.
        status = raw["html_status"]
        if (status == "OK" and out.get("http_status") == 200
                and "html_tme" in out and "html_card_tme" in out):
            out["html_status"] = status
        else:
            for key in ("html_tme", "html_card_tme", "page_q", "origins"):
                out.pop(key, None)
            if out.get("http_status") == 200 and status in ("TOO_LARGE", "PARSE_ERROR", "LINK_LIMIT"):
                out["html_status"] = status
    return out


class SearxngError(RuntimeError):
    """A public error code, without the query, response, URL or upstream error text."""

    def __init__(self, status: str, retry_after_seconds: int | None = None, *,
                 http_status: int | None = None, detail: str | None = None):
        self.bing_trace = {}
        self.google_trace = {}
        self.status = status
        self.retry_after_seconds = retry_after_seconds
        self.http_status = http_status
        self.detail = detail if detail in ("CAPTCHA", "DENIED", "RATE_LIMIT", "TIMEOUT", "OTHER") else None
        super().__init__(status)


def _retry_seconds(value: str) -> int | None:
    if not value or len(value) > 64 or not value.isascii():
        return None
    if value.isdecimal():
        return int(value) if len(value) <= 10 else None
    try:
        date = parsedate_to_datetime(value)
        return max(0, math.ceil((date - datetime.now(UTC)).total_seconds())) if date.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def _engine_error(errors: list, engine: str) -> tuple[str, str]:
    # SearXNG serializes translated pairs [engine name, reason], sometimes
    # prefixed by "Suspended: ". Do not interpret a different engine's error.
    status, detail = "ENGINE_UNAVAILABLE", "OTHER"
    for item in errors:
        if not (isinstance(item, list) and len(item) == 2 and item[0] == engine
                and isinstance(item[1], str) and len(item[1]) <= 120):
            continue
        reason = item[1].casefold()
        if re.search(r"\b(?:captcha|капча)\b", reason):
            return "ENGINE_BLOCKED", "CAPTCHA"
        if re.search(r"\b(?:401|403|forbidden|access denied|доступ запрещ[её]н)\b", reason):
            return "ENGINE_BLOCKED", "DENIED"
        if re.search(r"\b(?:429|too many requests|rate limit(?:ed)?|слишком много запросов)\b", reason):
            status, detail = "ENGINE_RATE_LIMITED", "RATE_LIMIT"
        elif detail == "OTHER" and re.search(
            r"\b(?:timeout|timed out|таймаут|время ожидания истекло)\b", reason,
        ):
            detail = "TIMEOUT"
    return status, detail


async def _read(response: httpx.Response, engine: str, trace=None, *, expected=None) -> dict:
    if response.status_code != 200:
        codes = {401: "BLOCKED", 403: "BLOCKED", 429: "RATE_LIMITED"}
        status = codes.get(response.status_code, "UNAVAILABLE")
        raise SearxngError(status, _retry_seconds(response.headers.get("Retry-After", "").strip()))
    if (
        response.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json"
        or response.headers.get("Content-Encoding", "identity").lower() != "identity"
    ):
        raise SearxngError("INVALID_RESPONSE")
    length = response.headers.get("Content-Length")
    if length is not None:
        if not length.isascii() or not length.isdecimal():
            raise SearxngError("INVALID_RESPONSE")
        if len(length) > 10 or int(length) > _MAX_BYTES:
            raise SearxngError("RESPONSE_TOO_LARGE")
    body = bytearray()
    async for part in response.aiter_bytes():
        if len(body) + len(part) > _MAX_BYTES:
            raise SearxngError("RESPONSE_TOO_LARGE")
        body.extend(part)
    if length is not None and len(body) != int(length):
        raise SearxngError("INVALID_RESPONSE")
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise SearxngError("INVALID_RESPONSE") from None
    if not isinstance(data, dict) or "error" in data or not isinstance(data.get("results"), list):
        raise SearxngError("INVALID_RESPONSE")
    # This is a single-engine request. Even a 200 response can report a suspended engine.
    if not isinstance(data.get("unresponsive_engines"), list):
        raise SearxngError("INVALID_RESPONSE")
    if trace is not None:
        if engine == "google":
            trace.update(clean_google_trace(data.get("google_trace")))
        else:
            trace.update(clean_trace(data.get("bing_trace")))
        echo = data.get("query")
        trace["input_q"] = ("SAME" if echo == expected else
                            "DIFFERENT" if isinstance(echo, str) and echo else "UNKNOWN")
    if data["unresponsive_engines"]:
        status, detail = _engine_error(data["unresponsive_engines"], engine)
        raise SearxngError(
            status, _retry_seconds(response.headers.get("Retry-After", "").strip()), detail=detail,
        )
    return data


def _external(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = parsed.netloc.lower()
    return bool(
        url.lower().startswith("https://") and _HOST.fullmatch(host)
        and not re.search(r"(?:^|\.)(?:t\.me|telegram\.me|tgstat)(?:\.|$)", host)
    )


def _address(url: str) -> tuple[str, str | None, str | None]:
    """Strip query/fragment even from accepted URLs. Never return a URL for rejected inputs."""
    if not _TELEGRAM.match(url):
        return ("NOT_TELEGRAM" if _external(url) else "INVALID"), None, None
    path = url.split("/", 3)[3].split("?", 1)[0].split("#", 1)[0].lower().removeprefix("s/")
    if excluded_link_reason(path) == "private":
        return "PRIVATE", None, None
    handle = path.partition("/")[0]
    if not _HANDLE.fullmatch(handle):
        return "INVALID", None, None
    if _BOT_ACTION.search(url) or handle.endswith("bot"):
        return "BOT", None, None
    if not is_community_candidate(handle) or handle in {"oauth", "auction"}:
        return "SERVICE", None, None
    match = _PUBLIC.fullmatch(url)
    if not match or "__" in handle or handle.endswith("_"):
        return "INVALID", None, None
    return "CANDIDATE", handle, "https://t.me/" + match["path"].lower()


def _invalid_url_issue(url: str) -> str:
    """Describe the rejected SearXNG value without following or persisting any part of it."""
    if len(url) > 2048:
        return "TOO_LONG"
    if not url.isprintable():
        return "CONTROL"
    if url != url.strip() or "\\" in url or " " in url:
        return "SEPARATOR"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "AUTHORITY"
    # Relative /url?... can come back from SearXNG as http:///url?...
    # Describe only the shape. Neither the provider nor the destination is proven.
    if not parts.netloc and parts.path == "/url":
        keys = {pair.partition("=")[0] for pair in parts.query.split("&")}
        if "url" in keys and "q" not in keys:
            return "WRAPPER_URL"
        if "q" in keys and "url" not in keys:
            return "WRAPPER_Q"
        return "WRAPPER"
    if not parts.scheme:
        return "NO_SCHEME"
    if parts.scheme not in ("https", "http"):
        return "SCHEME"
    if not parts.netloc:
        return "NO_HOST"
    if parts.scheme == "http":
        return "HTTP_TELEGRAM" if parts.netloc.lower() in ("t.me", "telegram.me") else "HTTP"
    if parts.netloc.lower() not in ("t.me", "telegram.me"):
        return "AUTHORITY"
    path = parts.path.lower().removeprefix("/").removeprefix("s/")
    handle = path.partition("/")[0]
    if not _HANDLE.fullmatch(handle) or "__" in handle or handle.endswith("_"):
        return "HANDLE"
    return "PATH"


def public_handle(url: object) -> str | None:
    """On the read path accept only the exact canonical form emitted on the write path."""
    if not isinstance(url, str) or len(url) > 64:
        return None
    _, handle, public = _address(url)
    return handle if url == public else None


def _add(dest: dict, rank: int, url: str) -> dict:
    reason, handle, public = _address(url)
    item = {"rank": rank, "reason": reason}
    if handle:
        item["url"] = public
        if handle in dest:
            item["reason"] = "DUPLICATE"
        elif len(dest) >= _MAX_HANDLES:
            item["reason"] = "LIMIT"
        else:
            dest[handle] = item
    return item


def _bounded_rows(rows: list[dict]) -> list[dict]:
    # A web result can cite several addresses. Preserve every selected address,
    # then one entry per remaining rank before any extra citations.
    if len(rows) <= _MAX_ROWS:
        return rows
    keep = {i for i, item in enumerate(rows) if item["reason"] == "CANDIDATE"}
    covered = {rows[i]["rank"] for i in keep}
    for i, item in enumerate(rows):
        if item["rank"] not in covered and len(keep) < _MAX_ROWS:
            keep.add(i)
            covered.add(item["rank"])
    for i in range(_MAX_ROWS):
        if len(keep) == _MAX_ROWS:
            break
        keep.add(i)
    return [rows[i] for i in sorted(keep)]


def snippet_links(content: object):
    """Whole tokens only. A redirect URL containing a Telegram link is not a referral."""
    if not isinstance(content, str) or len(content) > SNIPPET_LIMIT:
        return
    for token in content.split():
        token = token.strip("()[]{}«»\"'.,;:")
        if _TELEGRAM.match(token):
            yield token


def _extract(data: dict, *, web: bool, capture: bool = False, google: bool = False) -> SearxngEvidence:
    direct, snippets, rows = {}, {}, []
    results = data["results"]
    for rank, row in enumerate(results[:_MAX_ROWS], 1):
        url = row.get("url") if isinstance(row, dict) else None
        if len(direct) == _MAX_HANDLES:
            # The existing search stops here. Uninspected rows cannot invalidate it.
            item = {"rank": rank, "reason": "LIMIT"}
            if isinstance(url, str) and len(url) <= 2048 and url.isprintable():
                _, _, public = _address(url)
                if public:
                    item["url"] = public
            rows.append(item)
            continue
        if not isinstance(url, str) or not url:
            raise SearxngError("INVALID_RESPONSE")
        if len(url) > 2048 or not url.isprintable():
            rows.append({"rank": rank, "reason": "INVALID"})
        elif web and _external(url):
            for token in snippet_links(row.get("content")):
                rows.append(_add(snippets, rank, token))
            if not rows or rows[-1]["rank"] != rank:
                rows.append({"rank": rank, "reason": "NO_PUBLIC_LINK"})
        else:
            rows.append(_add(direct, rank, url))
        if google and capture and not web and rows[-1]["reason"] == "INVALID":
            rows[-1]["url_issue"] = _invalid_url_issue(url)

    # A later direct hit wins over an earlier snippet, including in the evidence.
    for handle, item in snippets.items():
        if handle in direct:
            item["reason"] = "DUPLICATE"
        elif len(direct) >= _MAX_HANDLES:
            item["reason"] = "LIMIT"
        else:
            direct[handle] = item
    previews = []
    if capture:
        # The private formatter reuses this module's Telegram URL checks.
        from app.telegram_searxng_preview import capture_preview, rejected_preview

        try:
            invalid = {item["rank"] for item in rows if "url_issue" in item}
            previews = [
                rejected_preview(row, i) if i in invalid else capture_preview(row, i)
                for i, row in enumerate(results[:_MAX_ROWS], 1)
            ]
        except Exception:
            # An optional excerpt failure must not discard the already selected communities.
            # Do not log untrusted response data or substitute an empty search result.
            previews = []
    return SearxngEvidence(
        handles=tuple(direct), result_count=len(results), rows=_bounded_rows(rows),
        truncated=len(rows) > _MAX_ROWS or len(results) > _MAX_ROWS,
        previews=previews,
    )


class SearxngClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport

    async def search(self, *, query: str, language: str, engine: str) -> tuple[str, ...]:
        page = await self.search_with_evidence(query=query, language=language, engine=engine)
        return page.handles

    async def search_with_evidence(
        self, *, query: str, language: str, engine: str, capture: bool = False,
    ) -> SearxngEvidence:
        web = isinstance(query, str) and bool(_WEB.fullmatch(query))
        if (
            not isinstance(query, str) or not (web or _SITE.fullmatch(query))
            or language not in ("ru", "en") or engine not in ("duckduckgo", "bing")
        ):
            raise ValueError("Invalid search parameters")
        return await self._fetch(query, language, engine, web=web, capture=capture)

    async def google_comparison(self, query: str, language: str) -> SearxngEvidence:
        """Only for a revalidated pilot site query, outside the normal engine allowlist."""
        if not isinstance(query, str) or not _SITE.fullmatch(query) or language not in ("ru", "en"):
            raise ValueError("Invalid comparison")
        return await self._fetch(query, language, "google", web=False, capture=True)

    async def _fetch(self, query, language, engine, *, web, capture):
        # Adding categories=general here would also invoke the other engines in that category.
        data = {"q": query, "language": language, "engines": engine, "pageno": "1", "format": "json"}
        trace = {} if engine == "google" else None
        if capture and engine == "bing":
            data["engine_data-bing-trace"] = "1"
            trace = {}
        endpoint = _COMPARE if engine == "google" else _SEARCH
        http_status = None
        try:
            async with asyncio.timeout(_TIMEOUT), httpx.AsyncClient(
                transport=self._transport, trust_env=False, follow_redirects=False, timeout=_TIMEOUT,
                headers={
                    "Accept": "application/json", "Accept-Encoding": "identity", "Accept-Language": "en",
                },
            ) as client, client.stream("POST", endpoint, data=data) as response:
                http_status = response.status_code
                payload = await _read(response, engine, trace, expected=query)
                if engine == "google" and (payload.get("query") != query or any(
                    not isinstance(row, dict) or row.get("engine") != engine for row in payload["results"]
                )):
                    raise SearxngError("INVALID_RESPONSE")
                evidence = _extract(payload, web=web, capture=capture, google=engine == "google")
                if engine == "google":
                    return replace(evidence, google_trace=clean_google_trace(trace))
                return replace(evidence, bing_trace=clean_trace(trace)) if trace else evidence
        except SearxngError as exc:
            if engine == "google":
                exc.google_trace = clean_google_trace(trace)
            else:
                exc.bing_trace = clean_trace(trace)
            exc.http_status = http_status
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise SearxngError("TIMEOUT", http_status=http_status) from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise SearxngError("UNAVAILABLE", http_status=http_status) from None
