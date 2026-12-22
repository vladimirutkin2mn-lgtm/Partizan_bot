"""Cost-bounded native replenishment of already-known Telegram communities.

No live Telegram sessions, web searches or outbound publication occur in these tests.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.community_first_audience_engine import (
    GROWTH_MANDATE_NAMESPACE,
    TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE,
    CommunityFirstAudienceIntelligenceEngine,
)
from app.community_first_telegram_adapter import (
    TELEGRAM_NATIVE_REPLENISH_NAMESPACE,
    CommunityFirstTelegramDiscoveryAdapter,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.search import OpenAIWebSearchProvider
from app.telegram_audience_semantic_fit import TelegramAudienceSemanticFit
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, TelegramCommunityRegistry
from app.telegram_research import (
    TelegramCommunitySnapshot,
    TelegramKnownCommunityInspection,
    TelegramRecentContext,
    TelegramResearchConnector,
    TelegramSurfaceKind,
)


def _product():
    return SimpleNamespace(
        id=uuid4(),
        name="FemDom",
        problem_or_desire="FemDom BDSM communities",
        value_proposition="Find an interest-based community",
        description="FemDom communities and connection",
        known_audience=["BDSM curious people"],
        market="online",
        language="English",
    )


def _icp():
    return SimpleNamespace(
        id=uuid4(),
        rank=1,
        title="FemDom community members",
        description="BDSM community",
        pain="Finding suitable FemDom community",
        trigger="Looking for discussion",
        alternatives=["BDSM discussion groups"],
    )


def _snapshot(handle, entity_id):
    checked = datetime.now(UTC)
    posted = checked - timedelta(hours=2)
    return TelegramCommunitySnapshot(
        entity_id=entity_id,
        username=handle,
        title=f"FemDom BDSM community {handle}",
        kind=TelegramSurfaceKind.GROUP,
        url=f"https://t.me/{handle}",
        about="FemDom BDSM community discussion and mutual support",
        member_count=120,
        source_checked_at=checked,
        last_activity_at=posted,
        recent_context=(TelegramRecentContext(
            message_id=9, text="Where can we find the schedule for this weekend?",
            published_at=posted, url=f"https://t.me/{handle}/9",
        ),),
    )


def _registered(store, product, handle, entity_id, *, verified=True, invite=False):
    store.put(
        TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
        f"{product.id}:entity:{entity_id}",
        {
            "id": f"{product.id}:entity:{entity_id}",
            "product_id": str(product.id),
            "canonical_key": f"telegram:{entity_id}:community",
            "title": f"FemDom BDSM community {handle}",
            "url": f"https://t.me/{handle}",
            "kind": "GROUP",
            "audience_fit": {"confirmed": True, "reason": "NATIVE_COMMUNITY_OVERLAP"},
            "native_snapshot": {
                "handle": handle,
                "telegram_entity_id": entity_id,
                "native_research_status": "VERIFIED" if verified else "NOT_CHECKED",
                "source_checked_at": "2026-10-01T00:00:00+00:00",
                "access_state": "JOIN_REQUIRED" if invite else "PUBLIC",
            },
            "metadata": {
                "handle": handle,
                "telegram_entity_id": entity_id,
                "community_fit_pass": True,
                "access_state": "JOIN_REQUIRED" if invite else "PUBLIC",
            },
        },
    )


@pytest.fixture(autouse=True)
def supplied_audience_judgment(monkeypatch):
    # These tests exercise discovery budgets/rotation, not semantic accuracy.
    async def evaluate(self, *, cache_only=False, **kwargs):
        if cache_only:
            return {"status": "CACHE_MISS"}
        return {"status": "EVALUATED", "direct_fit": True, "verdict": "DIRECT",
                "confidence": 0.98, "evidence": ["FemDom BDSM"]}
    monkeypatch.setattr(TelegramAudienceSemanticFit, "evaluate", evaluate)


class FakeNative:
    def __init__(self, *, error=False):
        self.search_queries = []
        self.inspected = []
        self.error = error

    async def inspect_known(self, handles):
        self.inspected.append(tuple(handles))
        inspections = []
        for handle in handles:
            entity_id = (
                41 + int(handle.rsplit("_", 1)[-1])
                if handle.startswith("saved_femdom_")
                else 41
            )
            inspections.append(
                TelegramKnownCommunityInspection(
                    handle, "VERIFIED", _snapshot(handle, entity_id)
                )
            )
        return inspections

    async def discover(self, *, query, known_handles):
        assert known_handles == []
        self.search_queries.append(query)
        if self.error:
            raise RuntimeError("simulated Telegram read error")
        return [_snapshot(f"new_femdom_group_{len(self.search_queries)}", 90 + len(self.search_queries))]


class ForbiddenWeb:
    def __init__(self):
        self.calls = 0

    async def search(self, discovery_query, limit=5):
        self.calls += 1
        raise AssertionError("No paid web search may run for a saved Telegram registry")


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 1, 3])
async def test_registered_rotation_tracks_peers_across_limits_and_new_alphabetical_entries(limit):
    store, product, icp = MemoryRuntimeStateStore(), _product(), _icp()
    initial = [f"middle{i}" for i in range(6)]
    for i, handle in enumerate(initial):
        _registered(store, product, handle, 100 + i)
    observed = []

    class Transport:
        async def inspect_known(self, handles, *, recent_message_limit):
            observed.extend(handles)
            return [TelegramKnownCommunityInspection(handle, "NOT_FOUND") for handle in handles]

    for step in range(6):
        adapter = CommunityFirstTelegramDiscoveryAdapter(
            research_connector=TelegramResearchConnector(Transport(), known_handle_limit=limit), store=store,
        )
        await adapter.refresh_registered(product, [icp])
        for offset in range(3 if limit == 3 else 0):
            addition = 3 * step + offset
            _registered(store, product, f"early{addition:02}", 200 + addition)
    if limit:
        assert observed[:len(initial)] == initial
        if limit == 3:
            assert {"early00", "early01", "early02"} <= set(observed)
    else:
        assert observed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "grant", "fit_status", "expected_fit", "llm_calls"), [
    ("JOIN_REQUIRED", True, "EVALUATED", "CONFIRMED", 1),
    ("JOIN_REQUIRED", False, "EVALUATED", "UNKNOWN", 0),
    ("PRECHECK_FAILED", True, "EVALUATED", "UNKNOWN", 0),
    ("NO_WRITE_ACCESS", True, "EVALUATED", "UNKNOWN", 0),
    ("READY", True, "BUDGET_EXHAUSTED", "UNKNOWN", 1),
])
async def test_native_leads_survive_inconclusive_search_without_paid_fallback(
    monkeypatch, status, grant, fit_status, expected_fit, llm_calls,
):
    from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult
    from app.telegram_publisher_access import TelegramPublisherAccessGate

    store, product, project = MemoryRuntimeStateStore(), _product(), uuid4()
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(product.id), "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 1212})
    store.put("customer_telegram_automation_authorization", str(project), {
        "status": "ENABLED", "allow_community_joins": grant,
    })
    class Preflight:
        async def check_community(self, _project, handle):
            return TelegramOpportunityPreflightResult(status=status, handle=handle)

        async def check_target(self, *_args):
            return TelegramOpportunityPreflightResult(status="READY")

    calls = []

    async def evaluate(**kwargs):
        if kwargs.get("cache_only"):
            return {"status": "CACHE_MISS"}
        calls.append(kwargs["handle"])
        return {"status": fit_status, "verdict": "DIRECT", "direct_fit": True,
                "confidence": 0.96, "evidence": ["FemDom BDSM"]}

    monkeypatch.setattr("app.community_first_audience_engine.get_settings", lambda: SimpleNamespace(
        telegram_paid_discovery_enabled=True, telegram_paid_discovery_monthly_budget_usd="5",
        telegram_paid_discovery_query_reservation_usd="0.25",
    ))
    web = PaidSearchSpy()
    engine = _engine(store, product, FakeNative(), web)
    adapter = next(a for a in engine._all_adapters if isinstance(a, CommunityFirstTelegramDiscoveryAdapter))
    adapter._publisher_access = TelegramPublisherAccessGate(store, Preflight())
    monkeypatch.setattr(adapter._semantic_fit, "evaluate", evaluate)
    await engine.discover(product, [_icp()])
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_status"] == "QUALIFICATION_PENDING"
    assert not state["conclusive_no_fit"] and state["pending_candidate_count"] == 1
    row, = adapter._registry.list_for_product(product.id)
    metadata = adapter._registry.hydrate_metadata(row)
    assert metadata["audience_decision"] == expected_fit
    if status != "READY":
        assert metadata["publisher_target_eligible"] is False
        assert metadata["action_target_url"] is None
    assert len(calls) == llm_calls
    assert web.calls == []


def _engine(store, product, native, web, **kwargs):
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(product.id),
        {"product_id": str(product.id), "status": "ACTIVE", "allowed_platforms": ["TELEGRAM"]},
    )
    engine = CommunityFirstAudienceIntelligenceEngine(web, store=store, **kwargs)
    for adapter in engine._all_adapters:
        if isinstance(adapter, CommunityFirstTelegramDiscoveryAdapter):
            adapter._research_connector = native
    return engine


@pytest.mark.asyncio
async def test_sparse_saved_femdom_registry_uses_native_before_web():
    store = MemoryRuntimeStateStore()
    product, icp = _product(), _icp()
    _registered(store, product, "first_femdom_group", 41)
    native, web = FakeNative(), ForbiddenWeb()
    engine = _engine(store, product, native, web)

    found = await engine.discover(product, [icp], max_opportunities=20)

    assert web.calls == 0
    assert len(native.search_queries) == 1
    assert native.inspected == [("first_femdom_group",)]
    assert {"telegram:41:community", "telegram:91:community"} <= {
        row.canonical_key for row in found
    }
    rows = store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)
    assert len(rows) == 2
    assert all(row["audience_fit"]["confirmed"] is True for row in rows)


@pytest.mark.asyncio
async def test_replenishment_budget_and_query_cache_rotate_without_repeat():
    store, product, native = MemoryRuntimeStateStore(), _product(), FakeNative()
    adapter = CommunityFirstTelegramDiscoveryAdapter(research_connector=native, store=store)
    icp = _icp()
    start = datetime(2026, 10, 18, 12, tzinfo=UTC)

    first = await adapter.replenish_native(product, [icp], confirmed_count=1, now=start)
    repeated = await adapter.replenish_native(
        product, [icp], confirmed_count=1, now=start + timedelta(hours=2)
    )
    second = await adapter.replenish_native(
        product, [icp], confirmed_count=1, now=start + timedelta(hours=25)
    )

    assert len(first) == len(second) == 1
    assert repeated == []
    assert len(native.search_queries) == 2
    assert native.search_queries[0] != native.search_queries[1]
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_status"] == "FOUND"
    assert len(state["recent_queries"]) == 2
    assert state["last_candidate_count"] == 1


@pytest.mark.asyncio
async def test_enough_verified_registry_peers_never_trigger_expansion():
    store, product = MemoryRuntimeStateStore(), _product()
    for n in range(3):
        _registered(store, product, f"saved_femdom_{n}", 41 + n)
    native, web = FakeNative(), ForbiddenWeb()
    engine = _engine(store, product, native, web)

    found = await engine.discover(product, [_icp()], max_opportunities=20)

    assert len(found) == 3
    assert native.search_queries == []
    assert web.calls == 0


@pytest.mark.asyncio
async def test_join_required_saved_peer_does_not_count_as_usable_coverage():
    store, product = MemoryRuntimeStateStore(), _product()
    _registered(store, product, "invite_only_community", 41, invite=True)
    native, web = FakeNative(), ForbiddenWeb()
    engine = _engine(store, product, native, web)

    await engine.discover(product, [_icp()])

    assert native.inspected == []
    assert len(native.search_queries) == 1
    assert web.calls == 0


@pytest.mark.asyncio
async def test_native_failure_is_retryable_and_never_falls_back_to_paid_web():
    store, product = MemoryRuntimeStateStore(), _product()
    _registered(store, product, "first_femdom_group", 41)
    native, web = FakeNative(error=True), ForbiddenWeb()
    engine = _engine(store, product, native, web)

    first = await engine.discover(product, [_icp()])
    second = await engine.discover(product, [_icp()])

    assert first and second
    assert len(native.search_queries) == 1
    assert web.calls == 0
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_status"] == "RETRYABLE_FAILED"
    assert state["last_error_type"] == "RuntimeError"
    assert len(store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)) == 1


@pytest.mark.asyncio
async def test_adaptive_hints_cannot_bypass_saved_registry_to_paid_web():
    store, product = MemoryRuntimeStateStore(), _product()
    _registered(store, product, "first_femdom_group", 41)
    native, web = FakeNative(), ForbiddenWeb()
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(product.id),
        {"product_id": str(product.id), "status": "ACTIVE", "allowed_platforms": ["TELEGRAM"]},
    )
    engine = CommunityFirstAudienceIntelligenceEngine(
        web, store=store, telegram_hints=["BDSM conversations"], telegram_only=True
    )
    for adapter in engine._all_adapters:
        if isinstance(adapter, CommunityFirstTelegramDiscoveryAdapter):
            adapter._research_connector = native

    found = await engine.discover(product, [_icp()], max_opportunities=20)

    assert found
    assert len(native.search_queries) == 1
    assert web.calls == 0


class EmptyNative(FakeNative):
    async def discover(self, *, query, known_handles):
        assert known_handles == []
        self.search_queries.append(query)
        return []


class PaidSearchSpy(OpenAIWebSearchProvider):
    def __init__(self):
        self.calls = []

    async def search(self, discovery_query, limit=5):
        self.calls.append(discovery_query.query)
        return []


@pytest.mark.asyncio
async def test_native_quality_filters_precede_model_and_do_not_authorize_paid_fallback(monkeypatch):
    from app.telegram_group_suitability import group_suitability

    store, product = MemoryRuntimeStateStore(), _product()
    product.telegram_search_languages = ["en", "ru"]
    tiny, stale, other = (_snapshot(f"reading_circle_{i}", i) for i in (1, 2, 3))
    old = stale.source_checked_at - timedelta(days=730)
    queries = []

    class Search:
        async def discover_public(self, query, handles, **kwargs):
            queries.append(query)
            return [
                replace(tiny, member_count=5),
                replace(stale, last_activity_at=old,
                        recent_context=(replace(stale.recent_context[0], published_at=old),)),
                replace(other, recent_context=(replace(
                    other.recent_context[0], text="Де і коли ми можемо обговорити цю книгу разом?",
                ),)),
            ]

    async def forbid_model(self, **kwargs):
        pytest.fail("An unsuitable group cannot trigger audience analysis")

    monkeypatch.setattr(TelegramAudienceSemanticFit, "evaluate", forbid_model)
    monkeypatch.setattr("app.community_first_audience_engine.get_settings", lambda: SimpleNamespace(
        telegram_catalog_discovery_enabled=False, telegram_paid_discovery_enabled=True,
        telegram_paid_discovery_monthly_budget_usd="5", telegram_paid_discovery_query_reservation_usd="0.25",
    ))
    web = PaidSearchSpy()
    engine = _engine(store, product, TelegramResearchConnector(Search()), web)
    assert await engine.discover(product, [_icp()]) == []
    assert queries == ["FemDom chat"] and not web.calls
    assert not store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE)
    registry = TelegramCommunityRegistry(store)
    saved = [registry.hydrate_metadata(row) for row in registry.list_for_product(product.id)]
    assert len(saved) == 3
    assert all(not row.get("action_target_url") and not row["community_fit_pass"] for row in saved)
    assert {group_suitability(row, product.telegram_search_languages) for row in saved} == {
        "TOO_SMALL", "INACTIVE", "LANGUAGE_MISMATCH",
    }


@pytest.mark.asyncio
async def test_empty_registry_bootstraps_from_native_before_paid_web():
    store, product, icp = MemoryRuntimeStateStore(), _product(), _icp()
    native, web = FakeNative(), ForbiddenWeb()
    engine = _engine(store, product, native, web)

    found = await engine.discover(product, [icp], max_opportunities=20)

    assert web.calls == 0
    assert len(native.search_queries) == 1
    assert {row.canonical_key for row in found} == {"telegram:91:community"}
    assert len(store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)) == 1
    # The next run inspects the saved community, not the same native query.
    await engine.discover(product, [icp], max_opportunities=20)
    assert web.calls == 0
    assert len(native.search_queries) == 1


@pytest.mark.asyncio
async def test_empty_registry_no_results_does_not_spend_without_opt_in(monkeypatch):
    store, product = MemoryRuntimeStateStore(), _product()
    native, web = EmptyNative(), PaidSearchSpy()
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(telegram_paid_discovery_enabled=False),
    )
    engine = _engine(store, product, native, web)

    found = await engine.discover(product, [_icp()], max_opportunities=20)

    assert found == []
    assert len(native.search_queries) == 1
    assert web.calls == []
    assert not store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE)


@pytest.mark.asyncio
async def test_explicit_paid_fallback_claims_at_most_one_call_per_day(monkeypatch):
    store, product = MemoryRuntimeStateStore(), _product()
    native, web = EmptyNative(), PaidSearchSpy()
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(
            telegram_paid_discovery_enabled=True,
            telegram_paid_discovery_monthly_budget_usd="1.00",
            telegram_paid_discovery_query_reservation_usd="0.25",
        ),
    )
    engine = _engine(store, product, native, web)
    icps = [_icp(), _icp(), _icp()]

    assert await engine.discover(product, icps, max_opportunities=20) == []
    assert len(web.calls) == 1
    assert await engine.discover(product, icps, max_opportunities=20) == []
    assert len(web.calls) == 1
    claims = store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE)
    assert len(claims) == 1
    assert claims[0]["product_id"] == str(product.id)
    assert claims[0]["maximum_paid_queries"] == 1
    assert claims[0]["estimated_cost_reservation_usd"] == "0.25"
    assert claims[0]["actual_billed_cost_usd"] is None
    assert len(native.search_queries) == 1


@pytest.mark.asyncio
async def test_paid_query_rotation_and_native_no_fit_are_scoped_to_current_audience(monkeypatch):
    now = datetime(2026, 12, 10, 23, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    for module in (
        "community_first_audience_engine",
        "community_first_telegram_adapter",
        "telegram_paid_discovery_budget",
    ):
        monkeypatch.setattr(f"app.{module}.datetime", FrozenDatetime)
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(
            telegram_paid_discovery_enabled=True,
            telegram_paid_discovery_monthly_budget_usd="3.00",
            telegram_paid_discovery_query_reservation_usd="0.25",
        ),
    )
    store, product = MemoryRuntimeStateStore(), _product()
    native, web = EmptyNative(), PaidSearchSpy()
    icps = [_icp() for _ in range(3)]
    for i, icp in enumerate(icps):
        icp.title = ["Ceramic artists", "Art wholesalers", "Painting teachers"][i]
        icp.rank = i + 1

    async def run(audience):
        engine = _engine(store, product, native, web)
        store.put("icp_generation", str(product.id), {"icps": [vars(item) for item in audience]})
        await engine.discover(product, audience)
        return engine

    await run(icps)
    await run(icps)
    assert len(native.search_queries) == len(web.calls) == 1
    for _ in range(2):
        now += timedelta(days=1)
        await run(icps)
    assert len(native.search_queries) == len(set(web.calls)) == len(web.calls) == 3
    for icp, query in zip(icps, web.calls, strict=True):
        assert icp.title.casefold() in query.casefold()

    now += timedelta(hours=2)  # Next UTC day, same native cooldown.
    changed = _icp()
    changed.title = "New audience"
    engine = await run([changed])
    assert engine.last_paid_fallback_gate == "NATIVE_SEARCH_NOT_COMPLETED"
    assert len(native.search_queries) == len(web.calls) == 3


@pytest.mark.asyncio
async def test_native_success_never_calls_opted_in_paid_search(monkeypatch):
    store, product = MemoryRuntimeStateStore(), _product()
    native, web = FakeNative(), PaidSearchSpy()
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(telegram_paid_discovery_enabled=True),
    )
    engine = _engine(store, product, native, web)
    found = await engine.discover(product, [_icp()])

    assert found
    assert web.calls == []


@pytest.mark.asyncio
async def test_paid_web_does_not_replace_failed_native_discovery(monkeypatch):
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(
            telegram_catalog_discovery_enabled=False,
            telegram_paid_discovery_enabled=True,
            telegram_paid_discovery_monthly_budget_usd="1",
            telegram_paid_discovery_query_reservation_usd="0.25",
        ),
    )
    store, product = MemoryRuntimeStateStore(), _product()
    native, paid = FakeNative(error=True), PaidSearchSpy()
    engine = _engine(store, product, native, paid)

    assert await engine.discover(product, [_icp()]) == []
    assert native.search_queries
    assert paid.calls == []
    assert engine.last_paid_fallback_gate == "NATIVE_SEARCH_NOT_COMPLETED"
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_status"] == "RETRYABLE_FAILED"
    assert store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE) == []


@pytest.mark.asyncio
async def test_paid_web_does_not_replace_missing_native_research(monkeypatch):
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(
            telegram_catalog_discovery_enabled=False,
            telegram_paid_discovery_enabled=True,
            telegram_paid_discovery_monthly_budget_usd="1",
            telegram_paid_discovery_query_reservation_usd="0.25",
        ),
    )
    store, product = MemoryRuntimeStateStore(), _product()
    paid = PaidSearchSpy()
    engine = _engine(store, product, None, paid)

    assert await engine.discover(product, [_icp()]) == []
    assert paid.calls == []
    assert engine.last_paid_fallback_gate == "NATIVE_SEARCH_NOT_COMPLETED"


@pytest.mark.asyncio
async def test_paid_web_requires_recent_native_no_fit_not_stale_record(monkeypatch):
    monkeypatch.setattr(
        "app.community_first_audience_engine.get_settings",
        lambda: SimpleNamespace(
            telegram_catalog_discovery_enabled=False,
            telegram_paid_discovery_enabled=True,
            telegram_paid_discovery_monthly_budget_usd="1",
            telegram_paid_discovery_query_reservation_usd="0.25",
        ),
    )
    store, product = MemoryRuntimeStateStore(), _product()
    store.put(
        TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id),
        {"last_status": "NO_FIT_MATCH", "last_attempt_at": "2020-01-01T00:00:00+00:00"},
    )
    paid = PaidSearchSpy()
    engine = _engine(store, product, None, paid)

    assert await engine.discover(product, [_icp()]) == []
    assert paid.calls == []
    assert engine.last_paid_fallback_gate == "NATIVE_SEARCH_NOT_COMPLETED"


@pytest.mark.asyncio
async def test_stage_queue_records_native_success_without_fake_paid_or_catalog():
    from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue

    store, product = MemoryRuntimeStateStore(), _product()
    native, paid = FakeNative(), PaidSearchSpy()
    engine = _engine(store, product, native, paid)
    found = await engine.discover(product, [_icp()], max_opportunities=20)
    assert found
    snapshot = engine.last_telegram_stage_queue
    assert snapshot is not None and snapshot["complete"] is True
    assert snapshot == TelegramDiscoveryStageQueue.latest(store, product.id)
    states = {item["stage"]: item for item in snapshot["stages"]}
    assert states["registry"]["status"] == "SKIPPED_NO_CANDIDATES"
    assert states["native"]["status"] == "COMPLETED"
    assert states["native"]["candidate_count"] == 1
    assert states["catalog"]["status"] == "SKIPPED_SUFFICIENT"
    assert states["paid"]["status"] == "NOT_APPLICABLE"
    assert paid.calls == []


@pytest.mark.asyncio
async def test_stage_queue_separates_native_provider_failure_from_no_fit():
    store, product = MemoryRuntimeStateStore(), _product()
    native, paid = FakeNative(error=True), PaidSearchSpy()
    engine = _engine(store, product, native, paid)
    assert await engine.discover(product, [_icp()]) == []
    snapshot = engine.last_telegram_stage_queue
    states = {item["stage"]: item for item in snapshot["stages"]}
    assert snapshot["complete"] is True
    assert states["native"]["status"] == "FAILED_RETRYABLE"
    assert states["native"]["error_type"] == "RuntimeError"
    assert states["paid"]["status"] == "BLOCKED"
    assert states["paid"]["reason"] == "NATIVE_SEARCH_NOT_COMPLETED"
    assert paid.calls == []


@pytest.mark.asyncio
async def test_stage_queue_is_not_created_for_disabled_telegram_mandate():
    from app.telegram_discovery_stage_queue import TELEGRAM_DISCOVERY_STAGE_NAMESPACE

    store, product = MemoryRuntimeStateStore(), _product()
    store.put(
        GROWTH_MANDATE_NAMESPACE,
        str(product.id),
        {"product_id": str(product.id), "status": "ACTIVE", "allowed_platforms": []},
    )
    native, paid = FakeNative(), PaidSearchSpy()
    engine = CommunityFirstAudienceIntelligenceEngine(paid, store=store)
    for adapter in engine._all_adapters:
        if isinstance(adapter, CommunityFirstTelegramDiscoveryAdapter):
            adapter._research_connector = native

    assert await engine.discover(product, [_icp()]) == []
    assert engine.last_telegram_stage_queue is None
    assert store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE) == []
    assert paid.calls == []


@pytest.mark.asyncio
async def test_writable_deficit_searches_the_hint_despite_a_full_registry():
    store, product, icp = MemoryRuntimeStateStore(), _product(), _icp()
    for n in range(4):
        _registered(store, product, f"saved_femdom_{n}", 41 + n)
    native, web = FakeNative(), PaidSearchSpy()
    engine = _engine(store, product, native, web, telegram_hints=["local discussion circles"],
                     telegram_only=True)

    found = await engine.discover(product, [icp])

    assert "local discussion circles" in native.search_queries[0]
    assert any(row.canonical_key == "telegram:91:community" for row in found)
    native_stage = next(r for r in engine.last_telegram_stage_queue["stages"] if r["stage"] == "native")
    assert (native_stage["status"], native_stage["query"]) == ("COMPLETED", native.search_queries[0])

    # The next adaptive round and a restarted worker share the same daily budget.
    later = _engine(store, product, native, web, telegram_hints=["another topic"], telegram_only=True)
    await later.discover(product, [icp])
    native_stage = next(r for r in later.last_telegram_stage_queue["stages"] if r["stage"] == "native")
    assert native_stage["status"] == "DEFERRED_COOLDOWN"
    assert native_stage["next_attempt_at"] and native_stage["query"] is None
    assert len(native.search_queries) == 1
    assert web.calls == []


@pytest.mark.asyncio
async def test_periodic_search_stages_unassessed_native_peers_without_rechecking_saved_ones(monkeypatch):
    from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue

    store, product, icp = MemoryRuntimeStateStore(), _product(), _icp()
    for n in range(5):
        _registered(store, product, f"saved_femdom_{n}", 41 + n)
    native, web = FakeNative(), PaidSearchSpy()
    engine = _engine(store, product, native, web)
    await engine.discover(product, [icp])
    primary_run = engine.last_telegram_stage_queue["run_id"]
    initial_inspections = list(native.inspected)

    async def forbidden(*args, **kwargs):
        pytest.fail("Periodic discovery must not request audience assessments or publisher access")

    monkeypatch.setattr(TelegramAudienceSemanticFit, "evaluate", forbidden)
    monkeypatch.setattr(CommunityFirstTelegramDiscoveryAdapter, "_writable_for_research", forbidden)

    await engine.prospect_telegram(product, [icp])
    stages = {r["stage"]: r for r in engine.last_telegram_stage_queue["stages"]}
    assert stages["native"]["status"] == "STAGED_UNVERIFIED"
    assert stages["registry"]["link_diagnostics"]["found"] == 0
    assert stages["registry"]["link_diagnostics"]["sources"] == 5
    assert stages["native"]["candidate_count"] == 1
    assert stages["native"]["query"] == native.search_queries[0]
    assert stages["paid"]["status"] == "NOT_APPLICABLE"
    assert TelegramDiscoveryStageQueue.latest(store, product.id)["run_id"] == primary_run
    staged = next(row for row in store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)
                  if row["canonical_key"] == "telegram:91:community")
    assert staged["audience_fit"]["status"] == "UNKNOWN"
    assert staged["native_snapshot"]["native_research_status"] == "VERIFIED"
    assert staged["native_snapshot"]["actionability"] == "RESEARCH_ONLY"
    assert staged["native_snapshot"]["action_target_url"] is None
    assert not engine._native_no_fit_confirmed(product, [_icp()])

    await _engine(store, product, native, web).prospect_telegram(product, [icp])

    assert native.inspected == initial_inspections
    assert len(native.search_queries) == 1
    assert web.calls == []


@pytest.mark.asyncio
async def test_long_shared_product_context_preserves_segments_and_rotates_beyond_seven_days():
    store, product, native = MemoryRuntimeStateStore(), _product(), EmptyNative()
    product.name = "Bright Garden"
    product.problem_or_desire = (
        "Help families plan seasonal planting and keep a reliable record of local projects"
    )
    adapter = CommunityFirstTelegramDiscoveryAdapter(research_connector=native, store=store)
    segments = []
    for title in ("Balcony growers", "Allotment owners", "School gardeners", "Urban farmers"):
        icp = _icp()
        icp.title = title
        icp.alternatives = [title + " clubs"]
        segments.append(icp)
    start = datetime(2026, 12, 1, tzinfo=UTC)
    for day in range(12):
        await adapter.replenish_native(
            product, segments, now=start + timedelta(days=day), confirmed_count=None, prospect_only=True,
        )
    assert len(set(native.search_queries)) == 12
    assert all(len(query) <= 96 and "Bright Garden" in query for query in native.search_queries)
    assert all(any(segment.title in q for q in native.search_queries) for segment in segments)


@pytest.mark.asyncio
async def test_hinted_search_reports_only_the_executed_hypothesis():
    from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue

    store, product, native = MemoryRuntimeStateStore(), _product(), EmptyNative()
    hints = ["local discussion circles", "reading groups", "community fairs", "neighborhood clubs"]
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=native, store=store, adaptive_hints=hints,
    )
    start = datetime(2026, 12, 1, tzinfo=UTC)
    for hours, expected in ((0, hints[0]), (1, None), (24, hints[1])):
        now = start + timedelta(hours=hours)
        queue = TelegramDiscoveryStageQueue(store, product.id, now=now)
        await adapter.replenish_native(product, [_icp()], confirmed_count=None, queue=queue, now=now)
        stage = next(row for row in queue.snapshot()["stages"] if row["stage"] == "native")
        assert stage["hypothesis"] == expected
        if expected is not None:
            assert expected in stage["query"] == native.search_queries[-1]
        else:
            assert stage["query"] is None


@pytest.mark.asyncio
async def test_daily_initial_search_alternates_with_hints_deferred_by_earlier_daily_claims():
    store, product, native, icp = MemoryRuntimeStateStore(), _product(), EmptyNative(), _icp()
    hints = ["local reading circles", "neighborhood clubs"]
    start = datetime(2026, 12, 1, tzinfo=UTC)
    attempted = []
    for day in range(4):
        now = start + timedelta(days=day)
        regular = CommunityFirstTelegramDiscoveryAdapter(research_connector=native, store=store)
        await regular.replenish_native(product, [icp], confirmed_count=0, now=now)
        state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
        attempted.append(state["last_query_hypothesis"])
        hinted = CommunityFirstTelegramDiscoveryAdapter(
            research_connector=native, store=store, adaptive_hints=hints,
        )
        await hinted.replenish_native(product, [icp], confirmed_count=None, now=now + timedelta(minutes=1))
        assert len(native.search_queries) == day + 1
    assert attempted == [None, hints[0], None, hints[1]]

    product.name = "Different product"
    await regular.replenish_native(product, [icp], confirmed_count=0, now=start + timedelta(days=4))
    await regular.replenish_native(product, [icp], confirmed_count=0, now=start + timedelta(days=5))
    assert not any(hint in query for query in native.search_queries[-2:] for hint in hints)


@pytest.mark.asyncio
async def test_native_diagnostics_count_inspected_peers_before_qualification_without_recounting_known_ids():
    from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
    from app.telegram_research import PartialTelegramSnapshots

    store, product = MemoryRuntimeStateStore(), _product()
    _registered(store, product, "saved_group", 42)
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, "pending", {
        "product_id": str(product.id), "metadata": {"handle": "pending_group", "telegram_entity_id": 43},
    })
    calls = []

    class Transport:
        async def discover_public(self, query, *args, **kwargs):
            calls.append(query)
            return PartialTelegramSnapshots([
                _snapshot("saved_group", 42), _snapshot("pending_group", 43),
                _snapshot("example_new_group", 44), _snapshot("example_new_group", 44),
            ])

    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=TelegramResearchConnector(Transport()), store=store,
    )
    queue = TelegramDiscoveryStageQueue(store, product.id)
    await adapter.replenish_native(product, [_icp()], confirmed_count=None, queue=queue)
    row = queue.snapshot()["stages"][1]
    assert row["inspected_count"] == 2
    assert row["unseen_count"] == 1
    assert row["inspection_partial"] is True
    assert "example_new_group" not in str(row)
    from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService

    service = CustomerTelegramDiscoveryService(store)
    assert service._candidate_handles(row, product.id) == ["example_new_group"]
    assert service._candidate_handles(row, uuid4()) is None
    assert service._candidate_handles({**row, "candidate_refs": ["fake_handle"]}, product.id) is None
    later = TelegramDiscoveryStageQueue(store, product.id)
    await adapter.replenish_native(product, [_icp()], confirmed_count=None, queue=later)
    assert later.snapshot()["stages"][1]["status"] == "DEFERRED_COOLDOWN"
    assert "inspected_count" not in later.snapshot()["stages"][1]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_partial_native_search_with_no_usable_returned_peer_never_qualifies_for_paid_search():
    from app.telegram_research import PartialTelegramSnapshots, TelegramResearchConnector

    class PartialTransport:
        async def discover_public(self, *args, **kwargs):
            return PartialTelegramSnapshots([_snapshot("not_a_community_bot", 91)])

    store, product = MemoryRuntimeStateStore(), _product()
    native = TelegramResearchConnector(PartialTransport())
    engine = _engine(store, product, native, PaidSearchSpy())
    await engine.discover(product, [_icp()])
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_status"] == "RETRYABLE_FAILED"
    assert not engine._native_no_fit_confirmed(product, [_icp()])


@pytest.mark.asyncio
async def test_prospecting_can_find_the_new_owner_of_a_rejected_peers_username():
    from app.telegram_community_registry import TelegramCommunityRegistry
    from app.telegram_research import TelegramResearchConnector

    store, product = MemoryRuntimeStateStore(), _product()
    handle = "new_femdom_group_1"
    registry = TelegramCommunityRegistry(store)
    registry.review(
        product_id=product.id, canonical_key="telegram:41:community", title="Old group",
        url=f"https://t.me/{handle}", kind="GROUP", decision="REJECTED", reason="USER_REJECTED",
        metadata={"handle": handle, "telegram_entity_id": 41, "native_research_status": "VERIFIED",
                  "source_checked_at": (datetime.now(UTC) - timedelta(days=1)).isoformat()},
    )

    class Transport:
        supports_peer_exclusions = True
        async def discover_public(self, *args, **kwargs):
            assert 41 in kwargs["excluded_entity_ids"] and handle not in kwargs["excluded_handles"]
            return [_snapshot(handle, 42)]

    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=TelegramResearchConnector(Transport()), store=store,
    )
    found, = await adapter.replenish_native(product, [_icp()], confirmed_count=None, prospect_only=True)
    assert found.metadata["telegram_entity_id"] == 42
    row, = registry.list_for_product(product.id)
    assert row["native_snapshot"]["telegram_entity_id"] == 42
    assert registry.hydrate_metadata(row)["audience_decision"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_empty_periodic_search_never_qualifies_as_a_no_fit_for_paid_fallback():
    store, product = MemoryRuntimeStateStore(), _product()
    native, web = EmptyNative(), PaidSearchSpy()
    engine = _engine(store, product, native, web)

    await engine.prospect_telegram(product, [_icp()])

    assert len(native.search_queries) == 1
    state = store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id))
    assert state["last_status"] == "NO_NEW_COMMUNITIES"
    stage = next(r for r in engine.last_telegram_stage_queue["stages"] if r["stage"] == "native")
    assert (stage["status"], stage["candidate_count"]) == ("COMPLETED", 0)
    assert not engine._native_no_fit_confirmed(product, [_icp()])
    assert web.calls == []


@pytest.mark.asyncio
async def test_cached_native_queries_record_the_next_available_date_without_an_attempt(monkeypatch):
    from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue

    store, product, icp, native = MemoryRuntimeStateStore(), _product(), _icp(), EmptyNative()
    adapter = CommunityFirstTelegramDiscoveryAdapter(research_connector=native, store=store)
    request = adapter.build_requests(product, icp)[0]
    monkeypatch.setattr(adapter, "build_requests", lambda *args: [request])
    start = datetime(2026, 12, 1, 10, tzinfo=UTC)
    await adapter.replenish_native(product, [icp], confirmed_count=None, now=start)

    queue = TelegramDiscoveryStageQueue(store, product.id, now=start + timedelta(days=1))
    await adapter.replenish_native(
        product, [icp], confirmed_count=None, now=start + timedelta(days=1), queue=queue,
    )
    stage = next(row for row in queue.snapshot()["stages"] if row["stage"] == "native")
    assert stage["reason"] == "NATIVE_QUERY_HISTORY"
    assert stage["next_attempt_at"] == (start + timedelta(days=7)).isoformat()
    assert stage["query"] is None
    assert len(native.search_queries) == 1


@pytest.mark.asyncio
async def test_expansion_still_respects_the_mandates_enabled_platforms():
    store, product, icp = MemoryRuntimeStateStore(), _product(), _icp()
    native, web = FakeNative(), PaidSearchSpy()
    engine = _engine(store, product, native, web, telegram_hints=["local groups"], telegram_only=True)
    store.put(GROWTH_MANDATE_NAMESPACE, str(product.id),
              {"status": "ACTIVE", "allowed_platforms": ["REDDIT"]})

    await engine.prospect_telegram(product, [icp])
    assert await engine.discover(product, [icp]) == []
    assert native.search_queries == [] and native.inspected == []
    assert web.calls == []


@pytest.mark.asyncio
async def test_selected_saved_post_link_enters_normal_peer_verification_before_web_search():
    store, product, native, web = MemoryRuntimeStateStore(), _product(), EmptyNative(), ForbiddenWeb()
    _registered(store, product, "saved_femdom_1", 42)
    key = f"{product.id}:entity:42"
    source = store.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key)
    source["native_snapshot"]["recent_context"] = [
        {"message_id": 13, "text": "Related community", "linked_post_urls": ["https://t.me/saved_femdom_2/88"]},
    ]
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key, source)
    engine = _engine(store, product, native, web)

    await engine.discover(product, [_icp()])

    assert any("saved_femdom_2" in batch for batch in native.inspected)
    linked = store.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, f"{product.id}:entity:43")
    assert linked["native_snapshot"]["native_research_status"] == "VERIFIED"
    assert engine.last_telegram_stage_queue["stages"][0]["linked_community_count"] == 1
    assert web.calls == 0


@pytest.mark.asyncio
async def test_new_button_gets_one_existing_slot_during_an_unfinished_registry_rotation():
    store, product, native, web = MemoryRuntimeStateStore(), _product(), EmptyNative(), ForbiddenWeb()
    rotation = [f"saved_femdom_{index}" for index in range(1, 19)]
    for index, handle in enumerate(rotation, 42):
        _registered(store, product, handle, index)
    cursor = "telegram_registered_native_refresh_cursor"
    store.put(cursor, str(product.id), {"rotation": rotation})
    key = f"{product.id}:entity:42"
    source = store.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key)
    source["native_snapshot"]["recent_context"] = [{
        "message_id": 13, "text": "Подробнее",
        "linked_community_urls": ["https://t.me/saved_femdom_19", "https://t.me/saved_femdom_20"],
    }]
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key, source)
    engine = _engine(store, product, native, web)
    await engine.discover(product, [_icp()])
    inspected = [handle for batch in native.inspected for handle in batch]
    assert len(inspected) == 3
    assert set(inspected) == {"saved_femdom_1", "saved_femdom_2", "saved_femdom_19"}
    assert store.get(cursor, str(product.id))["rotation"] == rotation[2:]
    stage = engine.last_telegram_stage_queue["stages"][0]
    assert stage["linked_community_count"] == 2
    assert stage["link_diagnostics"]["sources"] == 18
    assert stage["link_diagnostics"]["found"] == stage["link_diagnostics"]["added"] == 2
    assert web.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("another_group", [False, True])
async def test_saved_groups_do_not_satisfy_channel_shortage_or_fund_more_searches(another_group):
    from app.telegram_tgstat_catalog import TGStatCatalogExpansion

    class EmptySearch(FakeNative):
        async def discover(self, *, query, known_handles):
            self.search_queries.append(query)
            return []

    class Source:
        calls = []

        async def fetch(self, *, category, surface):
            self.calls.append((category, surface))
            return []

    store, product = MemoryRuntimeStateStore(), _product()
    for n in range(5):
        _registered(store, product, f"saved_femdom_{n}", 41 + n)
    native, web, source = FakeNative() if another_group else EmptySearch(), ForbiddenWeb(), Source()
    engine = _engine(
        store, product, native, web,
        catalog_expansion=TGStatCatalogExpansion(store, source=source, enabled=True),
    )
    mandate = store.get(GROWTH_MANDATE_NAMESPACE, str(product.id))
    mandate["allowed_actions"] = ["COMMENT", "REPLY", "STANDALONE_POST"]
    store.put(GROWTH_MANDATE_NAMESPACE, str(product.id), mandate)
    icps = [_icp()]
    for _ in range(2):
        found = await engine.discover(product, icps, max_opportunities=20)
        assert len(found) >= 3
    assert len(native.search_queries) == 1 and native.search_queries[0].endswith(" channel")
    assert source.calls == [("erotica", "channels")]
    assert web.calls == 0


def test_registry_only_counts_free_targets_in_the_current_account_and_project_languages():
    from app.telegram_publisher_access import TelegramPublisherAccessGate
    from app.telegram_search_surfaces import registry_gaps

    store, product, project = MemoryRuntimeStateStore(), _product(), uuid4()
    publisher = TelegramPublisherAccessGate(store)
    store.put(GROWTH_MANDATE_NAMESPACE, str(product.id), {"allowed_actions": ["COMMENT", "REPLY"]})
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(product.id),
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 8})
    actor = str(uuid4())
    store.put("distribution_identity", actor, {
        "id": actor, "platform": "TELEGRAM",
        "profile_config": {"customer_project_id": str(project), "telegram_user_id": 8},
    })
    now = datetime.now(UTC).isoformat()

    def target(handle, kind, mode, peer):
        url = f"https://t.me/{handle}/9"
        return SimpleNamespace(kind=kind, metadata={
            "handle": handle, "telegram_entity_id": peer, "native_research_status": "VERIFIED",
            "action_target_mode": mode, "action_target_url": url, "action_target_specific": True,
            "source_checked_at": now, "recent_context": [{
                "url": url, "published_at": now, "text": "Where can we find the schedule for this weekend?",
            }],
        })

    channel = target("channel_news", "CHANNEL", "CHANNEL_COMMENT", 89)
    group = target("chat_room", "GROUP", "GROUP_REPLY", 90)

    def gaps():
        return registry_gaps(store, product.id, [group, channel, channel], ("en", "ru"), publisher)

    assert gaps() == ("CHANNEL", "GROUP")
    memory = publisher.restrictions
    for candidate in (group, channel):
        memory.observe_preflight(
            project, SimpleNamespace(handle=candidate.metadata["handle"], status="READY", post_id=9),
            account_key=memory.account_key(project),
        )
    assert gaps() == ()
    store.put("distribution_experiment", "experiment", {"product_id": str(product.id), "action_id": "action"})
    action = {
        "status": "PREPARED", "action_type": "COMMENT", "platform": "TELEGRAM",
        "target_url": "https://t.me/previous_handle/9",
        "operational_metadata": {"telegram_target_entity_id": 89},
    }
    store.put("distribution_action", "action", {**action, "distribution_identity_id": str(uuid4())})
    assert gaps() == ()
    store.put("distribution_action", "action", {**action, "distribution_identity_id": actor})
    assert gaps() == ("CHANNEL",)
    group.metadata["recent_context"][0]["text"] = "У нас сьогодні буде зустріч для всіх учасників групи"
    assert gaps() == ("CHANNEL", "GROUP")
    store.put(GROWTH_MANDATE_NAMESPACE, str(product.id), {"allowed_actions": ["REPLY"]})
    assert gaps() == ("GROUP",)


@pytest.mark.asyncio
@pytest.mark.parametrize(("scenario", "expected"), [
    ("ready", "COMPLETED_BILLING_UNKNOWN"),
    ("pilot", "COMPLETED_BILLING_UNKNOWN"),
    ("other_project", "PAID_PROJECT_NOT_ALLOWED"),
    ("invalid_project", "PAID_PROJECT_NOT_ALLOWED"),
    ("http_403", "CATALOG_NOT_EXHAUSTED"),
    ("http_429", "CATALOG_NOT_EXHAUSTED"),
    ("http_503", "CATALOG_NOT_EXHAUSTED"),
    ("cached", "COMPLETED_BILLING_UNKNOWN"),
    ("cached_stale", "CATALOG_NOT_EXHAUSTED"),
    ("cached_wrong_project", "CATALOG_NOT_EXHAUSTED"),
    ("cached_other_surface", "CATALOG_NOT_EXHAUSTED"),
    ("cached_other_category", "CATALOG_NOT_EXHAUSTED"),
    ("cached_changed_audience", "CATALOG_NOT_EXHAUSTED"),
    ("cached_missing_context", "CATALOG_NOT_EXHAUSTED"),
    ("cached_error", "CATALOG_NOT_EXHAUSTED"),
    ("cached_missing_claim", "CATALOG_NOT_EXHAUSTED"),
    ("disabled", "PAID_SEARCH_DISABLED"),
    ("no_budget", "COST_ENVELOPE_NOT_CONFIGURED"),
    ("exhausted", "MONTHLY_BUDGET_INSUFFICIENT"),
    ("no_report", "SHORTAGE_UNCONFIRMED"),
    ("legacy_report", "SHORTAGE_UNCONFIRMED"),
    ("stale_report", "SHORTAGE_UNCONFIRMED"),
    ("paused", "SHORTAGE_UNCONFIRMED"),
    ("opted_out", "SHORTAGE_UNCONFIRMED"),
    ("expired", "SHORTAGE_UNCONFIRMED"),
    ("revoked", "SHORTAGE_UNCONFIRMED"),
    ("disconnected", "SHORTAGE_UNCONFIRMED"),
    ("catalog_disabled", "CATALOG_NOT_EXHAUSTED"),
    ("catalog_error", "CATALOG_NOT_EXHAUSTED"),
    ("staged", "FREE_LEADS_PENDING"),
    ("adaptive", "ADAPTIVE_FREE_ONLY"),
])
async def test_saved_groups_do_not_mask_channel_deficit_or_unlock_web(monkeypatch, scenario, expected):
    from test_autonomous_opportunity_refresh import _mandate

    from app.community_first_telegram_adapter import native_audience_scope
    from app.telegram_tgstat_catalog import (
        TGSTAT_CATALOG_DAILY_CLAIM_NAMESPACE,
        TGSTAT_CATALOG_RUN_NAMESPACE,
        TGStatCatalogError,
        TGStatCatalogExpansion,
    )

    store, product, project = MemoryRuntimeStateStore(), _product(), str(uuid4())
    product.telegram_search_languages = ["ru", "en"]
    native, web, key = EmptyNative(), PaidSearchSpy(), str(product.id)
    TelegramCommunityRegistry(store).upsert(
        product_id=product.id, canonical_key="telegram:42:community", title="FemDom",
        url="https://t.me/saved_femdom_1", kind="GROUP",
        metadata={"handle": "saved_femdom_1", "telegram_entity_id": 42, "native_research_status": "VERIFIED",
                  "community_fit_pass": True, "access_state": "PUBLIC"},
    )

    class Source:
        async def fetch(self, *, category, surface):
            assert (category, surface) == ("erotica", "channels")
            if scenario.startswith("http_"):
                raise TGStatCatalogError(f"TGSTAT_{scenario.upper()}")
            if scenario == "catalog_error":
                raise TGStatCatalogError("RESPONSE_TOO_LARGE")
            handle = "new_channel" if scenario == "staged" else "saved_femdom_1"
            return [{"username": handle, "title": "FemDom", "type": "channel",
                     "source_url": f"https://tgstat.com/ru/channel/@{handle}"}]

    monkeypatch.setattr("app.community_first_audience_engine.get_settings", lambda: SimpleNamespace(
        telegram_catalog_discovery_enabled=scenario != "catalog_disabled",
        telegram_paid_discovery_enabled=scenario != "disabled",
        telegram_paid_discovery_project_id={
            "pilot": project, "disabled": project,
            "other_project": str(uuid4()), "invalid_project": "invalid",
            "http_403": project, "http_429": project, "http_503": project,
        }.get(scenario),
        telegram_paid_discovery_monthly_budget_usd=None if scenario == "no_budget" else "1.00",
        telegram_paid_discovery_query_reservation_usd="2" if scenario == "exhausted" else "0.25",
    ))
    catalog = TGStatCatalogExpansion(store, source=Source(), enabled=scenario != "catalog_disabled")
    engine = _engine(store, product, native, web, catalog_expansion=catalog, telegram_only=True,
                     telegram_hints=["reading clubs"] if scenario == "adaptive" else [])
    mandate = _mandate().model_dump(mode="json")
    if scenario == "expired":
        mandate["effective_until"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    store.put(GROWTH_MANDATE_NAMESPACE, key, {**mandate, "product_id": key})
    store.put("customer_telegram_connection", project, {
        "status": "DISCONNECTED" if scenario == "disconnected" else "ACTIVE",
    })
    if scenario == "revoked":
        store.put("customer_telegram_automation_authorization", project, {"status": "REVOKED"})
    store.put("customer_acquisition_projects", project, {
        "id": project, "product_id": key, "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
        "channel_preferences": {"TELEGRAM": "OFF" if scenario == "opted_out" else "AUTO"},
        "status": "PAUSED" if scenario == "paused" else "ACTIVE",
    })
    if scenario != "no_report":
        checked = datetime.now(UTC) - timedelta(days=7 if scenario == "stale_report" else 0)
        store.put("autonomous_opportunity_refresh", key, {
            "status": "REFRESHED", "product_id": key, "telegram_preflight_project_id": project,
            "last_success_at": checked.isoformat(), "telegram_draftable_target_count": 0,
            "telegram_target_selection": {
                "partial": False, "total": 0, "targets": [],
                **({} if scenario == "legacy_report" else {"draftable_groups": 0, "draftable_channels": 0}),
            },
        })
    icps = [_icp()]
    if scenario.startswith("cached"):
        # TGStat ran six hours before Telegram's own cooldown expired.
        checked = datetime.now(UTC) - timedelta(hours=6)
        result = await catalog.replenish(
            product, icps, confirmed_count=1, now=checked, surface_gaps=("CHANNEL",),
            project_id=project, audience_scope=native_audience_scope(store, product, icps),
        )
        assert result["status"] == "NO_NEW_COMMUNITIES"
        state = store.get(TGSTAT_CATALOG_RUN_NAMESPACE, key)
        state.update({
            "cached_stale": {"last_attempt_at": (checked - timedelta(days=2)).isoformat()},
            "cached_wrong_project": {"project_id": str(uuid4())},
            "cached_other_surface": {"surface": "chats"},
            "cached_other_category": {"category": "education"},
            "cached_changed_audience": {"audience_scope": ["old", "en"]},
            "cached_missing_context": {"audience_scope": None},
            "cached_error": {"status": "FORMAT_UNKNOWN"},
        }.get(scenario, {}))
        store.put(TGSTAT_CATALOG_RUN_NAMESPACE, key, state)
        if scenario == "cached_missing_claim":
            store.delete(TGSTAT_CATALOG_DAILY_CLAIM_NAMESPACE, f"{key}:{checked.date().isoformat()}")
    await engine.discover(product, icps, max_opportunities=9)
    stages = {row["stage"]: row for row in engine.last_telegram_stage_queue["stages"]}
    assert stages["paid"]["reason"] == expected, stages
    assert stages["paid"]["status"] != "NOT_APPLICABLE"
    assert len(web.calls) == len(store.list_namespace(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE)) == (
        1 if scenario in {"ready", "pilot", "cached"} else 0
    )
    if scenario.startswith("http_"):
        assert stages["catalog"]["reason"] == f"TGSTAT_{scenario.upper()}"
        assert stages["catalog"]["catalog_wait"] == "PARTIZAN_24H"
    if scenario == "catalog_error":
        assert stages["catalog"]["status"] == "FAILED_RETRYABLE"
    if scenario == "cached":
        assert stages["catalog"]["reason"] == "RECENT_CATALOG_NO_NEW_COMMUNITIES"
        assert stages["catalog"]["next_attempt_at"] == state["next_attempt_at"]
        assert store.get(TGSTAT_CATALOG_RUN_NAMESPACE, key) == state
    if scenario in {"ready", "pilot", "cached"}:
        assert "Telegram канал" in web.calls[0]
        assert stages["paid"]["query_language"] == stages["native"]["query_language"] == "ru"
        await engine.discover(product, icps, max_opportunities=9)
        assert len(web.calls) == 1
        assert engine.last_paid_fallback_gate == "NATIVE_FORMAT_NOT_CONFIRMED"
