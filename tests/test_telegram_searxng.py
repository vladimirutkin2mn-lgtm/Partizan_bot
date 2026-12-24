"""Offline scheduler, project permissions and the free Telegram pipeline."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from test_autonomous_opportunity_refresh import _mandate

from app.community_first_audience_engine import CommunityFirstAudienceIntelligenceEngine
from app.product_revisions import product_revision
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, SearxngExpansion
from app.telegram_searxng_client import SearxngClient, SearxngError

NOW = datetime(2026, 12, 24, 23, 59, tzinfo=UTC)
GAPS = ("CHANNEL", "GROUP")
SIX = timedelta(hours=6)


def _active(store, *, name="Books", languages=("ru", "en"), titles=("Клуб книг", "Readers")):
    mandate = _mandate()
    project = uuid4()
    key = str(mandate.product_id)
    store.put("growth_mandate", key, {
        **mandate.model_dump(mode="json"), "allowed_actions": ["COMMENT", "REPLY"],
    })
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": key, "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 123})
    product = SimpleNamespace(
        id=mandate.product_id, name=name, status="CONFIRMED", telegram_search_languages=list(languages),
        language="Russian", description="Customer details", known_audience=["phone 55555"],
    )
    profile = dict(vars(product), id=key)
    profile["revision_id"] = product_revision(profile)
    store.put("product_intake", key, {"product": profile})
    store.put("icp_generation", key, {
        "product_id": key, "icps": [
            {"title": title, "pain": "secret content", "product_id": key} for title in titles
        ],
        "product_revision_id": profile["revision_id"],
    })
    return product, project


@pytest.fixture
def store():
    return MemoryRuntimeStateStore()


def _service(store, **kwargs):
    client = SimpleNamespace(search=AsyncMock(**kwargs))
    return SearxngExpansion(store, enabled=True, client=client), client.search


async def test_result_is_limited_to_unverified_new_nonrestricted_handles(store):
    product, project = _active(store)
    TelegramCommunityRestrictionMemory(store).remember(project, "blocked_club", reason="NO_WRITE_ACCESS")
    registry = TelegramCommunityRegistry(store)
    registry.stage_public_handle_if_new(
        product_id=product.id, handle="known_club", title="Known", kind="CHANNEL", metadata={},
    )
    service, search = _service(store, return_value=(
        "known_club", "blocked_club", "book_group", "books_daily", "novel_club", "more_books",
    ))
    result = await service.replenish(product, surface_gaps=GAPS, now=NOW)
    assert result["status"] == "STAGED_UNVERIFIED" and result["attempted"]
    assert (result["found_count"], result["staged_count"]) == (6, 3)
    assert search.await_count == 1
    rows = registry.list_for_product(product.id)
    new = [row for row in rows if row["metadata"].get("source_type") == "SEARXNG"]
    assert len(rows) == 4
    assert {row["metadata"]["handle"] for row in new} == {"book_group", "books_daily", "novel_club"}
    for row in new:
        meta = row["metadata"]
        assert row["kind"] == "UNKNOWN"
        assert meta["audience_decision"] == "UNKNOWN" and meta["native_research_status"] == "NOT_CHECKED"
        assert meta["actionability"] == "RESEARCH_ONLY" and not meta["publisher_permission_verified"]
        assert not meta["action_target_url"] and not meta["community_fit_pass"]
    search.return_value = ("known_club", "blocked_club", "books_daily")
    again = await service.replenish(product, surface_gaps=GAPS, now=NOW + SIX)
    assert again["status"] == "NO_NEW_COMMUNITIES" and again["staged_count"] == 0
    assert len(registry.list_for_product(product.id)) == 4


async def test_request_rotation_uses_one_engine_and_only_short_topics(store):
    product, _ = _active(store)
    requests = []

    def respond(request):
        params = parse_qs(request.content.decode())
        requests.append((params["q"][0], params["language"][0], params["engines"][0]))
        return httpx.Response(200, json={"results": [], "unresponsive_engines": []})

    service = SearxngExpansion(store, enabled=True, client=SearxngClient(httpx.MockTransport(respond)))
    for i in range(12):
        result = await service.replenish(product, surface_gaps=GAPS, now=NOW + i * SIX)
        assert result["surface"] == GAPS[i % 2]
        assert result["status"] == "NO_PUBLIC_LINKS" and result["found_count"] == 0
        before = NOW + (i + 1) * SIX - timedelta(seconds=1)
        early = await service.replenish(product, surface_gaps=GAPS, now=before)
        assert early["status"] == "NOT_DUE" and not early["attempted"]
    assert len(requests) == len(set(requests)) == 12
    assert requests[:4] == [
        ('site:t.me "Books" канал', "ru", "duckduckgo"), ('site:t.me "Books" чат', "ru", "bing"),
        ('site:t.me "Books" channel', "en", "bing"), ('site:t.me "Books" chat', "en", "duckduckgo"),
    ]
    assert any('"наш телеграм"' in query for query, *_ in requests)
    assert any('"telegram group"' in query for query, *_ in requests)
    assert all(word not in str(requests) for word in ("Customer", "secret", "55555"))
    assert "Books" not in str(store.get(SEARXNG_RUN, str(product.id)))


@pytest.mark.parametrize("block", [
    "disabled", "sufficient", "paused", "archived", "offline", "mixed", "wrong_product", "stale",
    "unconfirmed", "languages", "mandate", "duplicate", "no_allowed_surface", "no_topic",
])
async def test_no_request_or_claim_without_permission_and_safe_topic(store, block):
    product, project = _active(store, name="https://example.org", titles=("secret passcode", "@someone"))
    service, search = _service(store, return_value=())
    key = str(product.id)
    gaps = GAPS
    if block == "disabled":
        service.enabled = False
    elif block == "sufficient":
        gaps = ()
    elif block == "paused":
        store.put("customer_telegram_automation_authorization", str(project), {"status": "PAUSED"})
    elif block == "archived":
        row = store.get("customer_acquisition_projects", str(project))
        store.put("customer_acquisition_projects", str(project), {**row, "status": "ARCHIVED"})
    elif block == "offline":
        store.put("customer_telegram_connection", str(project), {"status": "EXPIRED"})
    elif block in {"wrong_product", "stale"}:
        field = "product_id" if block == "wrong_product" else "product_revision_id"
        store.put("icp_generation", key, {**store.get("icp_generation", key), field: "wrong"})
    elif block == "mixed":
        icps = store.get("icp_generation", key)
        icps["icps"].append({"product_id": str(uuid4()), "title": "Foreign"})
        store.put("icp_generation", key, icps)
    elif block == "unconfirmed":
        profile = store.get("product_intake", key)["product"]
        store.put("product_intake", key, {"product": {**profile, "status": "DRAFT"}})
    elif block == "languages":
        product.telegram_search_languages = ["en"]
    elif block == "mandate":
        store.put("growth_mandate", key, {})
    elif block == "duplicate":
        other = str(uuid4())
        store.put("customer_acquisition_projects", other, {"id": other, "product_id": key})
    elif block == "no_allowed_surface":
        gaps = ("GROUP",)
        store.put("growth_mandate", key, {**store.get("growth_mandate", key), "allowed_actions": ["COMMENT"]})
    result = await service.replenish(product, surface_gaps=gaps, now=NOW)
    assert result == ({"status": "NO_QUERY", "attempted": False} if block == "no_topic" else None)
    search.assert_not_awaited()
    assert store.get(SEARXNG_RUN, key) is None and store.get(SEARXNG_SERVICE, "instance") is None


@pytest.mark.parametrize(("status", "wait", "expected"), [
    ("RATE_LIMITED", 3600, 86400), ("BLOCKED", None, 86400), ("RATE_LIMITED", 172800, 172800),
    ("UNAVAILABLE", 600, 600),
])
async def test_shared_server_wait_never_shortens_local_cooldown(store, status, wait, expected):
    product, _ = _active(store)
    other, _ = _active(store)
    service, search = _service(store, side_effect=[SearxngError(status, wait), ()])
    result = await service.replenish(product, surface_gaps=GAPS, now=NOW)
    assert result["status"] == status and result["attempted"]
    assert "found_count" not in result and "staged_count" not in result
    until = NOW + timedelta(seconds=expected)
    assert result["next_attempt_at"] == max(until, NOW + SIX).isoformat()
    blocked = await service.replenish(other, surface_gaps=GAPS, now=until - timedelta(seconds=1))
    assert blocked == {"status": "NOT_DUE", "attempted": False, "next_attempt_at": until.isoformat()}
    assert store.get(SEARXNG_RUN, str(other.id)) is None
    resumed = await service.replenish(other, surface_gaps=GAPS, now=until)
    assert resumed["status"] == "NO_PUBLIC_LINKS" and search.await_count == 2


async def test_no_concurrent_request_or_reuse_after_pause(store):
    product, project = _active(store)
    other, _ = _active(store)
    competing, search = _service(store, return_value=())
    attempts = []

    async def during(**kwargs):
        for target in (product, other):
            attempts.append(await competing.replenish(target, surface_gaps=GAPS, now=NOW))
        store.put("customer_telegram_automation_authorization", str(project), {"status": "PAUSED"})
        return ("test_club",)

    service, _ = _service(store, side_effect=during)
    result = await service.replenish(product, surface_gaps=GAPS, now=NOW)
    assert [info["status"] for info in attempts] == ["NOT_DUE", "NOT_DUE"]
    assert result["status"] == "STALE_SCOPE" and result["attempted"]
    assert "staged_count" not in result and not TelegramCommunityRegistry(store).list_for_product(product.id)
    search.assert_not_awaited()
    resumed = await competing.replenish(other, surface_gaps=GAPS, now=NOW)
    assert resumed["attempted"]


async def test_lost_claim_never_sends_request(store, monkeypatch):
    product, _ = _active(store)
    service, search = _service(store, return_value=())
    monkeypatch.setattr(store, "replace_snapshots", lambda changes: False)
    result = await service.replenish(product, surface_gaps=GAPS, now=NOW)
    assert result == {"status": "ALREADY_CLAIMED", "attempted": False}
    search.assert_not_awaited()


@pytest.mark.parametrize(("responses", "status", "paid"), [
    (("book_lovers",), "STAGED_UNVERIFIED", "FREE_LEADS_PENDING"),
    (SearxngError("ENGINE_UNAVAILABLE"), "ENGINE_UNAVAILABLE", "SEARXNG_NOT_COMPLETED"),
    (RuntimeError("private request details"), "UNAVAILABLE", "SEARXNG_NOT_COMPLETED"),
])
async def test_free_pipeline_is_independent_of_catalog_with_no_paid_escalation(
    store, monkeypatch, responses, status, paid,
):
    product, _ = _active(store)
    service, search = _service(store, side_effect=[responses])
    catalog = SimpleNamespace(enabled=False, replenish=AsyncMock(return_value={
        "status": "TGSTAT_HTTP_403", "staged_count": 0,
    }))
    engine = CommunityFirstAudienceIntelligenceEngine(
        object(), store=store, catalog_expansion=catalog, searxng=service,
    )
    monkeypatch.setattr("app.community_first_audience_engine.get_settings",
                        lambda: SimpleNamespace(telegram_paid_discovery_enabled=True))
    queue = TelegramDiscoveryStageQueue(store, product.id)
    adapter = SimpleNamespace(replenish_native=AsyncMock(return_value=[]))
    candidates, result = await engine._free_telegram_sources(
        adapter, product, [], queue, confirmed_count=1, linked_count=0, surface_gaps=GAPS,
    )
    assert candidates == [] and result["status"] == "TGSTAT_HTTP_403"
    assert result["searxng"]["status"] == status and search.await_count == 1
    evidence = TelegramDiscoveryStageQueue.last_searxng(store, product.id, datetime.now(UTC))
    assert evidence["status"] == status and "private request details" not in str(queue.snapshot())
    assert engine._registry_web_gate(product, [], adapter, queue, GAPS, result, candidates) == paid
    assert "private request details" not in str(store.get(SEARXNG_RUN, str(product.id)))


async def test_native_result_fills_only_its_own_gap(store):
    product, _ = _active(store)
    service, search = _service(store, return_value=())
    engine = CommunityFirstAudienceIntelligenceEngine(object(), store=store, searxng=service)
    adapter = SimpleNamespace(replenish_native=AsyncMock(return_value=[SimpleNamespace(kind="GROUP")]))
    for gaps in (("GROUP",), GAPS):
        _, result = await engine._free_telegram_sources(
            adapter, product, [], None, confirmed_count=1, linked_count=1, surface_gaps=gaps,
        )
        assert result["status"] == "LINKED_COMMUNITIES_STAGED"
        assert ("searxng" in result) == (gaps == GAPS)
    assert search.await_count == 1 and result["searxng"]["surface"] == "CHANNEL"
