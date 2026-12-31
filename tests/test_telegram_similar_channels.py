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


def pending_channels(case):
    return {
        row["metadata"]["handle"]: case.registry.hydrate_metadata(row)
        for row in case.registry.list_for_product(case.product.id)
        if row["metadata"].get("source_type") == "TELEGRAM_SIMILAR"
    }


async def test_overflow_reaches_registry_without_a_second_recommendation_or_lost_text_turn(case):
    save(case)
    case.transport.result = [(i, (f"reading_{i}",)) for i in range(51, 59)]
    first = await attempt(case)
    assert first["candidate_count"] == 3 and len(pending_channels(case)) == 3
    assert (await attempt(case, 5))["status"] == "DEFERRED_COOLDOWN"
    stage = await attempt(case, 6)
    assert len(pending_channels(case)) == 6
    assert stage["source"] == "TELETHON_NATIVE" and stage["candidate_count"] == 0
    assert stage["similar_released"] == 3 and first["similar_reserved"] == 5
    assert "reading_" not in str(stage) and "reading_" not in str(first)
    assert len(case.transport.calls) == 2 and isinstance(case.transport.calls[-1], str)
    assert len(case.store.list_namespace(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE)) == 2
    assert (await attempt(case, 7))["status"] == "DEFERRED_COOLDOWN"
    await attempt(case, 12)
    assert len(pending_channels(case)) == 6  # do not flood the unverified queue
    for handle in ["reading_54", "reading_55", "reading_56"]:
        meta = pending_channels(case)[handle]
        assert meta["native_research_status"] == "NOT_CHECKED" and meta["audience_decision"] == "UNKNOWN"
        assert meta["actionability"] == "RESEARCH_ONLY" and not meta["publisher_permission_verified"]
        assert not meta.get("telegram_entity_id") and not meta.get("action_target_url")
    save(case, 51, "reading_51", decision="REJECTED")
    save(case, 52, "reading_52", decision="REJECTED")
    await attempt(case, 18)
    assert {"reading_57", "reading_58"} <= set(pending_channels(case))


async def test_only_still_eligible_deferred_names_are_released(case, monkeypatch):
    save(case)
    case.transport.result = [(i, (f"reading_{i}",)) for i in range(51, 54)] + [
        (52, ("repeat_peer",)), (54, ("repeat_alias", "reading_51")), (55, ("joinchat",)),
        (56, ("now_restricted", "blocked_alias")), (57, ("already_seen",)),
        (58, ("other_name",)), (59, ("last_valid",)), (60, ("last_valid",)),
    ]
    stage = await attempt(case)
    assert stage["similar_reserved"] == 4
    save(case, 58, "moved_peer", decision="REJECTED")
    save(case, 70, "already_seen", decision="REJECTED")
    monkeypatch.setattr(case.adapter._publisher_access, "restricted_handles", lambda _: {"blocked_alias"})
    assert (await attempt(case, 6))["similar_released"] == 1
    assert set(pending_channels(case)) == {"reading_51", "reading_52", "reading_53", "last_valid"}


@pytest.mark.parametrize("change", ["scope", "source", "language", "age", "blocked", "missing", "group"])
async def test_deferred_leads_need_current_evidence_and_shortage(case, monkeypatch, change):
    save(case)
    case.transport.result = [(i, (f"reading_{i}",)) for i in range(51, 55)]
    await attempt(case)
    options = {}
    if change == "scope":
        case.icps[0].title = "Different audience"
        case.icps[0].id = uuid4()
    if change == "source":
        case.registry.review(
            product_id=case.product.id, canonical_key="telegram:45:community", title="books_seed",
            url="https://t.me/books_seed", kind="CHANNEL",
            metadata={"telegram_entity_id": 45, "handle": "books_seed"},
            decision="REJECTED", reason="operator rejected seed",
        )
    if change == "language":
        save(case, text=RU, source_checked_at=(NOW + timedelta(hours=2)).isoformat())
    if change == "blocked":
        monkeypatch.setattr(case.adapter._publisher_access, "restricted_handles", lambda _: {"books_seed"})
    if change == "missing":
        options["language_coverage"] = None
    if change == "group":
        options["surface_gaps"] = ("GROUP",)
    case.transport.result = []
    await attempt(case, 168 if change == "age" else 6, **options)
    assert "reading_54" not in pending_channels(case)


async def test_failed_transfer_is_atomic_and_retry_never_reissues_recommendation(case, monkeypatch):
    save(case)
    case.transport.result = [(i, (f"reading_{i}",)) for i in range(51, 55)]
    await attempt(case)
    with monkeypatch.context() as patch:
        patch.setattr(case.store, "replace_snapshots", lambda changes: False)
        await attempt(case, 6)
    assert len(pending_channels(case)) == 3 and len(case.transport.calls) == 1
    await attempt(case, 6)
    assert len(pending_channels(case)) == 4
    assert sum(isinstance(item, tuple) for item in case.transport.calls) == 1


