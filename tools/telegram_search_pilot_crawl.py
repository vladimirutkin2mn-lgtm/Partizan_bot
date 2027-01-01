"""Offline snapshot pilot: compare HTTP/HTMLParser and a real Crawlee crawler.

The only server contacted is created here on 127.0.0.1 with immutable HTML snapshots.
The pilot never follows Telegram URLs or launches a browser, and has no provider keys.
"""
from __future__ import annotations

import asyncio
import re
import threading
from collections import deque
from contextlib import contextmanager
from datetime import timedelta
from html.parser import HTMLParser
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from time import monotonic_ns
from urllib.parse import urlsplit

MAX_PAGES = 10
MAX_BYTES = 256 * 1024
_PATH = re.compile(r"/(?:[A-Za-z0-9_~-]+(?:\.[A-Za-z0-9_~-]+)*(?:/|$))*", re.ASCII)
Snapshot = str | tuple[int, str]


def _prepare(pages: dict[str, Snapshot], seeds: list[str]) -> dict[str, tuple[int, bytes]]:
    """Allow only exact, unambiguous local paths; validate before opening a socket."""
    if not isinstance(pages, dict) or not 1 <= len(pages) <= MAX_PAGES:
        raise ValueError("Supply between 1 and 10 snapshots")
    normalized = {}
    for path, value in pages.items():
        if not isinstance(path, str) or not _PATH.fullmatch(path) or len(path) > 256:
            raise ValueError("Snapshot paths must be plain local absolute paths")
        if isinstance(value, str):
            status, body = 200, value
        elif isinstance(value, tuple) and len(value) == 2:
            status, body = value
        else:
            raise ValueError("Expected HTML text or a (status, HTML text) tuple")
        if type(status) is not int or not 200 <= status <= 599 or not isinstance(body, str):
            raise ValueError("Invalid snapshot response")
        payload = body.encode("utf-8")
        if len(payload) > MAX_BYTES:
            raise ValueError("Snapshot exceeds 256 KiB")
        normalized[path] = status, payload
    if not isinstance(seeds, list) or not seeds or len(seeds) > MAX_PAGES:
        raise ValueError("Supply one or more local seed paths, at most 10")
    if any(not isinstance(seed, str) or seed not in normalized for seed in seeds):
        raise ValueError("Seed outside the snapshot allowlist")
    return normalized


