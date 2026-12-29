"""Offline scheduler, project permissions and the free Telegram pipeline."""

from collections import Counter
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
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng import SEARXNG_RUN, SEARXNG_SERVICE, SearxngExpansion, scheduled_scope
from app.telegram_searxng_client import SearxngClient, SearxngError
from app.telegram_searxng_limits import DAY, PROJECT_GAP, SLOT
from app.telegram_target_selection import SelectionTrace, TelegramSelectionRow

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
    store.put("customer_telegram_automation_authorization", str(project), {"max_publishes_per_day": 3})
    _measure(store, product, project, NOW)
    return product, project


def _measure(store, product, project, now, ready=0, *, pending_groups=0):
    trace = SelectionTrace()
    for i in range(ready):
        trace.include(("CHANNEL_COMMENT", str(i)), TelegramSelectionRow(
            handle=f"post_{i}", mode="CHANNEL_COMMENT", access="READY", reason="ELIGIBLE",
        ))
    # These scheduling fixtures have no review actions. Model groups still awaiting
    # drafting with fresh evidence. Real pending actions are exercised in test_telegram_publication_stock.
    for i in range(pending_groups):
        trace.include(("STANDALONE_POST", str(i)), TelegramSelectionRow(
            handle=f"group_{i}", mode="STANDALONE_POST", access="READY",
            reason="ELIGIBLE",
        ))
    store.put(REFRESH_NAMESPACE, str(product.id), {
        "product_id": str(product.id), "telegram_preflight_project_id": str(project), "status": "REFRESHED",
        "telegram_draftable_target_count": trace.eligible_count,
        "telegram_target_selection": trace.snapshot().model_dump(mode="json"),
        "last_success_at": now.isoformat(), "attempted_at": now.isoformat(),
        "telegram_searxng_scope": scheduled_scope(store, product.id, project, now),
    })


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr("app.telegram_searxng.get_settings", lambda: SimpleNamespace(
        telegram_searxng_enabled=True,
    ))
    return MemoryRuntimeStateStore()


def _service(store, **kwargs):
    client = SimpleNamespace(search=AsyncMock(**kwargs))
    return SearxngExpansion(store, enabled=True, client=client), client.search


@pytest.mark.parametrize("block", [
    "disabled", "sufficient", "paused", "archived", "offline", "mixed", "wrong_product", "stale",
    "unconfirmed", "languages", "mandate", "duplicate", "no_allowed_surface", "no_topic",
])
async def test_no_request_or_claim_without_permission_and_safe_topic(store, block):
    product, project = _active(store, name="https://example.org", titles=("secret passcode", "@someone"))
    service, search = _service(store, return_value=())
    key = str(product.id)
    if block == "disabled":
        service.enabled = False
    elif block == "sufficient":
        _measure(store, product, project, NOW, ready=2, pending_groups=1)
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
        profile = store.get("product_intake", key)["product"]
        store.put("product_intake", key, {"product": {**profile, "telegram_search_languages": ["en"]}})
    elif block == "mandate":
        store.put("growth_mandate", key, {})
    elif block == "duplicate":
        other = str(uuid4())
        store.put("customer_acquisition_projects", other, {"id": other, "product_id": key})
    elif block == "no_allowed_surface":
        # The old measurement is not valid after the grant changes.
        store.put("growth_mandate", key, {**store.get("growth_mandate", key), "allowed_actions": ["COMMENT"]})
    result = await service.run_once(now=NOW)
    assert result == ({"status": "NO_QUERY", "attempted": False} if block == "no_topic" else None)
    search.assert_not_awaited()
    assert store.get(SEARXNG_RUN, key) is None and store.get(SEARXNG_SERVICE, "instance") is None


