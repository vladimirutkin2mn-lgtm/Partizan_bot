"""A targeted hub read is one native turn, followed by the shared verification queue."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_telegram_similar_channels import EN, NOW, Transport, attempt, save
from test_telegram_similar_channels import case as case

from app.community_first_audience_engine import CommunityFirstAudienceIntelligenceEngine
from app.community_first_telegram_adapter import (
    TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE,
    TELEGRAM_NATIVE_REPLENISH_NAMESPACE,
)
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_research import TelegramFloodWaitError, TelegramHubPost, TelegramResearchConnector


class HubTransport(Transport):
    supports_channel_hubs = True
    supports_channel_recommendations = False

    def __init__(self):
        super().__init__()
        # Two qualifying posts with overlap; the transport emits only the new
        # addresses for the second post after confirming that it was a hub.
        self.hubs = [
            TelegramHubPost(20, tuple(f"reading_{i:02d}" for i in range(30))),
            TelegramHubPost(19, ("reading_30",)),
        ]

    async def find_public_channel_hubs(self, *, seed_entity_id, seed_handle):
        self.calls.append(("hub", seed_entity_id, seed_handle))
        if isinstance(self.hubs, Exception):
            raise self.hubs
        return self.hubs

    async def inspect_known(self, handles, *, recent_message_limit):
        self.calls.append(("inspect", tuple(handles), recent_message_limit))
        return []


@pytest.fixture
def hub(case):
    transport = HubTransport()
    case.transport = transport
    case.adapter._research_connector = TelegramResearchConnector(transport)
    save(case)
    return case


def state(case):
    return case.store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(case.product.id))


def pending(case):
    return {
        row["metadata"]["handle"]: case.registry.hydrate_metadata(row)
        for row in case.registry.list_for_product(case.product.id)
        if row["metadata"].get("source_type") == "TELEGRAM_HUB_POST"
    }


async def test_full_hub_backlog_is_released_in_bounded_batches_without_second_read(hub, monkeypatch):
    evaluator = AsyncMock(side_effect=AssertionError("Hub extraction must never invoke the model"))
    monkeypatch.setattr(hub.adapter._semantic_fit, "evaluate", evaluator)
    initial = await attempt(hub)
    assert initial["source"] == "TELETHON_NATIVE"
    report = await attempt(hub, 6)
    assert report["source"] == "TELEGRAM_HUB_POST"
    assert (report["hub_requested"], report["hub_posts"], report["hub_found"]) == (True, 2, 31)
    assert (report["hub_reserved"], report["hub_released"], report["candidate_count"]) == (31, 3, 3)
    assert len(state(hub)["hub_reserve"]) == 28
    assert len(pending(hub)) == 3
    assert state(hub)["conclusive_no_fit"] is False
    assert "reading_" not in str(report) and "books_seed" not in str(report)
    assert all(
        meta["audience_decision"] == "UNKNOWN"
        and meta["native_research_status"] == "NOT_CHECKED"
        and not meta.get("publisher_permission_verified")
        and not meta.get("action_target_url")
        for meta in pending(hub).values()
    )
    later = await attempt(hub, 12)
    assert later["source"] == "TELEGRAM_HUB_POST" and later["hub_requested"] is False
    assert later["hub_released"] == 3 and len(pending(hub)) == 6
    assert len(state(hub)["hub_reserve"]) == 25
    assert [c for c in hub.transport.calls if isinstance(c, tuple)] == [("hub", 45, "books_seed")]
    # The observed pending verification queue is full. Neither another hub
    # request nor another reserve release is allowed; ordinary search rotation
    # keeps its existing turn without allocating an extra hub slot.
    later = await attempt(hub, 18)
    assert later["source"] == "TELETHON_NATIVE"
    assert len(pending(hub)) == 6
    assert len(hub.store.list_namespace(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE)) == 3
    evaluator.assert_not_awaited()


@pytest.mark.parametrize("options", [
    {"prospect_only": True},
    {"confirmed_count": 3, "language_coverage": {"en": 3}, "surface_gaps": ()},
    {"allow_hub_search": False},
])
async def test_hub_search_never_runs_without_real_shortage_or_in_parallel_source(hub, options):
    await attempt(hub)
    await attempt(hub, 24, **options)
    assert not any(isinstance(item, tuple) and item[0] == "hub" for item in hub.transport.calls)
    assert not state(hub).get("hub_reserve")


async def test_existing_unverified_lead_defers_targeted_history(hub):
    await attempt(hub)
    hub.registry.stage_public_handle_if_new(
        product_id=hub.product.id, handle="queued_existing", kind="UNKNOWN", title="queued_existing",
        metadata={"source_type": "TELEGRAM_LINK", "hub_staged_at": (NOW + timedelta(hours=3)).isoformat()},
    )
    assert (await attempt(hub, 6))["source"] == "TELETHON_NATIVE"
    assert not any(isinstance(item, tuple) for item in hub.transport.calls)


async def test_hub_flood_wait_blocks_all_research_without_paid_no_fit(hub):
    await attempt(hub)
    err = TelegramFloodWaitError(1200)
    err.history_requested = True
    hub.transport.hubs = err
    report = await attempt(hub, 6)
    assert report["status"] == "DEFERRED_RATE_LIMIT"
    assert report["hub_requested"] is True
    assert state(hub)["conclusive_no_fit"] is False
    assert research_flood_wait_until(hub.store, now=NOW + timedelta(hours=6)) is not None
    assert (await attempt(hub, 6.1))["status"] == "DEFERRED_RATE_LIMIT"
    assert len(hub.transport.calls) == 2


async def test_trial_started_during_read_discards_result_and_reserve(hub, monkeypatch):
    await attempt(hub)
    old = hub.transport.find_public_channel_hubs

    async def during_call(**kwargs):
        result = await old(**kwargs)
        monkeypatch.setattr(hub.adapter, "_hub_trial_clear", lambda *a: False)
        return result

    monkeypatch.setattr(hub.transport, "find_public_channel_hubs", during_call)
    report = await attempt(hub, 6)
    assert report["status"] == "FAILED_RETRYABLE"
    assert not state(hub).get("hub_reserve") and not pending(hub)
    assert state(hub)["conclusive_no_fit"] is False


async def test_hub_result_stops_catalog_and_paid_fallback_and_is_publicly_explained(hub):
    at = datetime.now(UTC)
    save(hub, source_checked_at=at.isoformat(), recent_context=[
        {"message_id": 3, "published_at": at.isoformat(), "text": EN},
    ])
    # First ordinary attempt at a prior due time. The real engine then
    # evaluates the next slot using its ordinary clock and queue.
    await hub.adapter.replenish_native(
        hub.product, hub.icps, confirmed_count=0, surface_gaps=("CHANNEL",),
        language_coverage={"en": 0}, now=at - timedelta(hours=7),
    )
    queue = TelegramDiscoveryStageQueue(hub.store, hub.product.id)
    engine = CommunityFirstAudienceIntelligenceEngine(object(), store=hub.store, catalog_expansion=object())
    candidates, catalog = await engine._free_telegram_sources(
        hub.adapter, hub.product, hub.icps, queue, confirmed_count=0,
        language_coverage={"en": 0}, linked_count=0, surface_gaps=("CHANNEL",),
    )
    assert not candidates and catalog["hub_count"] == 3 and catalog["hub_reserved"] == 31
    assert catalog["status"] == "HUB_COMMUNITIES_STAGED"
    assert engine._registry_web_gate(
        hub.product, hub.icps, hub.adapter, queue, ("CHANNEL",), catalog, candidates,
    ) == "FREE_LEADS_PENDING"
    views = CustomerTelegramDiscoveryService(hub.store)._public_stages(
        queue.snapshot(), product_id=hub.product.id,
    )
    view = next(v for v in views if v.stage == "native")
    assert view.label == "Curated Telegram posts"
    assert view.hub_found == 31 and view.hub_reserved == 31 and view.hub_released == 3
    assert not view.search_query
    assert "reading_" not in str(view.model_dump())
    # Next standard registry refresh can inspect these unknown addresses;
    # the hub source did not implement a separate suitability workflow.
    await hub.adapter.refresh_registered(hub.product, hub.icps)
    inspected = [handle for call in hub.transport.calls if isinstance(call, tuple) and call[0] == "inspect"
                 for handle in call[1]]
    assert set(inspected).intersection(pending(hub))
    assert len(inspected) <= 3


async def test_hub_empty_does_not_become_a_native_text_miss(hub):
    await attempt(hub)
    hub.transport.hubs = []
    report = await attempt(hub, 6)
    assert report["reason"] == "HUB_POSTS_EMPTY"
    assert report["hub_requested"] is True and report["hub_found"] == 0
    assert state(hub)["conclusive_no_fit"] is False


async def test_existing_web_reserve_gets_priority_over_new_history(hub, monkeypatch):
    at = datetime.now(UTC)
    save(hub, source_checked_at=at.isoformat(), recent_context=[
        {"message_id": 3, "published_at": at.isoformat(), "text": EN},
    ])
    await hub.adapter.replenish_native(
        hub.product, hub.icps, confirmed_count=0, surface_gaps=("CHANNEL",),
        language_coverage={"en": 0}, now=at - timedelta(hours=7),
    )
    queue = TelegramDiscoveryStageQueue(hub.store, hub.product.id)
    engine = CommunityFirstAudienceIntelligenceEngine(object(), store=hub.store)
    engine._searxng.enabled = True
    web_state = {
        "project_id": "owner", "scope": "current", "reserve_size": 1,
        "reserve": [{"handle": "web_pending"}],
    }
    hub.store.put("telegram_searxng_discovery", str(hub.product.id), web_state)
    monkeypatch.setattr("app.telegram_searxng.saved_context", lambda *a: SimpleNamespace(scope="current"))
    assert engine._searxng.has_current_reserve(hub.product, surface_gaps=("CHANNEL",))
    hub.store.put("telegram_searxng_discovery", str(hub.product.id), {**web_state, "scope": "old"})
    assert not engine._searxng.has_current_reserve(hub.product, surface_gaps=("CHANNEL",))
    for malformed in ({"reserve_size": True}, {"reserve": [{}]}):
        hub.store.put("telegram_searxng_discovery", str(hub.product.id), {**web_state, **malformed})
        assert not engine._searxng.has_current_reserve(hub.product, surface_gaps=("CHANNEL",))
    hub.store.put("telegram_searxng_discovery", str(hub.product.id), web_state)
    # The catalog may keep following its existing independent rules, but
    # this native slot must not collect another hub backlog.
    monkeypatch.setattr(engine._catalog_expansion, "replenish", AsyncMock(
        return_value={"status": "DISABLED", "staged_count": 0},
    ))
    await engine._free_telegram_sources(
        hub.adapter, hub.product, hub.icps, queue, confirmed_count=0,
        language_coverage={"en": 0}, linked_count=0, surface_gaps=("CHANNEL",),
    )
    assert not any(isinstance(call, tuple) for call in hub.transport.calls)
    assert not state(hub).get("hub_reserve")


def test_invalid_hub_evidence_does_not_leak_source_or_imply_found():
    from app.telegram_discovery_stage_queue import inspection_diagnostics

    data = {"hub_requested": True, "hub_posts": 1, "hub_found": 121,
            "hub_reserved": 1000, "hub_released": 4, "seed": "private_channel"}
    assert inspection_diagnostics(
        "native", "STAGED_UNVERIFIED", None, data, source="TELEGRAM_HUB_POST",
    ) == {"hub_requested": True}
