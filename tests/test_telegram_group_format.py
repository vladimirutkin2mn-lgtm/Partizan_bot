"""One conversational opportunity per chat. No API calls or publisher access."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_group_format import (
    choose_group_format,
    choose_group_format_with_reason,
    group_format_reason,
    latest_group_message,
    meaningful_group_message,
)
from app.telegram_research import TelethonTelegramResearchTransport

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
GROUP = "https://t.me/fixture_chat"
QUESTION = "Какие форматы встреч вам интереснее?"


def _saved(**overrides):
    metadata = {
        "handle": "fixture_chat", "surface_kind": "GROUP", "telegram_entity_id": 601,
        "native_research_status": "VERIFIED", "community_fit_pass": True,
        "action_target_mode": "STANDALONE_POST", "action_target_specific": False, "action_target_url": GROUP,
        "surface_capabilities": {"reply": "AVAILABLE", "standalone_post": "AVAILABLE",
                                 "publisher_permission_verified": True},
        "recent_context": [{
            "message_id": 42, "url": GROUP + "/42", "text": QUESTION,
            "published_at": (NOW - timedelta(hours=1)).isoformat(),
        }],
    }
    return {**metadata, **overrides}


def test_native_group_snapshot_survives_registry_and_drives_single_exact_reply():
    store = MemoryRuntimeStateStore()
    transport = TelethonTelegramResearchTransport(api_id=1, api_hash="fixture", session_string="fixture")
    snapshot = transport._snapshot(
        SimpleNamespace(id=601, megagroup=True, username="fixture_chat", title="Reading group"),
        SimpleNamespace(full_chat=SimpleNamespace()),
        [SimpleNamespace(id=42, date=NOW - timedelta(minutes=5), message=QUESTION)], query="reading",
    )
    adapter = CommunityFirstTelegramDiscoveryAdapter(use_default_research_connector=False, store=store)
    native = adapter._native_metadata(SimpleNamespace(discovery_query=SimpleNamespace(query="reading")),
                                      snapshot)
    product = uuid4()
    registry = TelegramCommunityRegistry(store)
    registry.review(product_id=product, canonical_key="telegram:601:community", title=snapshot.title,
                    url=snapshot.url, kind="GROUP", metadata=native, decision="CONFIRMED", reason="fixture")
    row, = registry.list_for_product(product)
    meta = registry.hydrate_metadata(row)
    assert meta["action_target_mode"] == "STANDALONE_POST"
    target, reason = choose_group_format_with_reason(meta, GROUP, now=NOW)
    assert reason == "REPLY_QUESTION"
    assert target == choose_group_format(meta, GROUP, now=NOW)
    assert target["action_target_url"] == GROUP + "/42"
    assert target["action_target_mode"] == "GROUP_REPLY"
    assert target["action_target_specific"] is True
    assert target["target_published_at"] == (NOW - timedelta(minutes=5)).isoformat()
    assert target["target_age_days"] == round(5 / 1440, 2)
    assert target["conversation_signals"] == ["QUESTION"]
    assert choose_group_format(target, GROUP, now=NOW) == target
    assert registry.hydrate_metadata(row) == meta


@pytest.mark.parametrize(("text", "signal"), [
    (QUESTION, "QUESTION"), ("How do you prepare for your first meetup?", "QUESTION"),
    ("Поделитесь опытом первой встречи", "REQUEST"), ("Any feedback on our new schedule", "REQUEST"),
])
def test_reply_uses_only_latest_message_and_needs_fresh_target_check(text, signal):
    original = _saved(
        publisher_community_access={"status": "READY"}, publisher_target_eligible=True,
        publisher_participation_preflight={"status": "READY", "action_target_mode": "STANDALONE_POST"},
    )
    original["recent_context"][0]["text"] = text
    original["recent_context"].append({"message_id": 4, "url": GROUP + "/4", "text": "Hi"})
    saved = deepcopy(original)
    result = choose_group_format(original, GROUP, now=NOW)
    assert result["conversation_signals"] == [signal]
    assert group_format_reason(original, GROUP, now=NOW) == f"REPLY_{signal}"
    assert result["action_target_url"] == GROUP + "/42"
    assert result["actionability"] == "NEEDS_PREFLIGHT"
    assert result["surface_capabilities"]["publisher_permission_verified"] is False
    assert "publisher_participation_preflight" not in result
    assert "publisher_community_access" not in result and "publisher_target_eligible" not in result
    assert original == saved


@pytest.mark.parametrize("change", [
    {"text": "Ладно, всем хорошего вечера"}, {"text": "??? 😃"}, {"text": "Что?"},
    {"text": "Check this site please? https://example.org"},
    {"text": "Конкурс на площадке example.org, кто с нами?"}, {"text": "Subscribe to the event today?"},
    {"text": "Как насчет скидки на завтра?", "linked_post_urls": [GROUP + "/3"]},
    {"text": "Как насчет скидки на завтра?", "linked_community_urls": ["https://t.me/partner_channel"]},
    {"is_service": True}, {"text_truncated": True}, {"outgoing": True},
    {"published_at": None}, {"published_at": NOW + timedelta(seconds=1)},
    {"published_at": NOW - timedelta(hours=24)},
])
def test_bad_latest_context_keeps_standalone_and_never_reaches_back(change):
    metadata = _saved()
    latest = metadata["recent_context"][0]
    metadata["recent_context"].insert(0, {**latest, "url": GROUP + "/40", "message_id": 40})
    latest.update(change)
    assert latest_group_message(metadata, GROUP) == latest
    assert choose_group_format(metadata, GROUP, now=NOW) == metadata


@pytest.mark.parametrize("override", [
    {"recent_context": []}, {"recent_context": "unknown"}, {"handle": "another_chat"},
    {"native_research_status": "NOT_CHECKED"}, {"surface_kind": "CHANNEL"},
    {"recent_context": [{"message_id": 5, "url": GROUP + "/6"}]},
    {"recent_context": [{"message_id": 5, "url": GROUP + "/5?comment=12"}]},
    {"recent_context": [{"message_id": 5, "url": "https://t.me/other_chat/5"}]},
    {"recent_context": [{"message_id": 5, "url": GROUP + "/5"}] * 2},
    {"recent_context": [{"message_id": 5, "url": GROUP + "/5"}, {"message_id": "6"}]},
])
def test_ambiguous_group_message_does_not_select_a_reply(override):
    metadata = _saved(**override)
    assert latest_group_message(metadata, GROUP) is None
    assert group_format_reason(metadata, GROUP, now=NOW) == "NO_CONTEXT"
    assert choose_group_format(metadata, GROUP, now=NOW) == metadata


@pytest.mark.parametrize("override", [
    {"access_state": "JOIN_REQUIRED"}, {"publisher_target_eligible": False},
    {"publisher_community_access": {"status": "NO_WRITE_ACCESS"}},
    {"publisher_participation_preflight": {"status": "PRECHECK_FAILED"}},
    {"publisher_participation_preflight": {"status": "NO_DISCUSSION"}},
    {"surface_capabilities": {"standalone_post": "AVAILABLE", "reply": "UNAVAILABLE"}},
    {"native_reply_surface": "UNKNOWN"}, {"source_post_category": "PROMOTIONAL"},
    {"conversation_signals": ["PROMOTIONAL_POST"]}, {"action_target_url": "https://t.me/other_chat"},
    {"action_target_mode": "CHANNEL_COMMENT"}, {"community_fit_pass": False},
])
def test_format_selection_does_not_override_unavailable_access_or_other_targets(override):
    metadata = _saved(**override)
    assert choose_group_format(metadata, GROUP, now=NOW) == metadata


@pytest.mark.parametrize(("change", "reason"), [
    ({"text": "На встречу можно прийти в любой удобный день."}, "NO_CUE"),
    ({"text": "The next meetup is on Friday evening."}, "NO_CUE"),
    ({"published_at": NOW - timedelta(days=1)}, "STALE"),
    ({"published_at": NOW - timedelta(days=1) + timedelta(seconds=1)}, "REPLY_QUESTION"),
    ({"published_at": None}, "NO_CONTEXT"),
    ({"published_at": NOW + timedelta(minutes=1)}, "NO_CONTEXT"),
    ({"text": "Поделитесь опытом первой встречи"}, "REPLY_REQUEST"),
    ({"text": "Contact me at @fixture_secret for more."}, "UNSUITABLE"),
])
def test_group_selection_and_reason_use_only_the_same_latest_message(change, reason):
    original = _saved(group_format_reason="Untrusted prior reason")
    latest = original["recent_context"][0]
    original["recent_context"].append({**latest, "url": GROUP + "/41", "message_id": 41})
    latest.update(change)
    before = deepcopy(original)
    selected, evidence = choose_group_format_with_reason(original, GROUP, now=NOW)
    assert evidence == group_format_reason(original, GROUP, now=NOW) == reason
    assert selected == choose_group_format(original, GROUP, now=NOW)
    assert (selected is original) == (not reason.startswith("REPLY_"))
    assert before == original


@pytest.mark.parametrize("change", [
    {"text": None}, {"text": ""}, {"text": "Кто?"}, {"text": "word word word?"},
    {"text": "What do you think? https://example.org"}, {"text": "Buy tickets today"},
    {"text_truncated": True}, {"is_service": True}, {"outgoing": True},
    {"album_caption_source_id": 22}, {"linked_post_urls": [GROUP + "/33"]},
])
def test_unusable_message_cannot_trigger_either_contextual_reply_or_preview_refresh(change):
    meta = _saved()
    latest = meta["recent_context"][0]
    assert meaningful_group_message(latest)
    latest.update(change)
    assert not meaningful_group_message(latest)
    assert group_format_reason(meta, GROUP, now=NOW) == "UNSUITABLE"


def test_message_quality_and_group_eligibility_are_separate():
    meta = _saved(source_post_category="PROMOTIONAL")
    assert meaningful_group_message(meta["recent_context"][0])
    assert group_format_reason(meta, GROUP, now=NOW) == "UNSUITABLE"
    meta["surface_capabilities"]["reply"] = "UNAVAILABLE"
    assert group_format_reason(meta, GROUP, now=NOW) == "FORMAT_UNAVAILABLE"