async def test_unverified_backlog_is_separate_and_release_is_limited_to_shortage(store):
    product, project = _active(store)
    key = str(product.id)
    restrictions = TelegramCommunityRestrictionMemory(store)
    restrictions.remember(project, "blocked_club", reason="NO_WRITE_ACCESS")
    registry = TelegramCommunityRegistry(store)
    registry.stage_public_handle_if_new(
        product_id=product.id, handle="known_club", title="Known", kind="CHANNEL", metadata={},
    )
    service, search = _service(store, return_value=(
        "known_club", "blocked_club", "book_group", "books_daily", "novel_club", "more_books",
    ))
    result = await service.run_once(now=NOW)
    assert result["status"] == "RESERVED" and result["attempted"]
    assert (result["found_count"], result["reserved_count"], result["reserve_size"]) == (6, 4, 4)
    assert len(registry.list_for_product(product.id)) == 1
    restrictions.remember(project, "book_group", reason="NO_WRITE_ACCESS")
    _measure(store, product, project, NOW, ready=2)
    await service.run_once(now=NOW + timedelta(minutes=5))
    state = store.get(SEARXNG_RUN, key)
    assert state["last_release"]["staged_count"] == 1 and state["reserve_size"] == 2
    assert state["stats"]["CHANNEL"] == {
        "attempts": 1, "completed": 1, "errors": 0, "reserved": 4, "released": 1,
    }
    rows = registry.list_for_product(product.id)
    assert len(rows) == 2
    new = next(row for row in rows if row["metadata"].get("source_type") == "SEARXNG")
    meta = new["metadata"]
    assert new["kind"] == "UNKNOWN" and meta["handle"] == "books_daily"
    assert meta["audience_decision"] == "UNKNOWN" and meta["native_research_status"] == "NOT_CHECKED"
    assert meta["actionability"] == "RESEARCH_ONLY" and not meta["publisher_permission_verified"]
    assert not meta["action_target_url"] and not meta["community_fit_pass"]
    assert meta["searxng_query_kind"] == "CHANNEL" and meta["searxng_engine"] == "duckduckgo"
    _measure(store, product, project, NOW, ready=0)
    result = await service.run_once(now=NOW + PROJECT_GAP)
    assert result["status"] == "NO_NEW_COMMUNITIES" and result["reserved_count"] == 0
    assert len(registry.list_for_product(product.id)) == 2 and search.await_count == 2


async def test_ceiling_no_immediate_verification_and_no_pending_backlog_growth(store):
    product, project = _active(store)
    key = str(product.id)
    batches = [tuple(f"book_{batch}_{i}" for i in range(20)) for batch in range(4)]
    service, search = _service(store, side_effect=batches)
    for i, expected in enumerate((20, 37, 50)):
        result = await service.run_once(now=NOW + i * PROJECT_GAP)
        assert result["reserve_size"] == expected
    assert (result["found_count"], result["reserved_count"]) == (20, 13)
    assert await service.run_once(now=NOW + 3 * PROJECT_GAP) is None
    _measure(store, product, project, NOW + 2 * SIX)
    assert await service.run_once(now=NOW + 2 * SIX) is None
    state = store.get(SEARXNG_RUN, key)
    assert state["reserve_size"] == 50 and len(state["reserve"]) == 50
    assert len(TelegramCommunityRegistry(store).list_for_product(product.id)) == 3
    assert search.await_count == 3


@pytest.mark.parametrize("size", [1, 2, 10])
async def test_one_global_queue_for_all_products_rolling_limits_and_restart(store, size):
    projects = [_active(store, name=f"Readers{chr(65+i)}") for i in range(size)]
    attempts = []
    def respond(request):
        params = parse_qs(request.content.decode())
        assert params["pageno"] == ["1"] and len(params["engines"]) == 1
        attempts.append((params["q"][0], params["language"][0], params["engines"][0]))
        return httpx.Response(200, json={"results": [], "unresponsive_engines": []})

    per_project = Counter()
    for i in range(64):
        at = NOW + SLOT * i
        if i % 8 == 0:
            for product, project in projects:
                _measure(store, product, project, at)
        # No in-process counter can satisfy this test. Simulate a worker restart every tick.
        service = SearxngExpansion(store, enabled=True, client=SearxngClient(httpx.MockTransport(respond)))
        result = await service.run_once(now=at)
        if size == 1 and i % 2:
            assert not result
            continue
        assert result["status"] == "NO_PUBLIC_LINKS" and result["found_count"] == 0
        assert result["next_attempt_at"] == (at + PROJECT_GAP).isoformat()
        if size > 1:
            assert max(Counter(engine for _, _, engine in attempts[-32:]).values()) <= 16
        key, = [str(p.id) for p, _ in projects if (
            store.get(SEARXNG_RUN, str(p.id)) or {}
        ).get("last_attempt_at") == at.isoformat()]
        per_project[key] += 1
        early = await service.run_once(now=at + SLOT - timedelta(seconds=1))
        assert early["status"] == "NOT_DUE" and not early["attempted"]
    assert len(attempts) == (32 if size == 1 else 64)
    assert len(per_project) == size and max(per_project.values()) - min(per_project.values()) <= 1
    assert all(word not in str(attempts) for word in ("Customer", "secret", "55555"))
    state = store.get(SEARXNG_RUN, str(projects[0][0].id))
    assert "Readers" not in str(state)
    if size <= 2:
        assert set(state["stats"]) == {"CHANNEL", "GROUP", "RELATED", "POSTS", "WEB"}
        assert {lang for _, lang, _ in attempts} == {"ru", "en"}


