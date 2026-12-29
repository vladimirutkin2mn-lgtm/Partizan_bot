"""Bounded public TGStat catalog reader; never a publisher or verifier.

Only a publicly documented category URL is fetched. CAPTCHA/403/rate limits
are reported; there are no anti-bot bypasses or credentialed catalog calls.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from app import telegram_search_ab as ab
from app.runtime_store import RuntimeStateStore
from app.telegram_catalog_import import MAX_CATALOG_ROWS, import_public_catalog
from app.telegram_search_surfaces import preferred_surface

TGSTAT_CATALOG_RUN_NAMESPACE = "telegram_tgstat_catalog_run"
TGSTAT_CATALOG_DAILY_CLAIM_NAMESPACE = "telegram_tgstat_catalog_daily_claim"
TGSTAT_COOLDOWN = timedelta(hours=24)
TGSTAT_MAX_HTML_BYTES = 262144
TGSTAT_MAX_RESULTS = 12

# Deliberately small semantic category map: never silently fetch a generic
# ranking unrelated to a product or infer a geographical location.
_CATEGORY_TERMS = (
    ("erotica", ("femdom", "bdsm", "fetish", "фемдом", "фетиш", "кинк", "бдсм")),
    ("tech", ("python", "developer", "programming", "software", "программи", "разработ")),
    ("business", ("startup", "founder", "business", "предприним", "стартап")),
    ("marketing", ("marketing", "маркетинг", "реклам")),
    ("education", ("education", "university", "обучен", "образован")),
)


class TGStatCatalogError(RuntimeError):
    def __init__(
        self, status: str, retry_after_seconds: int | None = None, *, retry_after_at: datetime | None = None,
    ):
        self.status = status
        self.retry_after_seconds = retry_after_seconds
        self.retry_after_at = retry_after_at
        super().__init__(status)

    @classmethod
    def from_response(cls, response: httpx.Response) -> TGStatCatalogError:
        """Keep only a known status and a parsed retry hint, never the response or raw headers."""
        code = response.status_code
        status = f"TGSTAT_HTTP_{code}" if code in {403, 429, 503} else "SOURCE_HTTP_ERROR"
        retry = response.headers.get("Retry-After", "").strip()
        if not retry or len(retry) > 64 or not retry.isascii():
            return cls(status)
        if retry.isdecimal():
            return cls(status, int(retry))
        try:
            if retry.endswith(" GMT") and retry.count(",") == 1:
                when = parsedate_to_datetime(retry)
                if when.tzinfo is None:
                    return cls(status)
            else:
                # The obsolete HTTP asctime form is implicitly UTC.
                when = datetime.strptime(retry, "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
            return cls(status, retry_after_at=when.astimezone(UTC))
        except (ValueError, TypeError, OverflowError):
            return cls(status)

    def provider_retry_at(self, received: datetime) -> datetime | None:
        if self.retry_after_seconds is None:
            return self.retry_after_at
        try:
            return received + timedelta(seconds=max(0, self.retry_after_seconds))
        except OverflowError:
            # An unrepresentable delay must not crash the search or remove the local limit.
            return None


class TGStatPublicCatalogTransport(Protocol):
    async def fetch(self, *, category: str, surface: str) -> list[dict]: ...


class _TGStatLinks(HTMLParser):
    """Extract only public TGStat peer links; never parse user rosters or messages."""

    _PEER = re.compile(r"^/(?:[a-z]{2}/)?(chat|channel)/(?:@|%40)([A-Za-z][A-Za-z0-9_]{4,31})/?$")

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: dict[str, dict] = {}
        self._current: str | None = None
        self._title: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href", "")
        parsed = urlsplit(str(href))
        if parsed.netloc and parsed.netloc.lower() not in {"tgstat.com", "www.tgstat.com"}:
            return
        match = self._PEER.fullmatch(parsed.path)
        if not match:
            return
        kind, handle = match.groups()
        if handle.casefold().endswith("bot"):
            return
        self._current = handle.casefold()
        self._title = []
        self.items.setdefault(
            self._current,
            {
                "username": handle,
                "title": handle,
                "type": "group" if kind == "chat" else "channel",
                "source_url": f"https://tgstat.com{parsed.path}",
            },
        )

    def handle_data(self, data):
        if self._current is not None:
            self._title.append(data[:120])

    def handle_endtag(self, tag):
        if tag == "a" and self._current is not None:
            title = " ".join(" ".join(self._title).split())[:160]
            if title:
                self.items[self._current]["title"] = title
            self._current = None
            self._title = []


def parse_tgstat_category_html(body: str, *, surface: str) -> list[dict]:
    if surface not in {"chats", "channels"}:
        raise ValueError("Unsupported TGStat surface")
    if len(body.encode("utf-8")) > TGSTAT_MAX_HTML_BYTES:
        raise TGStatCatalogError("RESPONSE_TOO_LARGE")
    parser = _TGStatLinks()
    parser.feed(body)
    kind = "group" if surface == "chats" else "channel"
    rows = [row for row in parser.items.values() if row["type"] == kind]
    if not rows:
        # A layout change, paywall or challenge is NOT a successful empty search.
        raise TGStatCatalogError("FORMAT_UNKNOWN")
    return rows[:MAX_CATALOG_ROWS]


class TGStatPublicCatalog:
    async def fetch(self, *, category: str, surface: str) -> list[dict]:
        valid = {item[0] for item in _CATEGORY_TERMS}
        if category not in valid or surface not in {"chats", "channels"}:
            raise ValueError("Unexpected TGStat category or surface")
        url = f"https://tgstat.com/ru/ratings/{surface}/{category}/public?sort=members"
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                follow_redirects=False,
                headers={"Accept": "text/html", "User-Agent": "PartizanCommunityResearch/1.0"},
            ) as client:
                ab.check_transport("tgstat")
                async with client.stream("GET", url) as response:
                    if response.status_code != 200:
                        raise TGStatCatalogError.from_response(response)
                    if "text/html" not in response.headers.get("Content-Type", ""):
                        raise TGStatCatalogError("FORMAT_UNKNOWN")
                    chunks = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > TGSTAT_MAX_HTML_BYTES:
                            raise TGStatCatalogError("RESPONSE_TOO_LARGE")
                        chunks.append(chunk)
            body = b"".join(chunks).decode("utf-8", errors="replace")
            return parse_tgstat_category_html(body, surface=surface)
        except httpx.RequestError as exc:
            raise TGStatCatalogError("SOURCE_UNAVAILABLE") from exc


def _category_for(product, icps) -> str | None:
    values = [
        getattr(product, "problem_or_desire", ""),
        getattr(product, "description", ""),
        getattr(product, "name", ""),
    ]
    for icp in list(icps)[:3]:
        values.extend(
            (getattr(icp, "title", ""), getattr(icp, "pain", ""), getattr(icp, "description", ""))
        )
    text = " ".join(str(value or "") for value in values).casefold()
    for category, terms in _CATEGORY_TERMS:
        if any(term in text for term in terms):
            return category
    return None


def _parse_time(value: object) -> datetime:
    try:
        result = datetime.fromisoformat(str(value))
        return result.astimezone(UTC) if result.tzinfo else result.replace(tzinfo=UTC)
    except (TypeError, ValueError, OverflowError):
        return datetime.min.replace(tzinfo=UTC)


def catalog_wait_evidence(state: dict, product_id: str, reason: str) -> dict:
    """Keep only the binding deadline and a prior response code, never raw HTTP data."""
    if (
        state.get("product_id") != product_id or state.get("source") != "TGSTAT_PUBLIC"
        or (reason not in {"NOT_DUE", "RECENT_CATALOG_NO_NEW_COMMUNITIES"}
            and state.get("status") != reason)
    ):
        return {}
    local = _parse_time(state.get("local_next_attempt_at"))
    provider = _parse_time(state.get("provider_retry_at"))
    due = _parse_time(state.get("next_attempt_at"))
    attempted = _parse_time(state.get("last_attempt_at"))
    if (due != max(local, provider) or local - attempted != TGSTAT_COOLDOWN
            or attempted.year == 1 or (state.get("provider_retry_at") and provider.year == 1)):
        return {}
    evidence = {"catalog_wait": "RETRY_AFTER" if provider > local else "PARTIZAN_24H"}
    previous = state.get("status")
    if reason == "NOT_DUE" and previous in ("TGSTAT_HTTP_403", "TGSTAT_HTTP_429", "TGSTAT_HTTP_503"):
        evidence["previous_catalog_response"] = state["status"]
    return evidence


def recent_catalog_miss(store, product, icps, *, project_id, audience_scope, surface) -> bool:
    """A duplicate-only catalog page stays valid until its original 24-hour cooldown ends."""
    key = str(product.id)
    state = store.get(TGSTAT_CATALOG_RUN_NAMESPACE, key) or {}
    checked = _parse_time(state.get("last_attempt_at"))
    now = datetime.now(UTC)
    category = _category_for(product, icps)
    expected = {"CHANNEL": "channels", "GROUP": "chats"}.get(surface)
    if (
        not project_id or not category or not audience_scope or not expected
        or state.get("project_id") != str(project_id) or state.get("product_id") != key
        or state.get("audience_scope") != audience_scope or state.get("category") != category
        or state.get("surface") != expected or state.get("source") != "TGSTAT_PUBLIC"
        or state.get("status") != "NO_NEW_COMMUNITIES" or state.get("staged_count") != 0
        or state.get("source_requests") != 1 or not now - TGSTAT_COOLDOWN < checked <= now
        or _parse_time(state.get("next_attempt_at")) != checked + TGSTAT_COOLDOWN
    ):
        return False
    claim_key = f"{key}:{checked.date().isoformat()}"
    claim = store.get(TGSTAT_CATALOG_DAILY_CLAIM_NAMESPACE, claim_key) or {}
    return claim.get("product_id") == key and claim.get("claimed_at") == state["last_attempt_at"]


class TGStatCatalogExpansion:
    """One category-page fetch per product per day, persistent and fail-closed."""

    def __init__(
        self,
        store: RuntimeStateStore,
        *,
        source: TGStatPublicCatalogTransport | None = None,
        enabled: bool = False,
    ):
        self._store = store
        self._source = source or TGStatPublicCatalog()
        self.enabled = enabled

    async def replenish(
        self, product, icps, *, confirmed_count: int | None, now=None, surface_gaps=(),
        project_id=None, audience_scope=None, trace: dict | None = None,
    ) -> dict:
        """Consult the catalog within its budget, using a count only for registry-based coverage."""
        product_id = getattr(product, "id", None)
        if not self.enabled:
            return {"status": "DISABLED", "staged_count": 0}
        if product_id is None or not icps:
            return {"status": "NO_PRODUCT", "staged_count": 0}
        if not surface_gaps and confirmed_count is not None and confirmed_count >= 3:
            return {"status": "SUFFICIENT_REGISTRY", "staged_count": 0}
        category = _category_for(product, icps)
        if category is None:
            return {"status": "NO_CATEGORY", "staged_count": 0}

        checked = now or datetime.now(UTC)
        checked = checked.astimezone(UTC) if checked.tzinfo else checked.replace(tzinfo=UTC)
        key = str(product_id)
        state = self._store.get(TGSTAT_CATALOG_RUN_NAMESPACE, key) or {}
        due = _parse_time(state.get("next_attempt_at"))
        if checked < due:
            return {"status": "NOT_DUE", "staged_count": 0}
        # Rotate across chats and channels. No fresh LLM call, no full-page crawl.
        surface = "chats" if int(state.get("attempt_number") or 0) % 2 == 0 else "channels"
        if surface_gaps:
            last = {"chats": "GROUP", "channels": "CHANNEL"}.get(state.get("surface"))
            surface = "channels" if preferred_surface(surface_gaps, last) == "CHANNEL" else "chats"
        claim_key = f"{key}:{checked.date().isoformat()}"
        window = ab.assigned(self._store, key)
        claim = {"product_id": key, "claimed_at": checked.isoformat()}
        reserved = (ab.reserve_request(
            self._store, window, "tgstat", datetime.now(UTC),
            changes=[(TGSTAT_CATALOG_DAILY_CLAIM_NAMESPACE, claim_key, None, claim)],
        ) if window else self._store.put_if_absent(TGSTAT_CATALOG_DAILY_CLAIM_NAMESPACE, claim_key, claim))
        if not reserved:
            return {"status": "ALREADY_CLAIMED", "staged_count": 0}

        local_due = checked + TGSTAT_COOLDOWN
        # A new attempt supersedes the previous failure and server timing evidence.
        state = {
            "product_id": key,
            "project_id": str(project_id) if project_id else None,
            "audience_scope": audience_scope,
            "source": "TGSTAT_PUBLIC",
            "category": category,
            "surface": surface,
            "attempt_number": int(state.get("attempt_number") or 0) + 1,
            "last_attempt_at": checked.isoformat(),
            "local_next_attempt_at": local_due.isoformat(),
            "provider_retry_at": None,
            "next_attempt_at": local_due.isoformat(),
            "status": "RUNNING",
            "staged_count": 0,
            "source_requests": 1,
        }
        self._store.put(TGSTAT_CATALOG_RUN_NAMESPACE, key, state)
        try:
            ab.require_live(self._store, window)
            candidates = await self._source.fetch(category=category, surface=surface)
            ab.require_live(self._store, window)
            if not isinstance(candidates, list):
                raise TGStatCatalogError("FORMAT_UNKNOWN")
            # Reuse source validation and the canonical alias-aware registry.
            from app.telegram_catalog_import import parse_public_catalog

            parsed = parse_public_catalog(candidates, source="tgstat-public")
            if not parsed:
                raise TGStatCatalogError("NO_VALID_COMMUNITIES")
            decisions = {} if trace is not None else None
            result = import_public_catalog(
                store=self._store,
                product_id=product_id,
                source="tgstat-public",
                communities=parsed,
                commit=True,
                max_imports=TGSTAT_MAX_RESULTS,
                decisions=decisions,
            )
            if trace is not None:
                trace.update(found=len(parsed), decisions=decisions)
            state["staged_count"] = result["registry_mutations"]
            state["status"] = "STAGED_UNVERIFIED" if state["staged_count"] else "NO_NEW_COMMUNITIES"
        except TGStatCatalogError as exc:
            state["status"] = exc.status
            retry_at = exc.provider_retry_at(checked if now is not None else datetime.now(UTC))
            if retry_at is not None:
                state["provider_retry_at"] = retry_at.isoformat()
                state["next_attempt_at"] = max(local_due, retry_at).isoformat()
        except Exception as exc:
            state["status"] = "RETRYABLE_FAILED"
            state["error_type"] = type(exc).__name__
        self._store.put(TGSTAT_CATALOG_RUN_NAMESPACE, key, state)
        if window and state["status"] not in ("RETRYABLE_FAILED", "SOURCE_UNAVAILABLE"):
            ab.finish_request(self._store, window, "tgstat", datetime.now(UTC))
        return {"status": state["status"], "staged_count": state["staged_count"]}
