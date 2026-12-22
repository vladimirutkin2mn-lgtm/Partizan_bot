"""Offline tests for the bounded TGStat public catalog expansion path."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.community_first_audience_engine import (
    GROWTH_MANDATE_NAMESPACE,
    CommunityFirstAudienceIntelligenceEngine,
)
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.runtime_store import MemoryRuntimeStateStore
from app.search import OpenAIWebSearchProvider
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
    TelegramCommunityRegistry,
)
from app.telegram_tgstat_catalog import (
    TGSTAT_CATALOG_RUN_NAMESPACE,
    TGStatCatalogError,
    TGStatCatalogExpansion,
    TGStatPublicCatalog,
    _category_for,
    parse_tgstat_category_html,
)


def _product():
    return SimpleNamespace(
        id=uuid4(),
        name="FemDom",
        description="FemDom BDSM interest communities",
        problem_or_desire="Meet FemDom people",
        market="online",
        language="English",
        known_audience=["FemDom communities"],
    )


def _icp():
    return SimpleNamespace(
        id=uuid4(),
        title="FemDom people",
        description="BDSM hobbyists",
        pain="Finding FemDom discussion groups",
        trigger="Looking for community",
        alternatives=[],
    )


def _html(surface="chats"):
    kind = "chat" if surface == "chats" else "channel"
    return (
        "<html><body>"
        f'<a href="/ru/{kind}/@femdom_discussion">FemDom &amp; BDSM Discussion</a>'
        f'<a href="https://tgstat.com/ru/{kind}/@femdom_discussion">duplicate</a>'
        '<a href="/ru/chat/@unsafe_bot">bot</a>'
        '<a href="https://evil.example/ru/chat/@untrusted">external</a>'
        "</body></html>"
    )


class FakeSource:
    def __init__(self, failure=None):
        self.calls = []
        self.failure = failure

    async def fetch(self, *, category, surface):
        self.calls.append((category, surface))
        if self.failure:
            raise self.failure
        return [
            {
                "username": "femdom_discussion",
                "title": "FemDom BDSM discussion",
                "type": "group" if surface == "chats" else "channel",
                "source_url": (
                    f"https://tgstat.com/ru/"
                    f"{'chat' if surface == 'chats' else 'channel'}/@femdom_discussion"
                ),
            }
        ]


class EmptyNative:
    def __init__(self):
        self.calls = 0

    async def discover(self, *, query, known_handles):
        self.calls += 1
        return []

    async def inspect_known(self, handles):
        self.calls += 1
        return []


class PaidSpy(OpenAIWebSearchProvider):
    def __init__(self):
        self.calls = 0

    async def search(self, discovery_query, limit=5):
        self.calls += 1
        return []


def _engine(store, product, catalog, native, paid):
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(product.id),
        {"product_id": str(product.id), "status": "ACTIVE", "allowed_platforms": ["TELEGRAM"]},
    )
    engine = CommunityFirstAudienceIntelligenceEngine(
        paid,
        store=store,
        catalog_expansion=catalog,
    )
    for adapter in engine._all_adapters:
        if isinstance(adapter, CommunityFirstTelegramDiscoveryAdapter):
            adapter._research_connector = native
    return engine


def test_html_category_parser_preserves_peer_type_and_blocks_external_links():
    result = parse_tgstat_category_html(_html(), surface="chats")
    assert len(result) == 1
    assert result[0]["username"].lower() == "femdom_discussion"
    assert result[0]["type"] == "group"
    assert result[0]["source_url"] == "https://tgstat.com/ru/chat/@femdom_discussion"

    channels = parse_tgstat_category_html(_html("channels"), surface="channels")
    assert len(channels) == 1
    assert channels[0]["type"] == "channel"
    with pytest.raises(TGStatCatalogError, match="FORMAT_UNKNOWN"):
        parse_tgstat_category_html("<html><body>challenge</body></html>", surface="chats")


def test_no_category_skips_generic_or_guessed_catalog_requests():
    assert _category_for(SimpleNamespace(name="Unrelated"), []) is None
    assert _category_for(_product(), [_icp()]) == "erotica"


@pytest.mark.asyncio
async def test_disabled_source_makes_zero_calls_or_registry_writes():
    store, product = MemoryRuntimeStateStore(), _product()
    source = FakeSource()
    expander = TGStatCatalogExpansion(store, source=source, enabled=False)
    result = await expander.replenish(product, [_icp()], confirmed_count=0)
    assert result["status"] == "DISABLED"
    assert source.calls == []
    assert store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE) == []


@pytest.mark.asyncio
async def test_one_fetch_stages_unverified_then_rotates_surface_next_day():
    store, product = MemoryRuntimeStateStore(), _product()
    source = FakeSource()
    expander = TGStatCatalogExpansion(store, source=source, enabled=True)
    t = datetime(2026, 10, 18, 9, tzinfo=UTC)
    first = await expander.replenish(product, [_icp()], confirmed_count=0, now=t)
    again = await expander.replenish(
        product, [_icp()], confirmed_count=0, now=t + timedelta(hours=1)
    )
    second = await expander.replenish(
        product, [_icp()], confirmed_count=0, now=t + timedelta(hours=25)
    )

    assert first == {"status": "STAGED_UNVERIFIED", "staged_count": 1}
    assert again["status"] == "NOT_DUE"
    assert second == {"status": "NO_NEW_COMMUNITIES", "staged_count": 0}
    assert source.calls == [("erotica", "chats"), ("erotica", "channels")]
    records = TelegramCommunityRegistry(store).list_for_product(product.id)
    assert len(records) == 1
    metadata = TelegramCommunityRegistry(store).hydrate_metadata(records[0])
    assert metadata.get("community_fit_pass") is not True
    assert metadata["actionability"] == "RESEARCH_ONLY"
    assert metadata["catalog_evidence_url"].startswith("https://tgstat.com/")
    assert store.get(TGSTAT_CATALOG_RUN_NAMESPACE, str(product.id))["source_requests"] == 1


@pytest.mark.asyncio
async def test_catalog_stages_new_handles_beyond_first_twelve_known_results():
    store, product = MemoryRuntimeStateStore(), _product()
    html = "".join(f'<a href="/ru/chat/@publicgroup{i}">group {i}</a>' for i in range(20))

    class RankedSource:
        async def fetch(self, *, category, surface):
            return parse_tgstat_category_html(html, surface="chats")

    expander = TGStatCatalogExpansion(store, source=RankedSource(), enabled=True)
    start = datetime(2026, 12, 1, tzinfo=UTC)
    counts = []
    for day in range(3):
        result = await expander.replenish(
            product, [_icp()], confirmed_count=None, now=start + timedelta(days=day),
        )
        counts.append(result["staged_count"])
    assert counts == [12, 8, 0]
    assert len(TelegramCommunityRegistry(store).list_for_product(product.id)) == 20
    assert result["status"] == "NO_NEW_COMMUNITIES"


@pytest.mark.asyncio
async def test_explicit_backoff_on_throttle_survives_next_day():
    store, product = MemoryRuntimeStateStore(), _product()
    source = FakeSource(TGStatCatalogError("SOURCE_THROTTLED", 172800))
    expander = TGStatCatalogExpansion(store, source=source, enabled=True)
    at = datetime(2026, 10, 18, 9, tzinfo=UTC)
    first = await expander.replenish(product, [_icp()], confirmed_count=0, now=at)
    blocked = await expander.replenish(
        product, [_icp()], confirmed_count=0, now=at + timedelta(hours=25)
    )
    assert first["status"] == "SOURCE_THROTTLED"
    assert blocked["status"] == "NOT_DUE"
    assert len(source.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "header", "server_delay"), [
    (403, None, None),
    (429, "0", 0),
    (429, " 3600 ", 3600),
    (429, "172800", 172800),
    (503, "Thu, 24 Dec 2026 20:00:00 GMT", 172800),
    (503, "Thu Dec 24 20:00:00 2026", 172800),
    (503, "Monday, 21-Dec-26 20:00:00 GMT", -86400),
    (403, "-1", None),
    (429, "private-invalid-value", None),
    (503, "Thu, 24 Dec 2026 20:00:00 GMT, private-invalid-value", None),
    (429, "9" * 32, None),
    pytest.param(503, "7" * 5100, None, id="overlong-retry-header"),
    (502, None, None),
])
async def test_catalog_keeps_local_and_server_deadlines(monkeypatch, code, header, server_delay):
    store, product, calls = MemoryRuntimeStateStore(), _product(), []
    checked = datetime(2026, 12, 22, 20, tzinfo=UTC)
    local = checked + timedelta(hours=24)
    server = checked + timedelta(seconds=server_delay) if server_delay is not None else None
    due = max(local, server) if server else local
    expected = f"TGSTAT_HTTP_{code}" if code in {403, 429, 503} else "SOURCE_HTTP_ERROR"

    def serve(request):
        calls.append(request)
        if len(calls) == 1:
            headers = {"X-Request-ID": "private-header"}
            if header is not None:
                headers["Retry-After"] = header
            return httpx.Response(code, text="private-body", headers=headers)
        return httpx.Response(200, text=_html("channels"), headers={"Content-Type": "text/html"})

    client = httpx.AsyncClient
    monkeypatch.setattr("app.telegram_tgstat_catalog.httpx.AsyncClient",
                        lambda **kwargs: client(transport=httpx.MockTransport(serve), **kwargs))

    async def attempt(when):
        # Reopen against durable state each time, including after the UTC day boundary.
        return await TGStatCatalogExpansion(store, enabled=True).replenish(
            product, [_icp()], confirmed_count=0, now=when, surface_gaps=("CHANNEL",),
        )

    assert await attempt(checked) == {"status": expected, "staged_count": 0}
    state = store.get(TGSTAT_CATALOG_RUN_NAMESPACE, str(product.id))
    assert state["status"] == expected
    assert state["local_next_attempt_at"] == local.isoformat()
    assert state["provider_retry_at"] == (server.isoformat() if server else None)
    assert state["next_attempt_at"] == due.isoformat()
    assert "private-" not in repr(state)
    assert (await attempt(due - timedelta(seconds=1)))["status"] == "NOT_DUE"
    assert store.get(TGSTAT_CATALOG_RUN_NAMESPACE, str(product.id)) == state
    assert store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE) == []
    assert len(calls) == 1

    assert (await attempt(due))["status"] == "STAGED_UNVERIFIED"
    recovered = store.get(TGSTAT_CATALOG_RUN_NAMESPACE, str(product.id))
    assert recovered["provider_retry_at"] is None
    assert recovered["next_attempt_at"] == (due + timedelta(hours=24)).isoformat()
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_catalog_requires_sufficient_shortfall():
    store, product = MemoryRuntimeStateStore(), _product()
    source = FakeSource()
    result = await TGStatCatalogExpansion(
        store, source=source, enabled=True
    ).replenish(product, [_icp()], confirmed_count=3)
    assert result["status"] == "SUFFICIENT_REGISTRY"
    assert source.calls == []


@pytest.mark.asyncio
async def test_empty_registry_native_then_catalog_blocks_paid_web(monkeypatch):
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(
            telegram_catalog_discovery_enabled=True,
            telegram_paid_discovery_enabled=True,
        ),
    )
    store, product = MemoryRuntimeStateStore(), _product()
    source, native, paid = FakeSource(), EmptyNative(), PaidSpy()
    expander = TGStatCatalogExpansion(store, source=source, enabled=True)
    engine = _engine(store, product, expander, native, paid)
    results = await engine.discover(product, [_icp()], max_opportunities=10)

    assert results == []  # Unverified catalog leads never become executable seeds.
    assert engine.last_catalog_status == "STAGED_UNVERIFIED"
    assert paid.calls == 0
    assert native.calls == 1
    assert len(TelegramCommunityRegistry(store).list_for_product(product.id)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "FORMAT_UNKNOWN", "TGSTAT_HTTP_403", "TGSTAT_HTTP_429", "TGSTAT_HTTP_503",
])
async def test_catalog_failure_does_not_trigger_paid_fallback(monkeypatch, reason):
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(
            telegram_catalog_discovery_enabled=True,
            telegram_paid_discovery_enabled=True,
        ),
    )
    store, product = MemoryRuntimeStateStore(), _product()
    source, native, paid = FakeSource(TGStatCatalogError(reason)), EmptyNative(), PaidSpy()
    engine = _engine(
        store, product, TGStatCatalogExpansion(store, source=source, enabled=True), native, paid
    )
    assert await engine.discover(product, [_icp()]) == []
    assert engine.last_catalog_status == reason
    assert paid.calls == 0
    assert len(store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)) == 0


@pytest.mark.asyncio
async def test_disabled_growth_mandate_skips_native_catalog_and_web():
    store, product = MemoryRuntimeStateStore(), _product()
    store.put(
        GROWTH_MANDATE_NAMESPACE, str(product.id),
        {"product_id": str(product.id), "status": "ACTIVE", "allowed_platforms": []},
    )
    source, paid, native = FakeSource(), PaidSpy(), EmptyNative()
    engine = CommunityFirstAudienceIntelligenceEngine(
        paid,
        store=store,
        catalog_expansion=TGStatCatalogExpansion(store, source=source, enabled=True),
    )
    for adapter in engine._all_adapters:
        if isinstance(adapter, CommunityFirstTelegramDiscoveryAdapter):
            adapter._research_connector = native

    assert await engine.discover(product, [_icp()]) == []
    assert source.calls == []
    assert paid.calls == 0
    assert native.calls == 0


@pytest.mark.asyncio
async def test_stage_queue_marks_catalog_candidates_unverified_and_paid_blocked(monkeypatch):
    from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue

    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(
            telegram_catalog_discovery_enabled=True,
            telegram_paid_discovery_enabled=True,
        ),
    )
    store, product = MemoryRuntimeStateStore(), _product()
    native, paid = EmptyNative(), PaidSpy()
    catalog = TGStatCatalogExpansion(store, source=FakeSource(), enabled=True)
    engine = _engine(store, product, catalog, native, paid)
    assert await engine.discover(product, [_icp()]) == []
    snapshot = TelegramDiscoveryStageQueue.latest(store, product.id)
    assert snapshot["complete"] is True
    rows = {item["stage"]: item for item in snapshot["stages"]}
    assert rows["registry"]["status"] == "SKIPPED_NO_CANDIDATES"
    assert rows["native"]["status"] == "NO_FIT"
    assert rows["catalog"]["status"] == "STAGED_UNVERIFIED"
    assert rows["catalog"]["candidate_count"] == 1
    assert rows["paid"]["status"] == "NOT_APPLICABLE"
    assert paid.calls == 0


@pytest.mark.asyncio
async def test_deficit_and_periodic_search_share_the_catalog_day_claim():
    store, product, icp = MemoryRuntimeStateStore(), _product(), _icp()
    catalog_source, native, paid = FakeSource(), EmptyNative(), PaidSpy()
    catalog = TGStatCatalogExpansion(store, source=catalog_source, enabled=True)
    engine = _engine(store, product, catalog, native, paid)

    # Healthy supply triggers the periodic path; native returns no new peers.
    await engine.prospect_telegram(product, [icp])
    assert len(catalog_source.calls) == 1
    assert engine.last_catalog_status == "STAGED_UNVERIFIED"

    # A writable shortage later the same day reuses both sources' durable budgets.
    later = CommunityFirstAudienceIntelligenceEngine(
        paid, store=store, catalog_expansion=catalog, telegram_hints=["discussion"], telegram_only=True,
    )
    for adapter in later._all_adapters:
        if isinstance(adapter, CommunityFirstTelegramDiscoveryAdapter):
            adapter._research_connector = native
    await later.discover(product, [icp])

    assert len(catalog_source.calls) == 1
    assert later.last_catalog_status == "NOT_DUE"
    assert paid.calls == 0



@pytest.mark.asyncio
@pytest.mark.parametrize(("surface", "kind"), [("CHANNEL", "channels"), ("GROUP", "chats")])
async def test_production_catalog_uses_one_public_page_for_the_missing_format(monkeypatch, surface, kind):
    from app.config import Settings

    requests, store, product = [], MemoryRuntimeStateStore(), _product()
    monkeypatch.delenv("TELEGRAM_PAID_DISCOVERY_ENABLED", raising=False)
    monkeypatch.setenv("TELEGRAM_CATALOG_DISCOVERY_ENABLED", "true")
    settings = Settings(_env_file=None)
    assert settings.telegram_catalog_discovery_enabled and not settings.telegram_paid_discovery_enabled
    monkeypatch.setattr("app.community_first_audience_engine.get_settings", lambda: settings)

    def serve(request):
        requests.append(request)
        return httpx.Response(200, text=_html(kind).replace("@", "%40"),
                              headers={"Content-Type": "text/html"})

    client = httpx.AsyncClient
    monkeypatch.setattr("app.telegram_tgstat_catalog.httpx.AsyncClient",
                        lambda **kwargs: client(transport=httpx.MockTransport(serve), **kwargs))
    engine = CommunityFirstAudienceIntelligenceEngine(PaidSpy(), store=store)
    assert isinstance(engine._catalog_expansion._source, TGStatPublicCatalog)
    for expected in ("STAGED_UNVERIFIED", "NOT_DUE"):
        result = await engine._catalog_expansion.replenish(
            product, [_icp()], confirmed_count=12, surface_gaps=(surface,),
        )
        assert result["status"] == expected
    assert len(requests) == 1
    request = requests[0]
    assert str(request.url) == f"https://tgstat.com/ru/ratings/{kind}/erotica/public?sort=members"
    assert request.method == "GET" and not request.content
    assert "authorization" not in request.headers and "cookie" not in request.headers
    row, = TelegramCommunityRegistry(store).list_for_product(product.id)
    assert row["kind"] == surface and row["native_snapshot"]["handle"] == "femdom_discussion"
    assert row["native_snapshot"]["native_research_status"] == "NOT_CHECKED"
    assert not row["audience_fit"]["confirmed"]
    monkeypatch.setenv("TELEGRAM_CATALOG_DISCOVERY_ENABLED", "false")
    assert not Settings(_env_file=None).telegram_catalog_discovery_enabled
