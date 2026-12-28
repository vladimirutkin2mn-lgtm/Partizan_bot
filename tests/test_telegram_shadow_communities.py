"""Synthetic terminal plan evidence. No transport, publisher, or production configuration."""

import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, TelegramCommunityRegistry
from app.telegram_shadow_communities import community_evidence

PRODUCT, PROJECT = str(uuid4()), str(uuid4())
START = datetime(2030, 1, 2, tzinfo=UTC)
END = START + timedelta(days=6)


def _observe(store, channels, groups, *, product=PRODUCT, project=PROJECT, completed=END):
    return community_evidence(
        store, product=product, project=project,
        eligible_channel_peers=channels, eligible_group_peers=groups, start=START, completed=completed,
    )


def _save(store, peer, *, name="sample_channel", first=START, status="VERIFIED", product=PRODUCT, **extra):
    row = {
        "product_id": product, "first_seen_at": first.isoformat() if isinstance(first, datetime) else first,
        "native_snapshot": {"telegram_entity_id": peer, "handle": name, "native_research_status": status},
        **extra,
    }
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, str(uuid4()), row)


def test_one_scoped_digest_across_rename_new_posts_and_both_group_actions():
    store = MemoryRuntimeStateStore()
    _save(store, 987654321, name="example_original")
    first = _observe(store, {987654321}, set(), completed=START)
    digest, = first["channels"]
    assert re.fullmatch("[a-f0-9]{64}", digest)
    assert first["groups"] == []
    _save(store, 987654321, name="example_renamed", first=END)
    _save(store, 987654321, product="other", first=START - timedelta(days=1))
    _save(store, 11, first=END)
    _save(store, 33)  # registration alone does not establish membership in the final plan
    before = deepcopy(store._payloads)
    later = _observe(store, {987654321}, {987654321, 11})
    assert later["channels"] == [digest]
    assert len(later["groups"]) == 2 and digest in later["groups"]
    assert _observe(store, {987654321}, set(), project=str(uuid4()))["channels"] != [digest]
    assert _observe(store, {987654321}, set(), product="other")["channels"] == []
    assert store._payloads == before


def test_registration_precedes_pilot_even_when_handle_was_reassigned():
    store = MemoryRuntimeStateStore()
    _save(store, 31, first=START - timedelta(seconds=1))
    _save(store, 31, name="changed_name", first=END)
    _save(store, 44, first=END)
    result = _observe(store, {31}, {44})
    assert result["channels"] == []
    assert len(result["groups"]) == 1


def test_registry_compaction_keeps_provisional_registration_before_pilot():
    store = MemoryRuntimeStateStore()
    registry = TelegramCommunityRegistry(store)
    assert registry.stage_public_handle_if_new(
        product_id=PRODUCT, handle="sample_group", title="Example", kind="GROUP", metadata={},
    )
    row = registry.upsert(
        product_id=PRODUCT, canonical_key="telegram:32:community", title="Example",
        url="https://t.me/sample_group", kind="GROUP", metadata={
            "handle": "sample_group", "telegram_entity_id": 32, "native_research_status": "VERIFIED",
        },
    )
    start = datetime.fromisoformat(row["first_seen_at"]) + timedelta(seconds=1)
    assert community_evidence(
        store, product=PRODUCT, project=PROJECT, eligible_channel_peers=None, eligible_group_peers={32},
        start=start, completed=start + timedelta(minutes=5),
    ) == {"channels": None, "groups": []}


@pytest.mark.parametrize("changes", [
    {"status": "NOT_CHECKED"}, {"first": None}, {"first": "bad-date"}, {"first": "2030-01-02"},
    {"first": END + timedelta(seconds=1)}, {"product": str(uuid4())},
    {"metadata": {"telegram_entity_id": 500}}, {"aliases": ["handle:example", "entity:500"]},
    {"canonical_key": "telegram:500:community"}, {"metadata": "bad"}, {"aliases": True},
])
def test_unreliable_identity_or_first_seen_only_affects_that_category(changes):
    store = MemoryRuntimeStateStore()
    _save(store, 12, **changes)
    _save(store, 22, name="good_group")
    result = _observe(store, {12, 22}, {22})
    assert result["partial"] == ["channels"]
    assert result["channels"] == result["groups"]
    assert len(result["groups"]) == 1


def test_partial_results_retain_only_confirmed_new_peers_separately():
    store = MemoryRuntimeStateStore()
    _save(store, 7)
    _save(store, 8, name="example_group")
    _save(store, 9, first=START - timedelta(days=1))
    known = _observe(store, {7}, {8})
    assert "partial" not in known
    assert _observe(store, {7, 9, None}, {8, 99}) == {**known, "partial": ["channels", "groups"]}
    assert _observe(store, {7, 9}, {8, None}) == {**known, "partial": ["groups"]}
    assert _observe(store, {None}, {8, None}) == {
        "channels": None, "groups": known["groups"], "partial": ["groups"],
    }


def test_old_peers_cannot_turn_partial_evidence_into_zero():
    store = MemoryRuntimeStateStore()
    _save(store, 9, first=START - timedelta(days=1))
    assert _observe(store, {9, None}, {9, 67}) == {"channels": None, "groups": None}
    assert _observe(store, {9}, {9}) == {"channels": [], "groups": []}


def test_old_alias_without_date_prevents_claiming_peer_as_new():
    store = MemoryRuntimeStateStore()
    _save(store, 4, name="oldname", first=None)
    _save(store, 4, name="newname", first=END)
    assert _observe(store, {4}, set()) == {"channels": None, "groups": []}


@pytest.mark.parametrize("peer", [True, -1, 0, "1", 1.0, 2**63, None])
def test_ambiguous_values_cannot_match_an_integer_peer(peer):
    store = MemoryRuntimeStateStore()
    _save(store, 1)
    assert _observe(store, set(), {peer}) == {"channels": [], "groups": None}


def test_missing_evidence_and_read_errors_are_not_zeroes():
    class Unavailable:
        def list_namespace(self, namespace, *, match):
            raise RuntimeError("Unavailable")

    assert _observe(Unavailable(), {7}, set()) == {"channels": None, "groups": []}
    assert _observe(None, set(), None) == {"channels": [], "groups": None}
    assert _observe(None, set(), set(), completed=START - timedelta(minutes=2)) == {
        "channels": None, "groups": None,
    }


def test_full_sets_from_final_plan_are_independent_of_ui_limit():
    store = MemoryRuntimeStateStore()
    for peer in range(1, 57):
        _save(store, peer, name=f"example_{peer}")
    result = _observe(store, set(range(1, 55)), {55, 56})
    assert len(result["channels"]) == 54 and len(result["groups"]) == 2
