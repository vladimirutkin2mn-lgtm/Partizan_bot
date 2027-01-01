"""Single-request adapters for the isolated Telegram search comparison.

The caller owns authorization, free-credit limits, the attempt ledger and
candidate validation. This module never opens result URLs or accesses Partizan
state. The raw links returned here are untrusted, in-memory inputs to normalization.
"""

from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import unquote

import httpx

SERPER_ENDPOINT = "https://google.serper.dev/search"
TAVILY_ENDPOINT = "https://api.tavily.com/search"
LIMIT = 10
_TIMEOUT = 20.0
_MAX_BYTES = 256 * 1024
_BLOCKED_CODES = {401, 402, 403, 432, 433}


def _credits(data: dict, provider: str) -> int | None:
    usage = data.get("usage")
    value = data.get("credits") if provider == "serper" else (
        usage.get("credits") if isinstance(usage, dict) else None
    )
    # Never substitute the advertised cost for an actual usage receipt.
    return value if type(value) is int and 0 <= value <= 10_000 else None


def _request(
    provider: str, query: str, language: str, api_key: str,
) -> tuple[str, dict, dict]:
    common_headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if provider == "serper":
        return (
            SERPER_ENDPOINT,
            {**common_headers, "X-API-KEY": api_key},
            {"q": query, "hl": language, "num": LIMIT},
        )
    return (
        TAVILY_ENDPOINT,
        {**common_headers, "Authorization": f"Bearer {api_key}"},
        {
            "query": query,
            "language": language,
            "filter_by_language": False,
            "search_depth": "basic",
            "topic": "general",
            "max_results": LIMIT,
            "auto_parameters": False,
            "include_answer": False,
            "include_images": False,
            "include_raw_content": False,
            "include_usage": True,
        },
    )


def _valid_input(provider: str, query: str, language: str, api_key: str) -> bool:
    return (
        provider in ("serper", "tavily")
        and language in ("ru", "en")
        and isinstance(query, str)
        and 0 < len(query) <= 256
        and query.isprintable()
        and query == query.strip()
        and isinstance(api_key, str)
        and 0 < len(api_key) <= 512
        and api_key.isascii()
        and api_key.isprintable()
        and not any(char.isspace() for char in api_key)
        and api_key not in query
    )


def _http_outcome(code: int) -> str:
    if code in _BLOCKED_CODES:
        return "BLOCKED"
    if code == 429:
        return "RATE_LIMITED"
    if code in (408, 504):
        return "TIMEOUT"
    if code >= 500:
        # The provider may already have run or billed the search.
        return "UNKNOWN"
    if 200 <= code < 300:
        return "INVALID_RESPONSE"
    return "ERROR"


def _parse_body(data: object, provider: str, api_key: str) -> tuple[list[str], int, int | None]:
    if not isinstance(data, dict):
        raise ValueError("INVALID_RESPONSE")
    if data.get("error") or data.get("detail") or data.get("success") is False:
        raise ValueError("INVALID_RESPONSE")
    row_key, url_key = ("organic", "link") if provider == "serper" else ("results", "url")
    rows = data.get(row_key)
    if not isinstance(rows, list):
        # An omitted result list is not evidence of an empty page.
        raise ValueError("INVALID_RESPONSE")
    urls: list[str] = []
    for row in rows[:LIMIT]:
        url = row.get(url_key) if isinstance(row, dict) else None
        if (
            not isinstance(url, str)
            or not 0 < len(url) <= 2048
            or not url.isprintable()
            or url != url.strip()
            or api_key in url
            or api_key in unquote(url)
        ):
            raise ValueError("INVALID_RESPONSE")
        # Preserve the provider's rank and URL, including non-Telegram URLs.
        # Do not extract nested links, snippets, titles or other response data.
        urls.append(url)
    return urls, len(rows), _credits(data, provider)


async def search(
    provider: str, query: str, language: str, api_key: str, *, transport=None,
) -> dict:
    """Execute exactly one POST, without redirects or automatic retries.

    OK/EMPTY require HTTP 200 with the expected result list. EMPTY means an
    explicit empty list, not a missing field, blocked request or parse error.
    raw_count counts positions returned by the server and may exceed the ten
    inspected positions. All unknown counts/credits remain None.
    """
    started = time.monotonic_ns()
    code: int | None = None
    credits: int | None = None

    def finish(status: str, urls=None, raw_count=None) -> dict:
        return {
            "status": status,
            "urls": [] if urls is None else urls,
            "raw_count": raw_count,
            "http_status": code,
            "credits": credits,
            "latency_ms": (time.monotonic_ns() - started) // 1_000_000,
        }

    if not _valid_input(provider, query, language, api_key):
        return finish("ERROR")
    url, headers, payload = _request(provider, query, language, api_key)
    try:
        async with asyncio.timeout(_TIMEOUT):
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(_TIMEOUT), transport=transport,
            ) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as response:
                    code = response.status_code
                    if code != 200:
                        return finish(_http_outcome(code))
                    content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                    if (
                        content_type != "application/json"
                        or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    ):
                        return finish("INVALID_RESPONSE")
                    declared = response.headers.get("Content-Length")
                    if declared is not None and (
                        not declared.isascii()
                        or not declared.isdecimal()
                        or len(declared) > 10
                        or int(declared) > _MAX_BYTES
                    ):
                        return finish("INVALID_RESPONSE")
                    body = bytearray()
                    async for part in response.aiter_bytes():
                        if len(body) + len(part) > _MAX_BYTES:
                            return finish("INVALID_RESPONSE")
                        body.extend(part)
                    if declared is not None and len(body) != int(declared):
                        return finish("INVALID_RESPONSE")
                    data = json.loads(body.decode("utf-8"))
                    if isinstance(data, dict):
                        credits = _credits(data, provider)
                    urls, count, credits = _parse_body(data, provider, api_key)
                    return finish("OK" if count else "EMPTY", urls, count)
    except (TimeoutError, httpx.TimeoutException):
        return finish("TIMEOUT")
    except httpx.RequestError:
        return finish("UNKNOWN")
    except (ValueError, RecursionError):
        return finish("INVALID_RESPONSE")