async def test_reserve_bound_and_full_pipeline_keep_local_release_separate_from_a_search(case):
    from app.telegram_catalog_import import import_public_catalog, parse_public_catalog

    now = datetime.now(UTC)
    past = now - timedelta(hours=7)
    save(case, source_checked_at=past.isoformat(), recent_context=[
        {"message_id": 3, "published_at": past.isoformat(), "text": EN},
    ])
    case.transport.result = [(i, (f"reading_{i}",)) for i in range(51, 101)]
    engine = CommunityFirstAudienceIntelligenceEngine(object(), store=case.store, catalog_expansion=object())
    await case.adapter.replenish_native(
        case.product, case.icps, confirmed_count=0, language_coverage={"en": 0},
        surface_gaps=("CHANNEL",), now=past,
    )
    state = case.store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(case.product.id))
    assert len(state["similar_reserve"]) == 21
    imported = parse_public_catalog({"rows": [
        {"type": "channel", "url": "https://t.me/Reading_54"},
        {"type": "channel", "url": "https://t.me/Reading_51"},
    ]}, source="approved-links")
    report = import_public_catalog(
        store=case.store, product_id=case.product.id, source="approved-links",
        communities=imported, commit=True,
    )
    assert report["registry_mutations"] == 1
    queue = TelegramDiscoveryStageQueue(case.store, case.product.id)
    candidates, result = await engine._free_telegram_sources(
        case.adapter, case.product, case.icps, queue, confirmed_count=1,
        language_coverage={"en": 1}, linked_count=0, surface_gaps=("CHANNEL",),
    )
    assert result["similar_count"] == 3 and not candidates
    assert engine._registry_web_gate(
        case.product, case.icps, case.adapter, queue, ("CHANNEL",), result, candidates,
    ) == "FREE_LEADS_PENDING"
    assert set(pending_channels(case)) == {f"reading_{i}" for i in (51, 52, 53, 55, 56, 57)}
    assert len(case.transport.calls) == 2 and isinstance(case.transport.calls[1], str)
    assert len(case.registry.list_for_product(case.product.id)) == 8


async def test_saved_recommendations_cannot_cross_a_flood_pause_or_assigned_window(case, monkeypatch):
    from app import telegram_search_ab as ab
    from app.telegram_native_flood_wait import record_research_flood_wait

    save(case)
    case.transport.result = [(i, (f"reading_{i}",)) for i in range(51, 55)]
    await attempt(case)
    record_research_flood_wait(case.store, 7 * 3600, now=NOW)
    assert (await attempt(case, 6))["reason"] == "TELEGRAM_FLOOD_WAIT"
    with monkeypatch.context() as patch:
        patch.setattr(ab, "assigned", lambda *args: object())
        patch.setattr(ab, "reserve_request", lambda *args, **kw: False)
        assert (await attempt(case, 8))["reason"] == "NATIVE_DAY_CLAIMED"
    assert len(pending_channels(case)) == 3 and len(case.transport.calls) == 1
    assert (await attempt(case, 9))["similar_released"] == 1


@pytest.mark.parametrize("change", ["review", "new_owner"])
async def test_rejecting_the_source_while_promoting_never_commits_stale_leads(case, monkeypatch, change):
    save(case)
    case.transport.result = [(i, (f"reading_{i}",)) for i in range(51, 56)]
    await attempt(case)
    original = case.store.replace_snapshots
    reviews = []

    def concurrent_review(changes):
        if not reviews and any(
            namespace == TELEGRAM_NATIVE_REPLENISH_NAMESPACE and (new or {}).get("last_similar_release_at")
            for namespace, _, _, new in changes
        ):
            if change == "new_owner":
                reviews.append(save(case, peer=485, decision="REJECTED",
                                    source_checked_at=(NOW + timedelta(hours=6)).isoformat()))
            else:
                reviews.append(case.registry.review(
                    product_id=case.product.id, canonical_key="telegram:45:community", title="books_seed",
                    url="https://t.me/books_seed", kind="CHANNEL",
                    metadata={"telegram_entity_id": 45, "handle": "books_seed"},
                    decision="REJECTED", reason="operator rejected seed",
                ))
        return original(changes)

    monkeypatch.setattr(case.store, "replace_snapshots", concurrent_review)
    stage = await attempt(case, 6)
    assert reviews and "similar_released" not in stage
    assert len(pending_channels(case)) == 3
    state = case.store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(case.product.id))
    assert len(state["similar_reserve"]) == 2
    # The next pass revalidates the origin and discards the obsolete batch.
    await attempt(case, 12)
    assert len(pending_channels(case)) == 3
    assert not case.store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(case.product.id))["similar_reserve"]


async def test_unresolved_old_handles_do_not_block_all_future_releases(case):
    save(case)
    case.transport.result = [(i, (f"reading_{i}",)) for i in range(51, 60)]
    await attempt(case)
    await attempt(case, 6)
    assert "similar_released" not in await attempt(case, 12)
    assert (await attempt(case, 24))["similar_released"] == 3
    assert len(pending_channels(case)) == 9
    assert sum(isinstance(item, tuple) for item in case.transport.calls) == 1