@pytest.mark.parametrize(("status", "wait", "expected"), [
    ("RATE_LIMITED", 3600, 86400), ("BLOCKED", None, 172800), ("RATE_LIMITED", 172800, 172800),
    ("UNAVAILABLE", 600, 2700),
])
async def test_shared_server_wait_never_shortens_local_cooldown(store, status, wait, expected):
    product, project = _active(store)
    service, search = _service(store, side_effect=[SearxngError(status, wait), ()])
    result = await service.run_once(now=NOW)
    assert result["status"] == status and result["attempted"]
    assert "found_count" not in result and "reserved_count" not in result
    other, second = _active(store)
    until = NOW + timedelta(seconds=expected)
    assert result["next_attempt_at"] == max(until, NOW + PROJECT_GAP).isoformat()
    _measure(store, product, project, until - timedelta(minutes=2))
    _measure(store, other, second, until - timedelta(minutes=2))
    blocked = await service.run_once(now=until - timedelta(seconds=1))
    assert blocked == {"status": "NOT_DUE", "attempted": False, "next_attempt_at": until.isoformat()}
    assert store.get(SEARXNG_RUN, str(other.id)) is None
    resumed = await service.run_once(now=until)
    assert resumed["status"] == "NO_PUBLIC_LINKS" and search.await_count == 2


@pytest.mark.parametrize(("status", "wait", "hours"), [
    ("ENGINE_RATE_LIMITED", 600, 24), ("ENGINE_BLOCKED", None, 48),
    ("ENGINE_RATE_LIMITED", 259200, 72), ("ENGINE_UNAVAILABLE", None, 6),
])
async def test_upstream_pause_is_for_one_engine_across_projects(store, status, wait, hours):
    projects = [_active(store), _active(store)]
    service, search = _service(store, side_effect=[SearxngError(status, wait)] + [()] * 19)
    result = await service.run_once(now=NOW)
    assert result["engine_retry_at"] == (NOW + timedelta(hours=hours)).isoformat()
    assert result["engine"] == "duckduckgo" and result["status"] == status
    assert "found_count" not in result
    assert (await service.run_once(now=NOW + timedelta(seconds=1)))["status"] == "NOT_DUE"
    limit = min(16, int(hours * 60 / 45) - 1)
    for i in range(1, limit + 1):
        at = NOW + i * SLOT
        if i % 8 == 0:
            for product, project in projects:
                _measure(store, product, project, at)
        assert (await service.run_once(now=at))["engine"] == "bing"
    if limit == 16:
        assert (await service.run_once(now=NOW + 17 * SLOT))["status"] == "NOT_DUE"
    assert search.await_count == 1 + limit


async def test_no_concurrent_request_or_reuse_after_pause(store):
    _, project = _active(store)
    competing, search = _service(store, return_value=())
    attempts = []

    async def during(**kwargs):
        attempts.append(await competing.run_once(now=NOW))
        store.put("customer_telegram_automation_authorization", str(project), {"status": "PAUSED"})
        return ("test_club",)

    service, _ = _service(store, side_effect=during)
    result = await service.run_once(now=NOW)
    assert attempts == [{"status": "ALREADY_CLAIMED", "attempted": False}]
    assert result["status"] == "STALE_SCOPE" and result["attempted"] and "reserved_count" not in result
    search.assert_not_awaited()
    _active(store)
    assert (await competing.run_once(now=NOW))["status"] == "NOT_DUE"
    assert (await competing.run_once(now=NOW + SLOT))["attempted"]


async def test_lost_claim_never_sends_request(store, monkeypatch):
    _active(store)
    service, search = _service(store, return_value=())
    monkeypatch.setattr(store, "replace_snapshots", lambda changes: False)
    result = await service.run_once(now=NOW)
    assert result == {"status": "ALREADY_CLAIMED", "attempted": False}
    search.assert_not_awaited()