@contextmanager
def _local_server(snapshots: dict[str, tuple[int, bytes]]):
    calls: list[tuple[str, int]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            # Do not print raw hrefs or any supplied text.
            pass

        def do_GET(self):
            status, body = snapshots.get(self.path, (404, b""))
            calls.append((self.path, status))
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            # A fixture can represent 3xx, but no Location is ever sent.
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            thread.join()


class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for name, value in attrs:
                if name == "href" and isinstance(value, str):
                    self.links.append(value)
                    break


def _telegram_href(href: str) -> bool:
    """Filter only the source authority. The common pilot validates the link shape."""
    if not isinstance(href, str) or len(href) > 2048 or not href.isprintable():
        return False
    try:
        parsed = urlsplit(href)
        return parsed.scheme in ("https", "http") and parsed.netloc.lower() in ("t.me", "telegram.me")
    except ValueError:
        return False


def _split_links(links: list[str], allow: set[str]) -> tuple[list[str], list[str]]:
    return [link for link in links if _telegram_href(link)], [
        link for link in links if isinstance(link, str) and link in allow
    ]


def _fetch_snapshot(port: int, path: str) -> tuple[int, str]:
    # Direct connection, no environment proxy, automatic retry, redirect, cookies or credentials.
    connection = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise ValueError("Response exceeds snapshot limit")
        return response.status, body.decode("utf-8")
    finally:
        connection.close()


async def _http_walk(port, seeds, allow, statuses, found):
    queue = deque(dict.fromkeys(seeds))
    claimed = set(queue)
    while queue:
        path = queue.popleft()
        try:
            status, body = await asyncio.to_thread(_fetch_snapshot, port, path)
            statuses[path] = status
            if status != 200:
                continue
            parser = _Anchors()
            parser.feed(body)
            parser.close()
            urls, children = _split_links(parser.links, allow)
            found[path] = urls
            for child in children:
                if child not in claimed:
                    claimed.add(child)
                    queue.append(child)
        except (OSError, ValueError):
            statuses[path] = None
    return claimed


async def _crawlee_walk(port, seeds, allow, statuses, found):
    # Optional isolated dependencies, deliberately unavailable to the production worker.
    from crawlee import ConcurrencySettings
    from crawlee.configuration import Configuration
    from crawlee.crawlers import BeautifulSoupCrawler
    from crawlee.events import LocalEventManager
    from crawlee.http_clients import HttpxHttpClient
    from crawlee.storage_clients import MemoryStorageClient

    base = f"http://127.0.0.1:{port}"
    absolute = {base + path: path for path in allow}

    class LocalClient(HttpxHttpClient):
        async def crawl(self, request, **kwargs):
            if request.url not in absolute or request.method != "GET" or kwargs.get("proxy_info") is not None:
                raise ValueError("Request outside the snapshot allowlist")
            return await super().crawl(request, **kwargs)

        async def send_request(self, *_args, **_kwargs):
            # No ad-hoc fetches (including robots.txt) against copied or external pages.
            raise ValueError("Only supplied snapshot tasks may be requested")

        def stream(self, *_args, **_kwargs):
            raise ValueError("Only supplied snapshot tasks may be requested")

    client = LocalClient(
        trust_env=False, follow_redirects=False, timeout=3, http2=False,
        persist_cookies_per_session=False, header_generator=None,
    )
    crawler = BeautifulSoupCrawler(
        http_client=client, configuration=Configuration(_env_file=None, log_level="ERROR"),
        storage_client=MemoryStorageClient(), event_manager=LocalEventManager(), configure_logging=False,
        max_request_retries=0, max_session_rotations=0,
        retry_on_blocked=False, use_session_pool=False, respect_robots_txt_file=False,
        ignore_http_error_status_codes=range(400, 600),
        max_requests_per_crawl=MAX_PAGES, navigation_timeout=timedelta(seconds=3),
        concurrency_settings=ConcurrencySettings(min_concurrency=1, max_concurrency=1),
    )
    claimed = set(seeds)

    @crawler.router.default_handler
    async def handler(context):
        path = absolute[context.request.url]
        status = context.http_response.status_code
        statuses[path] = status
        if status != 200:
            return
        links = [a.get("href") for a in context.soup.find_all("a", href=True)]
        urls, children = _split_links(links, allow)
        found[path] = urls
        for child in children:
            if child not in claimed:
                claimed.add(child)
                await context.add_requests([base + child])

    @crawler.failed_request_handler
    async def failed(context, _error):
        path = absolute.get(context.request.url)
        if path is not None:
            statuses.setdefault(path, None)

    await crawler.run([base + path for path in dict.fromkeys(seeds)])
    return claimed


async def crawl_snapshot(pages: dict[str, Snapshot], seeds: list[str], *, engine: str) -> dict:
    """Return an in-memory result for a bounded graph of supplied HTML snapshots.

    `pages` is the count of actual local HTTP requests. `urls` includes raw Telegram
    href occurrences for common downstream validation, including duplicate occurrences.
    No site availability or audience verification is claimed by either engine.
    """
    prepared = _prepare(pages, seeds)
    if engine not in ("http", "crawlee"):
        raise ValueError("Unknown snapshot engine")
    start = monotonic_ns()
    statuses: dict[str, int | None] = {}
    found: dict[str, list[str]] = {}
    run_error = None
    claimed = set(seeds)
    calls: list[tuple[str, int]] = []
    try:
        with _local_server(prepared) as (port, calls):
            walk = _http_walk if engine == "http" else _crawlee_walk
            claimed = await walk(port, seeds, set(prepared), statuses, found)
    except ImportError:
        if engine != "crawlee":
            raise
        run_error = "UNAVAILABLE"
    except Exception:
        # Do not expose exception payloads, which can contain untrusted input.
        run_error = "FAILED"
    urls = [url for path in sorted(found) for url in found[path]]
    call_paths = [path for path, _ in calls]
    # Even ignored or failed responses must be visible. HTTP 200 without a parsed
    # page is a failure, not evidence of an empty page.
    page_statuses = [
        {"path": path, "http_status": status, "status": "OK" if path in found else "FAILED"}
        for path, status in calls if path in prepared
    ]
    page_statuses.extend(
        {"path": path, "http_status": status, "status": "FAILED"}
        for path, status in statuses.items() if path not in call_paths
    )
    boundary_error = (set(call_paths) - set(prepared) or len(call_paths) != len(set(call_paths))
                      or len(calls) > MAX_PAGES)
    if boundary_error:
        status = "FAILED"
        urls = []
    elif run_error == "UNAVAILABLE" and not calls:
        status = "UNAVAILABLE"
    elif run_error or any(row["status"] != "OK" for row in page_statuses) or not claimed <= set(statuses):
        status = "PARTIAL" if found else "FAILED"
    elif urls:
        status = "OK"
    else:
        status = "EMPTY"
    return {
        "status": status, "pages": len(calls), "page_statuses": page_statuses,
        "urls": urls, "latency_ms": (monotonic_ns() - start) // 1_000_000,
    }
