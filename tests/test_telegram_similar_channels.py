"""Exercise the ordinary scheduler and registry with a disconnected Telegram connector."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.community_first_audience_engine import CommunityFirstAudienceIntelligenceEngine
from app.community_first_telegram_adapter import (
    TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE,
    TELEGRAM_NATIVE_REPLENISH_NAMESPACE,
    CommunityFirstTelegramDiscoveryAdapter,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_research import TelegramFloodWaitError, TelegramResearchConnector

NOW = datetime(2026, 12, 18, 1, tzinfo=UTC)
EN = "Where can we find the schedule for this weekend?"
RU = "Это сообщение для участников нашего сообщества о встрече в субботу"


class Transport:
    supports_channel_recommendations = True

    def __init__(self):
        self.calls = []
        self.result = []

    async def recommend_public_channels(self, *, seed_entity_id, seed_handle):
        self.calls.append((seed_entity_id, seed_handle))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    async def discover_public(self, query, handles, **options):
        self.calls.append(query)
        return []


@pytest.fixture
def case():
    product = SimpleNamespace(
        id=uuid4(), name="Reading club", language="English", market="any",
        known_audience=["readers"], problem_or_desire="find books", telegram_search_languages=["en"],
    )
    store, transport = MemoryRuntimeStateStore(), Transport()
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=TelegramResearchConnector(transport), store=store,
    )
    icp = SimpleNamespace(id=uuid4(), title="Book collectors", pain="", trigger="", alternatives=[])
    return SimpleNamespace(product=product, store=store, registry=TelegramCommunityRegistry(store),
                           transport=transport, adapter=adapter, icps=[icp])


def save(case, peer=45, handle="books_seed", *, text=EN, decision="CONFIRMED", kind="CHANNEL", **extra):
    return case.registry.upsert(
        product_id=case.product.id, canonical_key=f"telegram:{peer}:community", kind=kind,
        title=handle, url=f"https://t.me/{handle}", metadata={
            "handle": handle, "telegram_entity_id": peer, "source_checked_at": NOW.isoformat(),
            "audience_decision": decision, "native_research_status": "VERIFIED", "surface_kind": kind,
            "publisher_target_eligible": False, "comment_surface": "UNAVAILABLE",
            "recent_context": [{"message_id": 3, "text": text, "published_at": NOW.isoformat()}], **extra,
        },
    )


async def attempt(case, hours=0, **options):
    when = NOW + timedelta(hours=hours)
    queue = TelegramDiscoveryStageQueue(case.store, case.product.id, now=when)
    params = dict(confirmed_count=0, language_coverage={"en": 0}, surface_gaps=("CHANNEL",))
    result = await case.adapter.replenish_native(
        case.product, case.icps, queue=queue, now=when, **{**params, **options},
    )
    assert result == []
    return next(row for row in queue.snapshot()["stages"] if row["stage"] == "native")


async def test_closed_verified_channel_supplies_only_unverified_leads(case, monkeypatch):
    save(case)
    save(case, 46, "books_known", decision="REJECTED")
    monkeypatch.setattr(case.adapter._publisher_access, "restricted_handles", lambda _: {"banned_name"})
    case.transport.result = [
        (45, ("seed_again",)), (46, ("changed_name",)), (47, ("new_alias", "books_known")),
        (48, ("books_main", "banned_name")), (49, ("books_bot",)), (50, ("club_news",)),
        (50, ("alias_for_news",)), (51, ("another_name", "CLUB_NEWS")),
        (52, ("books_more",)), (53, ("books_events",)), (54, ("fourth_book",)),
    ]
    stage = await attempt(case)
    assert case.transport.calls == [(45, "books_seed")]
    assert stage["source"] == "TELEGRAM_SIMILAR" and stage["recommendation_requested"]
    assert stage["status"] == "STAGED_UNVERIFIED" and stage["candidate_count"] == 3
    assert not stage.get("query") and "books_seed" not in str(stage)
    rows = [case.registry.hydrate_metadata(row) for row in case.registry.list_for_product(case.product.id)]
    new = [meta for meta in rows if meta.get("source_type") == "TELEGRAM_SIMILAR"]
    assert {meta["handle"] for meta in new} == {"club_news", "books_more", "books_events"}
    for meta in new:
        assert meta["audience_decision"] == "UNKNOWN" and meta["native_research_status"] == "NOT_CHECKED"
        assert not meta["community_fit_pass"] and not meta["publisher_permission_verified"]
        assert not meta.get("telegram_entity_id") and not meta.get("action_target_url")
    assert (await attempt(case, 5.99))["status"] == "DEFERRED_COOLDOWN"
    assert len(case.transport.calls) == 1


@pytest.mark.parametrize("options", [
    {"decision": "REJECTED"}, {"decision": "UNKNOWN"}, {"kind": "GROUP"}, {"text": RU},
    {"text": "OK"}, {"native_research_status": "NOT_CHECKED"}, {"handle": "joinchat"},
    {"source_checked_at": (NOW - timedelta(days=16)).isoformat()},
])
async def test_ineligible_source_preserves_ordinary_search(case, options):
    save(case, **options)
    assert (await attempt(case))["source"] == "TELETHON_NATIVE"
    assert len(case.transport.calls) == 1 and isinstance(case.transport.calls[0], str)


@pytest.mark.parametrize("options", [
    {"prospect_only": True}, {"surface_gaps": ("GROUP",)}, {"surface_gaps": ()},
    {"language_coverage": None},
])
async def test_no_similar_request_without_measured_channel_shortage(case, options):
    save(case)
    assert (await attempt(case, **options))["source"] == "TELETHON_NATIVE"
    assert all(isinstance(item, str) for item in case.transport.calls)


async def test_same_reservation_and_rotation_cover_keywords_and_recommendations(case):
    save(case)
    save(case, 47, "second_seed")
    for hours in [0, 6, 12, 18]:
        await attempt(case, hours)
    assert len(case.transport.calls) == 4
    assert len(case.store.list_namespace(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE)) == 4
    assert all(isinstance(query, str) for query in case.transport.calls[1:])
    assert (await attempt(case, 23.99))["status"] == "DEFERRED_COOLDOWN"
    await attempt(case, 24)
    assert {case.transport.calls[0], case.transport.calls[-1]} == {(45, "books_seed"), (47, "second_seed")}
    await attempt(case, 30)
    await attempt(case, 48)
    assert isinstance(case.transport.calls[-1], str)
    await attempt(case, 24 * 7)
    assert case.transport.calls[-1] == case.transport.calls[0]


@pytest.mark.parametrize(("response", "reason", "requested"), [
    (None, "SIMILAR_SEED_UNAVAILABLE", False), ([], "SIMILAR_CHANNELS_EMPTY", True),
    ([(45, ("books_seed",))], "SIMILAR_CHANNELS_EMPTY", True),
    (RuntimeError("sensitive detail"), "RETRYABLE_FAILED", False),
])
async def test_missing_seed_and_empty_result_cannot_open_paid_gate(case, response, reason, requested):
    save(case)
    case.transport.result = response
    stage = await attempt(case)
    assert stage["reason"] == reason and stage["recommendation_requested"] is requested
    assert len(case.transport.calls) == 1 and "sensitive detail" not in str(stage)
    state = case.store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(case.product.id))
    assert not state["conclusive_no_fit"] and not state.get("last_explicit_surface")
    assert not state["last_query_hash"] and not state.get("last_query")
    engine = CommunityFirstAudienceIntelligenceEngine(object(), store=case.store)
    assert not engine._native_no_fit_confirmed(case.product, case.icps, state=state)


async def test_shared_flood_wait_and_no_second_search(case):
    save(case)
    wait = TelegramFloodWaitError(100000)
    wait.recommendation_requested = True
    case.transport.result = wait
    stage = await attempt(case)
    until = NOW + timedelta(seconds=100000)
    assert stage["status"] == "DEFERRED_RATE_LIMIT" and stage["recommendation_requested"]
    assert stage["next_attempt_at"] == until.isoformat()
    assert research_flood_wait_until(case.store, now=NOW) == until
    assert (await attempt(case, 24))["status"] == "DEFERRED_RATE_LIMIT"
    assert len(case.transport.calls) == 1


async def test_lost_claim_never_calls_telegram(case, monkeypatch):
    save(case)
    monkeypatch.setattr(case.store, "replace_snapshots", lambda *args: False)
    assert (await attempt(case))["reason"] == "NATIVE_DAY_CLAIMED"
    assert case.transport.calls == []


async def test_recommendations_do_not_invoke_catalog_or_grant_paid_search(case):
    at = datetime.now(UTC)
    row = save(case, source_checked_at=at.isoformat(), recent_context=[
        {"message_id": 1, "published_at": at.isoformat(), "text": EN},
    ])
    assert row["kind"] == "CHANNEL"
    case.transport.result = [(51, ("books_more",))]
    queue = TelegramDiscoveryStageQueue(case.store, case.product.id)
    engine = CommunityFirstAudienceIntelligenceEngine(object(), store=case.store, catalog_expansion=object())
    candidates, catalog = await engine._free_telegram_sources(
        case.adapter, case.product, case.icps, queue, confirmed_count=1,
        language_coverage={"en": 1}, linked_count=0, surface_gaps=("CHANNEL",),
    )
    assert not candidates and catalog["similar_count"] == 1 and catalog["staged_count"] == 0
    assert catalog["status"] == "SIMILAR_CHANNELS_STAGED"
    assert engine._registry_web_gate(
        case.product, case.icps, case.adapter, queue, ("CHANNEL",), catalog, candidates,
    ) == "FREE_LEADS_PENDING"
    assert queue.snapshot()["stages"][2]["status"] == "SKIPPED_OTHER_SOURCE"


async def test_recommendations_do_not_outlive_seed_rejection_in_flight(case, monkeypatch):
    save(case)

    async def reject_seed(**kwargs):
        case.registry.review(
            product_id=case.product.id, canonical_key="telegram:45:community", title="books_seed",
            url="https://t.me/books_seed", kind="CHANNEL",
            metadata={"telegram_entity_id": 45, "handle": "books_seed"},
            decision="REJECTED", reason="audience changed",
        )
        return [(59, ("books_extra",))]

    monkeypatch.setattr(case.transport, "recommend_public_channels", reject_seed)
    stage = await attempt(case)
    assert stage["recommendation_requested"] and stage["candidate_count"] == 0
    assert len(case.registry.list_for_product(case.product.id)) == 1


async def test_new_owner_supersedes_provisional_recommendation_and_peer_can_be_rediscovered(case):
    save(case)
    save(case, 47, "second_seed")
    save(case, 48, "third_seed")
    case.transport.result = [(51, ("old_alias",))]
    assert (await attempt(case))["candidate_count"] == 1
    await attempt(case, 6)
    case.transport.result = [(51, ("current_alias",))]
    assert (await attempt(case, 24))["candidate_count"] == 0
    save(case, 75, "old_alias", decision="REJECTED")
    await attempt(case, 30)
    assert (await attempt(case, 48))["candidate_count"] == 1


async def test_product_and_account_boundaries_apply_before_reservation(case, monkeypatch):
    save(case)
    another = SimpleNamespace(**{**vars(case.product), "id": uuid4()})
    foreign = SimpleNamespace(**{**vars(case), "product": another})
    assert (await attempt(foreign))["source"] == "TELETHON_NATIVE"
    monkeypatch.setattr(case.adapter._publisher_access, "restricted_handles", lambda _: {"books_seed"})
    assert (await attempt(case))["source"] == "TELETHON_NATIVE"
    assert all(isinstance(item, str) for item in case.transport.calls)
