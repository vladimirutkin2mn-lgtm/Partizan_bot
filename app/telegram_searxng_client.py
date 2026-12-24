"""One private SearXNG request. Only public Telegram handles leave this boundary."""

from __future__ import annotations

import asyncio
import json
import math
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

from app.telegram_public_post_links import is_community_candidate

_SEARCH = "http://searxng:8080/search"
_TIMEOUT = 8.0
_MAX_BYTES = 256 * 1024
_MAX_HANDLES = 20
# SearXNG interprets special query tokens before the engine and language form fields.
_TOPIC = r'"[a-zA-Zа-яА-ЯёЁ0-9][a-zA-Zа-яА-ЯёЁ0-9 ]{0,99}"'
_SITE = re.compile(
    rf'site:t\.me {_TOPIC} (?:чат|канал|группа|блог|сообщество|обсуждение|chat|channel|blog|group|'
    rf'community|discussion)|site:t\.me/s/ {_TOPIC}(?: (?:обсуждение|discussion))?'
)
_WEB = re.compile(rf'{_TOPIC} "(?:наш телеграм|telegram community|чат участников|telegram group)"')
_PUBLIC = re.compile(
    r"https://(?:t\.me|telegram\.me)/(?:s/)?([a-z][a-z0-9_]{4,31})(?:/[1-9][0-9]{0,14})?/?"
    r"(?:[?#][^\s\\]*)?",
    re.I | re.ASCII,
)
_BOT_ACTION = re.compile(r"[?&](?:start(?:app|group|channel)?|game|attach|startattach)(?:=|&|$)", re.I)
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


class SearxngError(RuntimeError):
    """A public error code, without the query, response, URL or upstream error text."""

    def __init__(self, status: str, retry_after_seconds: int | None = None):
        self.status = status
        self.retry_after_seconds = retry_after_seconds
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


def _engine_error(errors: list, engine: str) -> str:
    # SearXNG serializes translated pairs [engine name, reason], sometimes
    # prefixed by "Suspended: ". Do not interpret a different engine's error.
    status = "ENGINE_UNAVAILABLE"
    for item in errors:
        if not (isinstance(item, list) and len(item) == 2 and item[0] == engine
                and isinstance(item[1], str) and len(item[1]) <= 120):
            continue
        reason = item[1].casefold()
        if re.search(r"\b(?:401|403|captcha|капча|forbidden|access denied|доступ запрещ[её]н)\b", reason):
            return "ENGINE_BLOCKED"
        if re.search(r"\b(?:429|too many requests|rate limit(?:ed)?|слишком много запросов)\b", reason):
            status = "ENGINE_RATE_LIMITED"
    return status


async def _read(response: httpx.Response, engine: str) -> dict:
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
    if data["unresponsive_engines"]:
        raise SearxngError(
            _engine_error(data["unresponsive_engines"], engine),
            _retry_seconds(response.headers.get("Retry-After", "").strip()),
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


def _extract(data: dict, *, web: bool) -> tuple[str, ...]:
    direct, snippets = {}, {}
    for row in data["results"][:100]:
        if not isinstance(row, dict) or not isinstance(row.get("url"), str) or not row["url"]:
            raise SearxngError("INVALID_RESPONSE")
        url = row["url"]
        if len(url) > 2048 or not url.isprintable():
            continue
        if web and _external(url):
            content = row.get("content")
            if isinstance(content, str) and len(content) <= 2048:
                # Whole tokens only. A redirect URL containing a Telegram link is not a referral.
                for token in content.split():
                    _add(snippets, token.strip("()[]{}«»\"'.,;:"))
        else:
            _add(direct, url)
        if len(direct) == _MAX_HANDLES:
            break
    return tuple(direct | snippets)[:_MAX_HANDLES]


def _add(dest: dict, url: str) -> None:
    match = _PUBLIC.fullmatch(url)
    if not match or _BOT_ACTION.search(url) or len(dest) >= _MAX_HANDLES:
        return
    handle = match[1].lower()
    if (
        is_community_candidate(handle) and handle not in {"oauth", "auction"}
        and "__" not in handle and not handle.endswith("_")
    ):
        dest[handle] = None


class SearxngClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport

    async def search(self, *, query: str, language: str, engine: str) -> tuple[str, ...]:
        web = isinstance(query, str) and bool(_WEB.fullmatch(query))
        if (
            not isinstance(query, str) or not (web or _SITE.fullmatch(query))
            or language not in ("ru", "en") or engine not in ("duckduckgo", "bing")
        ):
            raise ValueError("Invalid search parameters")
        # Adding categories=general here would also invoke the other engines in that category.
        data = {"q": query, "language": language, "engines": engine, "pageno": "1", "format": "json"}
        try:
            async with asyncio.timeout(_TIMEOUT), httpx.AsyncClient(
                transport=self._transport, trust_env=False, follow_redirects=False, timeout=_TIMEOUT,
                headers={
                    "Accept": "application/json", "Accept-Encoding": "identity", "Accept-Language": "en",
                },
            ) as client, client.stream("POST", _SEARCH, data=data) as response:
                return _extract(await _read(response, engine), web=web)
        except (TimeoutError, httpx.TimeoutException):
            raise SearxngError("TIMEOUT") from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise SearxngError("UNAVAILABLE") from None
