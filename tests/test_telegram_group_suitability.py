"""A topic match and Telegram write access are insufficient for group participation."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from test_telegram_registered_native_refresh import _icp, _product, _snapshot, _stored

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_group_suitability import (
    group_activity_at,
    group_language,
    group_suitability,
    retain_group_language,
)
from app.telegram_research import TelegramKnownCommunityInspection, TelegramRecentContext

NOW = datetime(2026, 12, 21, 17, tzinfo=UTC)
EN = "What are the best ways to get to our venue?"
RU = "Где мы можем сегодня встретиться и как найти вас у входа?"
UK = "Хто знає, коли ми будемо зустрічатися і як знайти це місце?"
LANGUAGES = ("ru", "en")


def _observation(text=EN, *, now=NOW, age=timedelta(minutes=1), mid=1, **changes):
    return {
        "surface_kind": "GROUP", "native_research_status": "VERIFIED", "telegram_entity_id": 100,
        "handle": "test_public_group", "member_count": 20, "group_evidence_version": 1,
        "source_checked_at": now.isoformat(), "recent_context": [{
            "message_id": mid, "published_at": (now - age).isoformat(), "text": text,
            "url": f"https://t.me/test_public_group/{mid}",
        }],
        **changes,
    }


@pytest.mark.parametrize(("changes", "expected"), [
    ({}, "ELIGIBLE"),
    ({"age": timedelta(days=14)}, "ELIGIBLE"),
    ({"age": timedelta(days=14, seconds=1)}, "INACTIVE"),
    ({"age": timedelta(days=1000)}, "INACTIVE"),
    ({"text": UK}, "LANGUAGE_MISMATCH"),
    ({"text": RU}, "ELIGIBLE"),
    ({"text": "Welcome!"}, "LANGUAGE_UNKNOWN"),
    ({"member_count": 5, "text": UK}, "TOO_SMALL"),
    ({"member_count": 19}, "TOO_SMALL"),
    ({"member_count": False}, "SIZE_UNKNOWN"),
    ({"member_count": 2**31}, "SIZE_UNKNOWN"),
    ({"member_count": -1}, "SIZE_UNKNOWN"),
    ({"member_count": None}, "SIZE_UNKNOWN"),
    ({"text": "https://t.me/saved_name"}, "ACTIVITY_UNKNOWN"),
    ({"text": "https://t.me/saved_name", "last_activity_at": "2023-01-01T00:00:00Z"}, "INACTIVE"),
    ({"recent_context": []}, "ACTIVITY_UNKNOWN"),
    ({"age": timedelta(seconds=-3)}, "ACTIVITY_UNKNOWN"),
    ({"source_checked_at": NOW.replace(tzinfo=None).isoformat()}, "RECHECK_REQUIRED"),
    ({"source_checked_at": (NOW + timedelta(seconds=1)).isoformat()}, "RECHECK_REQUIRED"),
    ({"group_evidence_version": None}, "RECHECK_REQUIRED"),
    ({"group_evidence_version": True}, "RECHECK_REQUIRED"),
    ({"now": NOW - timedelta(days=1, seconds=1)}, "RECHECK_REQUIRED"),
])
def test_group_requires_independent_current_evidence(changes, expected):
    meta = _observation(**changes)
    meta.update(community_fit_pass=True, title="English discussion", query_language="en")
    assert group_suitability(meta, LANGUAGES, now=NOW) == expected


def test_conversation_language_is_scoped_to_the_group_and_time():
    meta = _observation(UK)
    meta["recent_context"].extend([
        _observation(mid=2, age=timedelta(days=30))["recent_context"][0],
        {**_observation(mid=3)["recent_context"][0], "url": "https://t.me/another_group/3"},
    ])
    assert group_language(meta, now=NOW) == "uk"
    assert group_suitability(meta, LANGUAGES, now=NOW) == "LANGUAGE_MISMATCH"
    assert group_activity_at(meta, now=NOW) == NOW - timedelta(minutes=1)
    meta["recent_context"].append(_observation(mid=4)["recent_context"][0])
    assert group_language(meta, now=NOW) is None
    assert group_suitability(meta, LANGUAGES, now=NOW) == "LANGUAGE_UNKNOWN"
    assert group_suitability(meta, (), now=NOW) == "ELIGIBLE"


def test_short_ukrainian_replies_count_alongside_longer_messages():
    meta = _observation(RU)
    for mid, text in enumerate(("Дякую всім!", "Коли зустрічаємось сьогодні?", "Привіт усім"), 2):
        meta["recent_context"].append(_observation(text, mid=mid)["recent_context"][0])
    assert group_language(meta, now=NOW) == "uk"
    assert group_suitability(meta, LANGUAGES, now=NOW) == "LANGUAGE_MISMATCH"


def test_one_short_message_cannot_reset_the_language_clock_or_transfer_a_verdict():
    earlier = _observation(now=NOW - timedelta(hours=20))
    current = _observation("Yes", mid=2)
    retain_group_language(earlier, current, now=NOW)
    assert group_language(current, now=NOW) == "en"
    assert EN not in str(current)
    assert group_language(current, now=NOW + timedelta(hours=5)) is None
    for changed in ({"telegram_entity_id": 200}, {"handle": "other_group"}, {"group_evidence_version": None}):
        fresh = _observation("OK", mid=3)
        retain_group_language({**current, **changed}, fresh, now=NOW)
        assert group_language(fresh, now=NOW) is None
    fresh = _observation("Дякую всім!", mid=4)
    retain_group_language(current, fresh, now=NOW)
    assert group_language(fresh, now=NOW) == "uk"
    assert group_suitability(fresh, LANGUAGES, now=NOW) == "LANGUAGE_MISMATCH"


def test_service_only_read_preserves_language_but_cannot_renew_it_or_supply_activity():
    prior = _observation(RU, mid=10, now=NOW - timedelta(hours=20))
    events = _observation(recent_context=[])
    retain_group_language(prior, events, event_id=11, now=NOW)
    assert group_language(events, now=NOW) == "ru" and RU not in str(events)
    assert group_activity_at(events, now=NOW) is None
    assert group_suitability(events, LANGUAGES, now=NOW) == "ACTIVITY_UNKNOWN"
    later = NOW + timedelta(hours=3)
    more = _observation(recent_context=[], now=later)
    retain_group_language(events, more, event_id=12, now=later)
    assert group_language(more, now=later) == "ru"
    assert group_language(more, now=later + timedelta(hours=2)) is None
    for text, language in (("Да", "ru"), (UK, "uk"), (EN, "en")):
        current = _observation(text, mid=13, now=later)
        retain_group_language(more, current, now=later)
        assert group_language(current, now=later) == language
        if text == "Да":
            assert group_language(current, now=later + timedelta(hours=2)) is None


@pytest.mark.parametrize(("event_id", "changes"), [
    (None, {}), (9, {}), (10, {}), (11, {"telegram_entity_id": 101}), (11, {"handle": "another_chat"}),
    (11, {"native_research_status": "RETRYABLE_FAILED"}), (11, {"group_evidence_version": None}),
    (11, {"now": NOW - timedelta(hours=25)}),
])
def test_unknown_or_unrelated_history_cannot_reuse_a_language(event_id, changes):
    prior = _observation(RU, mid=10)
    current = _observation(recent_context=[], **changes)
    retain_group_language(prior, current, event_id=event_id, now=NOW)
    assert group_language(current, now=NOW) is None
    assert "group_language_evidence" not in current


@pytest.mark.asyncio
async def test_saved_topical_match_is_suspended_and_can_recover_without_another_model_call():
    product, store = _product(), MemoryRuntimeStateStore()
    product.telegram_search_languages = list(LANGUAGES)
    _stored(store, product.id, "founders0", 100)
    registry = TelegramCommunityRegistry(store)

    class Client:
        size = 5
        at = NOW
        reads = 0

        async def inspect_known(self, handles):
            self.reads += 1
            assert handles == ["founders0"]
            sample = replace(
                _snapshot("founders0", 100), source_checked_at=self.at, member_count=self.size,
                recent_context=(TelegramRecentContext(
                    message_id=11, text=EN, published_at=self.at, url="https://t.me/founders0/11",
                ),),
            )
            return [TelegramKnownCommunityInspection("founders0", "VERIFIED", sample)]

    client = Client()
    adapter = CommunityFirstTelegramDiscoveryAdapter(research_connector=client, store=store)
    adapter._semantic_fit.evaluate = AsyncMock(side_effect=AssertionError("do not spend tokens"))
    for at in (NOW, NOW + timedelta(days=2)):
        row, = await adapter.refresh_registered(product, [_icp()], now=at)
        assert row.metadata["group_suitability"] == "TOO_SMALL"
        assert not row.metadata["action_target_url"] and not row.metadata["publisher_target_eligible"]
        assert registry.list_for_product(product.id)[0]["audience_fit"]["confirmed"]
    assert client.reads == 1
    client.at, client.size = NOW + timedelta(days=7), 35
    row, = await adapter.refresh_registered(product, [_icp()], now=client.at)
    assert client.reads == 2 and row.metadata["group_suitability"] == "ELIGIBLE"
    assert row.metadata["action_target_url"] == "https://t.me/founders0"
    adapter._semantic_fit.evaluate.assert_not_awaited()
