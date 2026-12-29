"""Only synthetic terminal plans, in memory. No discovery or provider calls."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_ab_evidence import NAMESPACE, consistent_histories, record_search, summary
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, TelegramCommunityRegistry
from app.telegram_native_flood_wait import TELEGRAM_RESEARCH_FLOOD_WAIT_NAMESPACE
from app.telegram_search_ab import tag
from app.telegram_search_experiment import Plan, Requests, schedule
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng_demand import Demand
from app.telegram_searxng_reserve import SEARXNG_RUN, release

PRODUCT, PROJECT = str(uuid4()), str(uuid4())
START = datetime(2030, 1, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
PLAN = Plan(scope="a" * 64, objective="NEW_COMMUNITIES", seed=1, start=START, pairs=1, minutes=60,
            caps=Requests(native=1, similar=1, tgstat=1, paid=0, web=1), budget_usd_cents=0,
            attribution_minutes=0)
FIRST, SECOND = schedule(PLAN)


def _save(store, peer, *, at=START, name="sample_channel", **overrides):
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, str(uuid4()), {
        "product_id": PRODUCT, "first_seen_at": at.isoformat(),
        "native_snapshot": {"native_research_status": "VERIFIED", "handle": name, "telegram_entity_id": peer},
        **overrides,
    })


def _record(store, peers, *, window=FIRST, offset=0, allowed=("CHANNEL", "GROUP"), **changes):
    start = window.start + offset * MINUTE
    record = {
        "product_id": PRODUCT, "telegram_preflight_project_id": PROJECT, "status": "REFRESHED",
        "attempted_at": start.isoformat(), "last_success_at": (start + MINUTE).isoformat(),
        "telegram_ab_window": tag(window), **changes,
    }
    store.put(REFRESH_NAMESPACE, PRODUCT, record)
    return record_search(store, window, product=PRODUCT, project=PROJECT, record=record, peers=peers,
                         allowed=allowed, completed=start + MINUTE)


def test_distinct_eligible_peer_in_first_format_only_in_registration_window():
    store = MemoryRuntimeStateStore()
    _save(store, 987654321)
    _save(store, 11)
    _save(store, 20, at=START - MINUTE)
    _save(store, 20, name="renamed")
    _save(store, 11, at=START - MINUTE, product_id="other")
    _save(store, 13)  # No eligible post or reply in the final plan.
    assert _record(store, ({987654321, 20}, {11, 987654321}))
    before = store.get(NAMESPACE, tag(FIRST))
    assert _record(store, ({987654321, 20}, {11, 987654321}))
    assert not _record(store, ({11}, set()))
    assert store.get(NAMESPACE, tag(FIRST)) == before
    assert _record(store, ({11}, {987654321}), offset=4)
    data = summary(store, FIRST)
    assert data["complete"] and data["searches"] == 2
    assert (data["channels"], data["groups"], data["communities"]) == (1, 1, 2)
    assert _record(store, ({987654321}, {11}), window=SECOND)
    assert summary(store, SECOND)["communities"] == 0
    assert consistent_histories(store, (FIRST, SECOND))
    saved = json.dumps(store.list_namespace(NAMESPACE))
    for secret in ("987654321", "sample_channel", "renamed", PRODUCT, PROJECT):
        assert secret not in saved


def test_carried_addresses_include_earliest_web_release_and_still_pending_former_handle():
    store = MemoryRuntimeStateStore()
    _save(store, 1, metadata={"searxng_observed_at": START.isoformat()})
    _save(store, 1, metadata={"searxng_observed_at": SECOND.start.isoformat()}, at=SECOND.start)
    _save(store, 2, aliases=["entity:2", "handle:old_handle"], at=SECOND.start)
    _save(store, 3, metadata={"searxng_observed_at": SECOND.start.isoformat()}, at=SECOND.start)
    _save(store, 4, metadata={"searxng_observed_at": START.isoformat()}, at=SECOND.start)
    _save(store, 4, at=SECOND.start + MINUTE)
    store.put(SEARXNG_RUN, PRODUCT, {
        "project_id": PROJECT, "reserve_size": 1,
        "reserve": [{"handle": "Old_Handle", "observed_at": START.isoformat()}],
    })
    assert _record(store, ({1, 2, 3}, {4}), window=SECOND)
    assert _record(store, ({4}, {2, 3}), window=SECOND, offset=4)
    data = summary(store, SECOND)
    assert data["complete"] and data["carried_addresses"] == 2
    assert (data["channels"], data["groups"], data["communities"]) == (1, 0, 1)


@pytest.mark.parametrize("changes", [
    {"aliases": ["canonical:telegram:23:community"]},
    {"aliases": ["entity:23"]}, {"canonical_key": "telegram:23:community"},
    {"native_snapshot": {"native_research_status": "NOT_CHECKED", "telegram_entity_id": 1}},
    {"first_seen_at": "bad-date"}, {"at": START + 10 * MINUTE},
    {"metadata": {"searxng_observed_at": "bad-date"}}, {"metadata": {"source_type": "SEARXNG"}},
])
def test_unconfirmed_history_is_partial_even_when_another_peer_is_confirmed(changes):
    store = MemoryRuntimeStateStore()
    _save(store, 1, **changes)
    _save(store, 2, name="good_group")
    assert _record(store, ({1}, {2, None}))
    data = summary(store, FIRST)
    assert data["channels"] is None and data["carried_addresses"] is None
    assert data["groups"] == data["communities"] == 1
    assert not data["complete"]


def test_absent_unmeasured_disabled_and_measured_empty_are_distinct():
    store = MemoryRuntimeStateStore()
    assert summary(store, FIRST)["searches"] is None
    assert _record(store, None)
    assert _record(store, (set(), set()), offset=4)
    data = summary(store, FIRST)
    assert data["searches"] == 2 and not data["complete"] and data["communities"] is None
    assert _record(store, (set(), {12}), window=SECOND, allowed=("CHANNEL",))
    data = summary(store, SECOND)
    assert data["complete"] and data["groups"] is None and data["channels"] == data["communities"] == 0
    assert not _record(store, (set(), set()), window=SECOND, offset=3)


@pytest.mark.parametrize("changes", [
    {"manual_search": True}, {"status": "FAILED"}, {"telegram_ab_window": tag(SECOND)},
    {"product_id": "other"}, {"telegram_preflight_project_id": "other"}, {"offset": 59}, {"offset": -1},
    {"last_success_at": START.isoformat()},
    {"window": schedule(PLAN.model_copy(update={
        "objective": "TARGET_ACTIONS", "attribution_minutes": 1,
    }))[0]},
])
def test_only_scoped_completed_refreshes(changes):
    store = MemoryRuntimeStateStore()
    assert not _record(store, (set(), set()), **changes)
    assert not store.list_namespace(NAMESPACE)


def test_stale_receipts_write_collisions_and_damaged_rows_cannot_establish_zero(monkeypatch):
    store = MemoryRuntimeStateStore()
    with monkeypatch.context() as patch:
        patch.setattr(store, "put", lambda *args: None)
        assert not _record(store, (set(), set()))
    with monkeypatch.context() as patch:
        patch.setattr(store, "replace_snapshots", lambda changes: False)
        assert not _record(store, (set(), set()))
    assert not store.list_namespace(NAMESPACE)
    assert _record(store, (set(), set()))
    data = store.get(NAMESPACE, tag(FIRST))
    del data["channels"]
    store.put(NAMESPACE, tag(FIRST), data)
    assert summary(store, FIRST)["communities"] is None
    assert not _record(store, (set(), set()), offset=2)


def test_shared_wait_is_observed_only_once_and_clipped_to_last_sample():
    store = MemoryRuntimeStateStore()
    store.put(TELEGRAM_RESEARCH_FLOOD_WAIT_NAMESPACE, "wait", {
        "id": "session_private", "status": "TELEGRAM_FLOOD_WAIT", "seconds": 600,
        "recorded_at": (START - MINUTE).isoformat(), "blocked_until": (START + 9 * MINUTE).isoformat(),
    })
    assert _record(store, (set(), set()))
    assert _record(store, (set(), set()), offset=2)
    assert summary(store, FIRST)["shared_flood_wait"] == {
        "samples": 2, "events": 1, "starts": 0, "seconds": 180,
    }
    assert "session_private" not in json.dumps(store.list_namespace(NAMESPACE))


def test_contradictory_registration_for_same_peer_withdraws_earlier_credit():
    store = MemoryRuntimeStateStore()
    _save(store, 1)
    assert _record(store, ({1}, set()))
    _save(store, 1, at=START - MINUTE)
    assert _record(store, (set(), {1}), offset=2)
    data = summary(store, FIRST)
    assert not data["complete"]
    assert data["channels"] is data["groups"] is data["communities"] is None


def test_missing_old_identity_in_later_registry_must_block_delta():
    store = MemoryRuntimeStateStore()
    _save(store, 1)
    assert _record(store, ({1}, set()))
    assert not consistent_histories(store, (FIRST,))
    assert not consistent_histories(store, (FIRST, SECOND))
    store.clear_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)
    _save(store, 1, at=SECOND.start)
    assert _record(store, (set(), {1}), window=SECOND)
    assert summary(store, SECOND)["complete"]
    assert not consistent_histories(store, (FIRST, SECOND))


def test_native_registration_before_eligibility_retains_address_after_duplicate_release():
    store = MemoryRuntimeStateStore()
    assert _record(store, (set(), set()))
    state = {
        "scope": "scope", "project_id": PROJECT, "reserve_size": 1,
        "reserve": [{"handle": "old_channel", "observed_at": (START + 5 * MINUTE).isoformat(),
                     "surface": "CHANNEL", "engine": "test", "query_kind": "test", "language": "en"}],
    }
    store.put(SEARXNG_RUN, PRODUCT, state)
    row = TelegramCommunityRegistry(store).upsert(
        product_id=PRODUCT, canonical_key="telegram:1:community", title="Old",
        url="https://t.me/old_channel", kind="CHANNEL",
        metadata={"handle": "old_channel", "telegram_entity_id": 1, "native_research_status": "VERIFIED"},
    )
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"],
              {**row, "first_seen_at": SECOND.start.isoformat()})
    assert _record(store, (set(), set()), window=SECOND)
    candidate = SimpleNamespace(
        key=PRODUCT, project=PROJECT, scope="scope", demand=Demand(("CHANNEL",), 0, 0, 1),
        measured_at=(SECOND.start + MINUTE).isoformat(),
    )
    release(store, candidate, state, SECOND.start + 2 * MINUTE)
    assert store.get(SEARXNG_RUN, PRODUCT)["reserve"] == []
    assert len(store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)) == 1
    assert _record(store, ({1}, set()), window=SECOND, offset=4)
    data = summary(store, SECOND)
    assert (data["communities"], data["carried_addresses"], data["complete"]) == (0, 1, True)
    assert consistent_histories(store, (FIRST, SECOND))
    assert "old_channel" not in json.dumps(store.list_namespace(NAMESPACE))


def test_first_reserve_observation_survives_window_change_rename_and_later_rediscovery():
    store = MemoryRuntimeStateStore()
    for window in (FIRST, SECOND):
        store.put(SEARXNG_RUN, PRODUCT, {
            "project_id": PROJECT, "reserve_size": 1,
            "reserve": [{"handle": "old_channel", "observed_at": window.start.isoformat()}],
        })
        assert _record(store, (set(), set()), window=window)
    _save(store, 1, at=SECOND.start, name="renamed", aliases=["canonical:telegram:old_channel:community"])
    assert _record(store, ({1}, set()), window=SECOND, offset=4)
    data = summary(store, SECOND)
    assert (data["communities"], data["carried_addresses"], data["complete"]) == (0, 1, True)
    assert consistent_histories(store, (FIRST, SECOND))
