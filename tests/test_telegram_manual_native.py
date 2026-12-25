"""Manual Telegram modes share atomic scheduler limits and keep separate results."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.community_first_telegram_adapter import (
    TELEGRAM_NATIVE_HINT_NAMESPACE,
    TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE,
    TELEGRAM_NATIVE_REPLENISH_NAMESPACE,
    CommunityFirstTelegramDiscoveryAdapter,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_discovery_stage_queue import TELEGRAM_DISCOVERY_STAGE_NAMESPACE
from app.telegram_manual_native import native_options, run_native, safe_native_query
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_research import (
    TelegramCommunitySnapshot,
    TelegramFloodWaitError,
    TelegramResearchConnector,
    TelegramSurfaceKind,
    UnavailableTelegramResearchTransport,
)
from app.telegram_search_sources import SourceReport

NOW = datetime(2026, 12, 26, 8, tzinfo=UTC)
DAY = timedelta(days=1)


class Transport:
    supports_channel_recommendations = True
    supports_surface_priority = True

    def __init__(self):
        self.calls = []
        self.response = []

    def reply(self):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    async def discover_public(self, query, handles, **opts):
        self.calls.append((query, handles, opts["search_surface"]))
        return self.reply()

    async def recommend_public_channels(self, *, seed_entity_id, seed_handle):
        self.calls.append((seed_entity_id, seed_handle))
        return self.reply()


@pytest.fixture
def case(monkeypatch):
    product = SimpleNamespace(
        id=uuid4(), name="Book club", language="English", market="any",
        known_audience=["readers"], problem_or_desire="find books", telegram_search_languages=["en"],
    )
    icp = SimpleNamespace(id=uuid4(), title="Book collectors", pain="", trigger="", alternatives=[])
    store, transport = MemoryRuntimeStateStore(), Transport()
    connector = TelegramResearchConnector(transport)
    adapter = CommunityFirstTelegramDiscoveryAdapter(research_connector=connector, store=store)
    monkeypatch.setattr("app.telegram_manual_native.get_telegram_research_connector", lambda: connector)
    store.put("growth_mandate", str(product.id), {"allowed_actions": ["COMMENT"]})
    return SimpleNamespace(
        product=product, store=store, registry=adapter._registry, transport=transport,
        adapter=adapter, icps=[icp], key=str(product.id),
    )


def seed(case, peer=17):
    name = f"reader_seed{peer}"
    case.registry.upsert(
        product_id=case.product.id, canonical_key=f"telegram:{peer}:community", kind="CHANNEL",
        title=name, url=f"https://t.me/{name}", metadata={
            "handle": name, "telegram_entity_id": peer, "source_checked_at": NOW.isoformat(),
            "product_revision_id": getattr(case.product, "revision_id", None),
            "audience_decision": "CONFIRMED", "native_research_status": "VERIFIED", "surface_kind": "CHANNEL",
            "recent_context": [{
                "message_id": 1, "text": "What are we reading this weekend?", "published_at": NOW.isoformat(),
            }],
        },
    )


def snapshot(peer, kind="CHANNEL"):
    handle = f"reader_peer{peer}"
    return TelegramCommunitySnapshot(
        entity_id=peer, username=handle, title=handle, kind=TelegramSurfaceKind(kind),
        url=f"https://t.me/{handle}", source_checked_at=NOW,
    )


async def attempt(case, *, similar=False, when=NOW, allowed=("CHANNEL",)):
    return await run_native(
        case.adapter, case.product, case.icps, similar=similar, allowed=allowed, now=when,
    )


async def test_native_ignores_stock_and_seed_but_keeps_permissions_and_dedup(case, monkeypatch):
    for peer in range(17, 22):
        seed(case, peer)
    monkeypatch.setattr(case.adapter, "_assess_audience", pytest.fail)
    monkeypatch.setattr(case.adapter, "_writable_for_research", pytest.fail)
    case.transport.response = [snapshot(17), snapshot(29), snapshot(29), snapshot(31, "GROUP"), snapshot(32)]
    monkeypatch.setattr(case.adapter._publisher_access, "restricted_handles", lambda _: {"reader_peer32"})
    result = await attempt(case)
    assert case.transport.calls == [(result["query"], [], "CHANNEL")]
    assert result == {
        "status": "COMPLETED", "reason": "NATIVE_LEADS_STAGED", "attempted": True,
        "query": result["query"], "language": "en", "checked": 2, "found": 1, "added": 1,
        "handles": ["reader_peer29"], "rejected": {"FORMAT_DISABLED": 1},
    }
    report = SourceReport(source="NATIVE", recorded_at=NOW, **result)
    private, public = report.export(None, public=False), report.export(None, public=True)
    assert private["query"] == result["query"] and private["handles"] == ["reader_peer29"]
    assert public["rejected"] == result["rejected"] and not {"handles", "query"}.intersection(public)
    rows = case.registry.list_for_product(case.product.id)
    assert len(rows) == 6
    meta = case.registry.hydrate_metadata(next(row for row in rows if row["title"] == "reader_peer29"))
    assert meta["audience_decision"] == "UNKNOWN" and not meta["community_fit_pass"]
    assert not meta.get("action_target_url") and not meta.get("publisher_permission_verified")
    assert not case.store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE)


async def test_similar_never_falls_back_and_records_only_the_requested_seed_and_added_handles(case):
    assert (await attempt(case, similar=True))["reason"] == "SIMILAR_NO_ELIGIBLE_SEED"
    seed(case)
    denied = await attempt(case, similar=True, allowed=("GROUP",))
    assert denied == {"status": "SKIPPED", "reason": "SIMILAR_CHANNELS_DISABLED", "attempted": False}
    assert not case.store.list_namespace(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE)
    case.transport.response = [(17, ("seed_alias",)), (23, ("books_next",)), (23, ("books_alias",))]
    result = await attempt(case, similar=True)
    assert result == {
        "status": "COMPLETED", "reason": "SIMILAR_CHANNELS_STAGED", "attempted": True,
        "checked": 1, "found": 3, "added": 1,
        "seed": "reader_seed17", "handles": ["books_next"], "rejected": {"SELF_LINK": 1, "DUPLICATE": 1},
    }
    report = SourceReport(source="SIMILAR", recorded_at=NOW, **result)
    private, public = report.export(None, public=False), report.export(None, public=True)
    assert private["seed"] == "reader_seed17" and private["handles"] == ["books_next"]
    assert public["rejected"] == result["rejected"] and not {"handles", "seed"}.intersection(public)
    seed(case, 18)
    assert native_options(case.store, case.key, NOW + DAY)["SIMILAR"] == {
        "reason": "SIMILAR_NEEDS_TEXT_SEARCH",
    }
    assert (await attempt(case, similar=True, when=NOW + DAY))["reason"] == "SIMILAR_NEEDS_TEXT_SEARCH"
    assert case.transport.calls == [(17, "reader_seed17")]
    assert not case.store.list_namespace(TELEGRAM_DISCOVERY_STAGE_NAMESPACE)


@pytest.mark.parametrize("similar", [False, True])
async def test_manual_miss_uses_shared_claim_and_does_not_open_paid_gate(case, similar):
    seed(case)
    result = await attempt(case, similar=similar)
    assert result["status"] == "COMPLETED" and result["attempted"] and result["added"] == 0
    state = case.store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, case.key)
    assert not state["conclusive_no_fit"] and state["last_explicit_surface"] is None
    assert len(case.store.list_namespace(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE)) == 1
    assert (await attempt(case, similar=not similar, when=NOW + DAY / 2)) == {
        "status": "SKIPPED", "reason": "NATIVE_QUERY_ALREADY_ATTEMPTED", "attempted": False,
        "retry_at": (NOW + DAY).isoformat(),
    }
    assert native_options(case.store, case.key, NOW)["SIMILAR"] == {
        "reason": "COOLDOWN", "retry_at": (NOW + DAY).isoformat(),
    }
    await case.adapter.replenish_native(
        case.product, case.icps, confirmed_count=0, surface_gaps=("CHANNEL",),
        language_coverage={"en": 0}, now=NOW + timedelta(hours=5),
    )
    assert len(case.transport.calls) == 1


@pytest.mark.parametrize("similar", [False, True])
async def test_manual_claim_race_never_issues_request(case, monkeypatch, similar):
    seed(case)
    monkeypatch.setattr(case.store, "replace_snapshots", lambda *_: False)
    result = await attempt(case, similar=similar)
    assert result == {"status": "SKIPPED", "reason": "NATIVE_DAY_CLAIMED", "attempted": False}
    assert not case.transport.calls


@pytest.mark.parametrize("similar", [False, True])
async def test_flood_wait_shared_between_manual_sources(case, similar):
    seed(case)
    case.transport.response = TelegramFloodWaitError(100000)
    due = NOW + timedelta(seconds=100000)
    failed = await attempt(case, similar=similar)
    assert failed["status"] == "FAILED" and failed["attempted"]
    assert failed["reason"] == "TELEGRAM_FLOOD_WAIT" and failed["retry_at"] == due.isoformat()
    assert research_flood_wait_until(case.store, now=NOW) == due
    assert (await attempt(case, similar=not similar)) == {
        "status": "SKIPPED", "reason": "TELEGRAM_FLOOD_WAIT", "attempted": False,
        "retry_at": due.isoformat(),
    }
    assert native_options(case.store, case.key, NOW)["NATIVE"]["reason"] == "FLOOD_WAIT"
    assert len(case.transport.calls) == 1


async def test_unverified_seed_consumes_slot_but_is_not_an_empty_recommendation(case):
    seed(case)
    case.transport.response = None
    assert await attempt(case, similar=True) == {
        "status": "SKIPPED", "reason": "SIMILAR_SEED_UNAVAILABLE", "attempted": True,
    }
    assert case.transport.calls == [(17, "reader_seed17")]


async def test_options_are_read_only_and_unavailable_connector_does_not_consume_slot(case):
    assert native_options(case.store, case.key, NOW) == {"NATIVE": {}, "SIMILAR": {}}
    case.store.put("growth_mandate", case.key, {"allowed_actions": ["REPLY"]})
    assert native_options(case.store, case.key, NOW)["SIMILAR"] == {"reason": "NO_CHANNELS"}
    case.adapter._research_connector._transport = UnavailableTelegramResearchTransport("hidden")
    assert native_options(case.store, case.key, NOW)["NATIVE"] == {"reason": "DISABLED"}
    assert await attempt(case) == {
        "status": "SKIPPED", "reason": "NATIVE_RESEARCH_UNAVAILABLE", "attempted": False,
    }
    assert not case.store.list_namespace(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE)
    assert not case.transport.calls


@pytest.mark.parametrize("similar", [False, True])
async def test_discard_response_if_newer_claim_exists(case, monkeypatch, similar):
    seed(case)

    def replace_claim():
        case.store.put(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, case.key, {"newer": True})
        return [(37, ("other_books",))] if similar else [snapshot(37)]

    monkeypatch.setattr(case.transport, "reply", replace_claim)
    failed = await attempt(case, similar=similar)
    assert failed["status"] == "FAILED" and failed["reason"] == "RETRYABLE_FAILED"
    assert case.store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, case.key) == {"newer": True}
    assert len(case.registry.list_for_product(case.product.id)) == 1


async def test_no_staging_if_handle_was_restricted_during_discovery(case, monkeypatch):
    def restrict():
        monkeypatch.setattr(case.adapter._publisher_access, "restricted_handles", lambda _: {"reader_peer37"})
        return [snapshot(37)]

    monkeypatch.setattr(case.transport, "reply", restrict)
    result = await attempt(case)
    assert result["found"] == 1 and result["added"] == 0
    assert result["rejected"] == {"RESTRICTED": 1}
    assert not result["handles"] and "reader_peer37" not in str(result)
    assert not case.registry.list_for_product(case.product.id)


@pytest.mark.parametrize("value", [
    "https://t.me/books", "reader@example.org", "secret password", "123456789", "@somebook",
    "Book club\nchannel", "c" * 25, "Ключ авторизации", "API token", 321, {},
])
def test_native_query_readback_rejects_unsafe_or_malformed_data(value):
    assert safe_native_query(value) is None
    assert safe_native_query("BookClub книги канал") == "BookClub книги канал"


async def test_only_localized_base_phrases_and_seven_day_history(case):
    case.adapter._adaptive_hints = ["sensitive phrase"]
    pending = {"hints": ["sensitive phrase"]}
    case.store.put(TELEGRAM_NATIVE_HINT_NAMESPACE, case.key, pending)
    result = await attempt(case, allowed=("GROUP",))
    assert "sensitive" not in str(result) and result["query"].endswith(" chat")
    assert case.store.get(TELEGRAM_NATIVE_HINT_NAMESPACE, case.key) == pending
    # Every phrase has already been tried, including the neutral titles.
    plans = case.adapter._native_query_plan(case.product, case.icps, [], language="en")
    state = case.store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, case.key)
    state["recent_queries"] = dict.fromkeys(plans, NOW.isoformat())
    case.store.put(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, case.key, state)
    assert (await attempt(case, when=NOW + DAY)) == {
        "status": "SKIPPED", "reason": "NATIVE_QUERY_HISTORY", "attempted": False,
        "retry_at": (NOW + 7 * DAY).isoformat(),
    }
    assert len(case.transport.calls) == 1


async def test_service_error_is_redacted_and_has_full_backoff(case):
    case.transport.response = RuntimeError("sensitive internal exception")
    result = await attempt(case)
    assert result["status"] == "FAILED" and result["reason"] == "RETRYABLE_FAILED"
    assert result["attempted"] and result["retry_at"] == (NOW + DAY).isoformat()
    assert "sensitive" not in str(result) and "added" not in result
    assert (await attempt(case, when=NOW + DAY / 2))["reason"] == "NATIVE_QUERY_ALREADY_ATTEMPTED"
    assert len(case.transport.calls) == 1


async def test_similar_evidence_excludes_invalid_known_and_restricted_peers(case, monkeypatch):
    seed(case)
    case.registry.stage_public_handle_if_new(
        product_id=case.product.id, handle="known_book", title="known_book", kind="CHANNEL", metadata={},
    )
    monkeypatch.setattr(case.adapter._publisher_access, "restricted_handles", lambda _: {"blocked_book"})
    case.transport.response = [
        (23, ("known_book",)), (24, ("blocked_book",)), (25, ("+private_data",)),
        (26, ("recent_gamebot",)), (27, ("Books_A",)), (28, ("books_b",)), (29, ("books_c",)),
        (30, ("unknown_book",)),
    ]
    result = await attempt(case, similar=True)
    assert result["seed"] == "reader_seed17" and result["found"] == 8
    assert result["handles"] == ["books_a", "books_b", "books_c"]
    assert result["rejected"] == {"KNOWN": 1, "RESTRICTED": 1, "INVALID": 2, "DEFERRED": 1}
    assert all(value not in str(result) for value in ("private_data", "unknown_book", "blocked_book"))


async def test_unconfirmed_recommendation_call_never_returns_seed_or_fabricated_counts(case):
    seed(case)
    case.transport.response = RuntimeError("private message")
    result = await attempt(case, similar=True)
    assert result["status"] == "FAILED" and result["reason"] == "RETRYABLE_FAILED"
    assert not {"seed", "handles", "rejected", "found", "added"}.intersection(result)
    assert "private" not in str(result)


async def test_verified_recommendation_failure_only_includes_the_verified_seed(case):
    seed(case)
    failure = TelegramFloodWaitError(180)
    failure.recommendation_requested = True
    case.transport.response = failure
    result = await attempt(case, similar=True)
    assert result["seed"] == "reader_seed17" and result["status"] == "FAILED"
    assert not {"handles", "rejected", "found", "added"}.intersection(result)


async def test_native_evidence_keeps_only_new_public_names_no_messages_or_invites(case):
    case.transport.response = [
        replace(snapshot(35), url="https://t.me/+private_token"),
        replace(snapshot(36), username="signupbot", url="https://t.me/signupbot"),
        replace(snapshot(37), username="OAUTH", url="https://t.me/oauth"),
        replace(snapshot(38), title="Private example", about="private@example.org"),
    ]
    result = await attempt(case)
    assert result["handles"] == ["reader_peer38"] and result["added"] == 1
    assert result["rejected"] == {"INVALID": 2, "BOT": 1}
    assert not any(value in str(result).lower() for value in ("private", "signupbot", "oauth", "@example"))