@pytest.mark.parametrize(("responses", "status", "paid"), [
    (("book_lovers",), "RESERVED", "FREE_LEADS_PENDING"),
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
    assert (await service.run_once(now=NOW))["status"] == status
    candidates, result = await engine._free_telegram_sources(
        adapter, product, [], queue, confirmed_count=1, linked_count=0, surface_gaps=GAPS,
    )
    assert candidates == [] and result["status"] == "TGSTAT_HTTP_403"
    assert not result["searxng"]["attempted"] and search.await_count == 1
    state = store.get(SEARXNG_RUN, str(product.id))
    evidence = TelegramDiscoveryStageQueue.last_searxng(
        store, product.id, NOW, background=state["last_result"],
    )
    assert evidence["status"] == status and "private request details" not in str(queue.snapshot())
    assert engine._registry_web_gate(product, [], adapter, queue, GAPS, result, candidates) == paid
    assert "private request details" not in str(state)
    # An error has no invented zero. The counters explicitly count unfinished requests.
    assert state["stats"]["CHANNEL"]["errors"] == int(status != "RESERVED")


async def test_native_result_fills_only_its_own_gap_without_web_burst(store):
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
    search.assert_not_awaited()


async def test_first_use_respects_old_product_and_service_waits(store):
    product, project = _active(store)
    store.put(SEARXNG_RUN, str(product.id), {"next_attempt_at": (NOW + SIX).isoformat()})
    store.put(SEARXNG_SERVICE, "instance", {"next_attempt_at": (NOW + DAY).isoformat()})
    service, search = _service(store, return_value=())
    _measure(store, product, project, NOW + DAY - SLOT)
    assert (await service.run_once(now=NOW + DAY - SLOT))["status"] == "NOT_DUE"
    search.assert_not_awaited()
    assert (await service.run_once(now=NOW + DAY))["attempted"]


async def test_no_release_after_edit_or_on_uncertain_or_sufficient_stock(store):
    product, project = _active(store)
    key = str(product.id)
    service, search = _service(store, side_effect=[("old_club",), ("other_club",)])
    await service.run_once(now=NOW)
    _measure(store, product, project, NOW, ready=2, pending_groups=1)
    assert await service.run_once(now=NOW + PROJECT_GAP) is None
    assert await service.run_once(now=NOW + SIX) is None
    original = store.get(REFRESH_NAMESPACE, key)
    store.put(REFRESH_NAMESPACE, key, {**original, "telegram_target_selection": None})
    assert await service.run_once(now=NOW + PROJECT_GAP) is None
    _measure(store, product, project, NOW + SIX)
    profile = store.get("product_intake", key)["product"]
    store.put("product_intake", key, {"product": {**profile, "telegram_search_languages": ["ru"]}})
    assert await service.run_once(now=NOW + SIX) is None
    _measure(store, product, project, NOW + SIX)
    assert (await service.run_once(now=NOW + SIX))["reserve_size"] == 1
    assert search.await_count == 2 and "old_club" not in str(store.get(SEARXNG_RUN, key))
    assert not TelegramCommunityRegistry(store).list_for_product(product.id)


async def test_lost_transfer_claim_does_not_drop_or_duplicate_addresses(store, monkeypatch):
    product, _ = _active(store)
    service, _ = _service(store, return_value=("readers_club", "book_club"))
    await service.run_once(now=NOW)
    with monkeypatch.context() as m:
        m.setattr(store, "replace_snapshots", lambda changes: False)
        await service.run_once(now=NOW + timedelta(minutes=1))
    assert store.get(SEARXNG_RUN, str(product.id))["reserve_size"] == 2
    registry = TelegramCommunityRegistry(store)
    assert not registry.list_for_product(product.id)
    registry.stage_public_handle_if_new(
        product_id=product.id, handle="book_club", title="Native", kind="CHANNEL", metadata={},
    )
    await service.run_once(now=NOW + timedelta(minutes=2))
    assert len(registry.list_for_product(product.id)) == 2
    state = store.get(SEARXNG_RUN, str(product.id))
    assert not state["reserve"] and state["last_release"]["staged_count"] == 1


async def test_dead_handle_does_not_block_reserve_forever(store):
    product, project = _active(store)
    key = str(product.id)
    store.put("customer_telegram_automation_authorization", str(project), {"max_publishes_per_day": 1})
    service, _ = _service(store, side_effect=[("missing_club", "new_club"), (), ()])
    await service.run_once(now=NOW)
    await service.run_once(now=NOW + timedelta(minutes=1))
    for at, pending in ((NOW + SIX, 1), (NOW + DAY + SLOT, 0)):
        _measure(store, product, project, at)
        await service.run_once(now=at)
        assert store.get(SEARXNG_RUN, key)["reserve_size"] == pending


async def test_pause_after_claim_leaves_no_running_attempt(store, monkeypatch):
    product, project = _active(store)
    service, search = _service(store, return_value=())
    reserve = store.replace_snapshots

    def pause(changes):
        claimed = reserve(changes)
        store.put("customer_telegram_automation_authorization", str(project), {"status": "PAUSED"})
        return claimed

    monkeypatch.setattr(store, "replace_snapshots", pause)
    result = await service.run_once(now=NOW)
    assert result["status"] == "STALE_SCOPE" and not result["attempted"]
    assert store.get(SEARXNG_RUN, str(product.id))["status"] == "STALE_SCOPE"
    search.assert_not_awaited()


async def test_live_refresh_authorizes_queue_only_after_measurement(store, monkeypatch):
    from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService

    product, _ = _active(store)
    key = str(product.id)
    store.delete(REFRESH_NAMESPACE, key)
    service, search = _service(store, return_value=("new_readers",))
    assert await service.run_once() is None
    search.assert_not_awaited()
    module = "app.autonomous_opportunity_refresh."
    monkeypatch.setattr(module + "product_intake_service.get_product", lambda _: product)
    monkeypatch.setattr(module + "icp_service.get", lambda _: SimpleNamespace(product_id=product.id))
    for name in ("list_identities", "list_policies", "list_campaign_slots"):
        monkeypatch.setattr(module + "distribution_control_plane_service." + name, lambda: [])
    monkeypatch.setattr(module + "distribution_play_service.generate",
                        lambda *a, **kw: SimpleNamespace(plays=[], play_count=0, ready_count=0))
    monkeypatch.setattr(module + "reconcile_reviewed_sender", lambda *args: None)
    audience = SimpleNamespace(discover=AsyncMock(return_value=SimpleNamespace(
        product_id=product.id, opportunity_count=0, opportunities=[],
    )))
    worker = AutonomousOpportunityRefreshService(store=store, audience_service=audience)
    monkeypatch.setattr(worker, "_prepare_saved_memberships_for_review", AsyncMock(return_value={}))
    monkeypatch.setattr(worker, "_next_source_retry", lambda *a, **kw: kw["now"] + DAY)
    rows = await worker.run_once(
        interval_seconds=21600, prepare_group_memberships=True, prospect_telegram=True,
    )
    assert rows[0]["status"] == "REFRESHED", rows[0]
    assert rows[0]["next_attempt_reason"] == "NORMAL_DISCOVERY_INTERVAL"
    assert rows[0]["telegram_draftable_target_count"] == 0 and rows[0]["telegram_searxng_scope"]
    assert (await service.run_once())["status"] == "RESERVED"
    search.assert_awaited_once()
    assert (await service.run_once())["status"] == "NOT_DUE"
    assert len(TelegramCommunityRegistry(store).list_for_product(product.id)) == 1
    audience.discover.assert_awaited_once()


async def test_editor_cannot_reset_verification_limit_by_switching_language(store):
    product, project = _active(store)
    key = str(product.id)
    service, _ = _service(store, side_effect=[("first_hold", "old_scope"), ("new_scope",)])
    _measure(store, product, project, NOW, ready=2)
    await service.run_once(now=NOW)
    await service.run_once(now=NOW + timedelta(minutes=1))
    profile = store.get("product_intake", key)["product"]
    store.put("product_intake", key, {"product": {**profile, "telegram_search_languages": ["en"]}})
    _measure(store, product, project, NOW + PROJECT_GAP)
    await service.run_once(now=NOW + PROJECT_GAP)
    await service.run_once(now=NOW + PROJECT_GAP + timedelta(minutes=1))
    assert len(TelegramCommunityRegistry(store).list_for_product(product.id)) == 1
    state = store.get(SEARXNG_RUN, key)
    assert "old_scope" not in str(state) and state["reserve"][0]["handle"] == "new_scope"
    assert "last_release" not in state
