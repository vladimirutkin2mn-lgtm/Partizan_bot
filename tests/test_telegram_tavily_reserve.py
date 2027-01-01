"""The reviewed addresses share the existing Telegram verification allowance."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_discovery_stage_queue import searxng_summary
from app.telegram_searxng_demand import Demand
from app.telegram_searxng_reserve import (
    CAPACITY,
    REVIEW_INTERVAL,
    SEARXNG_RUN,
    add_stats,
    pending_checks,
    release,
    reserve,
    reserve_tavily,
    verification_plan,
)

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
BATCH = "b" * 64


@pytest.fixture
def scenario():
    store = MemoryRuntimeStateStore()
    candidate = SimpleNamespace(
        key=str(uuid4()), project=str(uuid4()), scope="a" * 64,
        demand=Demand(("CHANNEL", "GROUP"), 0, 0, 3), measured_at=NOW.isoformat(),
    )
    state = {"scope": candidate.scope, "project_id": candidate.project, "reserve": [],
             "reserve_size": 0, "stats_since": NOW.isoformat()}
    return store, candidate, state


def test_mixed_reserve_release_and_native_merge(scenario):
    store, candidate, state = scenario
    plan = SimpleNamespace(kind="CHANNEL", surface="CHANNEL", language="en")
    state, _ = reserve(store, candidate, state, ["search_first"], plan, "bing", NOW)
    state = add_stats(state, "CHANNEL", attempts=1, completed=1, reserved=1)
    stats = state["stats"]
    state, decisions = reserve_tavily(
        store, candidate, state, ["batch_first", "batch_second", "batch_third"], BATCH, NOW,
    )
    assert set(decisions.values()) == {"RESERVED"}
    assert state["stats"] == stats and state["tavily_stats"] == {"reserved": 3, "released": 0}
    row = state["reserve"][-1]
    assert row["surface"] == row["query_kind"] == "UNKNOWN" and row["language"] is None
    assert row["discovery_source"] == "TAVILY" and row["discovery_batch"] == BATCH
    registry = TelegramCommunityRegistry(store)
    assert not registry.list_for_product(candidate.key)
    assert store.get(SEARXNG_RUN, candidate.key) is None  # Planning is pure.
    store.put(SEARXNG_RUN, candidate.key, state)
    release(store, candidate, state, NOW)
    updated = store.get(SEARXNG_RUN, candidate.key)
    assert updated["reserve_size"] == 1
    assert updated["release_due"] == (NOW + REVIEW_INTERVAL).isoformat()
    assert updated["stats"]["CHANNEL"] == {**stats["CHANNEL"], "released": 1}
    assert updated["tavily_stats"] == {"reserved": 3, "released": 2}
    rows = {entry["metadata"]["handle"]: entry for entry in registry.list_for_product(candidate.key)}
    assert set(rows) == {"search_first", "batch_first", "batch_second"}
    native = rows["batch_first"]["metadata"]
    assert native["source_type"] == native["discovery_source"] == "TAVILY"
    assert native["discovery_batch"] == BATCH
    assert native["native_research_status"] == "NOT_CHECKED" and native["actionability"] == "RESEARCH_ONLY"
    assert native["audience_decision"] == "UNKNOWN" and native["action_target_url"] is None
    assert native["publisher_permission_verified"] is False
    assert {"searxng_engine", "searxng_query_kind", "searxng_language"}.isdisjoint(native)
    assert native["searxng_observed_at"] == native["searxng_released_at"] == NOW.isoformat()
    assert pending_checks(store, candidate, NOW, limit=3) == 3
    assert verification_plan(store, candidate, updated, NOW)[0] == "WAITING"
    assert verification_plan(store, candidate, updated, NOW + REVIEW_INTERVAL)[0] == "AWAITING_SCAN"
    candidate.measured_at = (NOW + REVIEW_INTERVAL).isoformat()
    assert verification_plan(store, candidate, updated, NOW + REVIEW_INTERVAL) == ("PENDING_CHECKS", 0)
    # A real registry upsert promotes a handle to a numeric peer. Native kind
    # replaces source_type; the immutable discovery evidence must survive.
    merged = registry.upsert(
        product_id=candidate.key, canonical_key="telegram:123456:community", title="Verified",
        url="https://t.me/batch_first", kind="GROUP",
        metadata={"handle": "batch_first", "telegram_entity_id": 123456,
                  "source_type": "GROUP", "native_research_status": "VERIFIED",
                  "source_checked_at": (NOW + REVIEW_INTERVAL).isoformat()},
    )
    meta = merged["metadata"]
    assert meta["source_type"] == "GROUP" and meta["discovery_source"] == "TAVILY"
    assert meta["discovery_batch"] == BATCH
    candidate.demand = Demand(("GROUP",), 2, 1, 3)
    assert verification_plan(store, candidate, updated, NOW + REVIEW_INTERVAL) == ("ENOUGH_TARGETS", 0)
    candidate.demand = Demand(("GROUP",), 0, 0, 3)
    assert verification_plan(store, candidate, updated, NOW + REVIEW_INTERVAL) == ("QUEUED", 1)
    release(store, candidate, updated, NOW + REVIEW_INTERVAL)
    final = store.get(SEARXNG_RUN, candidate.key)
    assert final["reserve_size"] == 0 and final["tavily_stats"] == {"reserved": 3, "released": 3}
    assert final["stats"] == updated["stats"]
    assert store.get("telegram_searxng_service", "instance") is None


def test_tavily_uses_common_admission_constraints(scenario):
    store, candidate, state = scenario
    registry = TelegramCommunityRegistry(store)
    registry.stage_public_handle_if_new(product_id=candidate.key, handle="already_known", title="Known",
                                        kind="UNKNOWN", metadata={})
    TelegramCommunityRestrictionMemory(store).remember(
        candidate.project, "blocked_handle", reason="WRITE_FORBIDDEN",
    )
    plan = SimpleNamespace(kind="GROUP", surface="GROUP", language="ru")
    handles = [f"queued_{i:02}" for i in range(CAPACITY - 1)]
    state, _ = reserve(store, candidate, state, handles, plan, "duckduckgo", NOW)
    updated, decisions = reserve_tavily(
        store, candidate, state,
        ["new_handle", "already_known", "blocked_handle", "queued_00", "invalidbot", "overflow_handle"],
        BATCH, NOW,
    )
    assert decisions == {
        "new_handle": "RESERVED", "already_known": "KNOWN", "blocked_handle": "RESTRICTED",
        "queued_00": "IN_RESERVE", "invalidbot": "INVALID", "overflow_handle": "RESERVE_FULL",
    }
    assert state["reserve_size"] == CAPACITY - 1 and updated["reserve_size"] == CAPACITY
    assert updated["tavily_stats"] == {"reserved": 1, "released": 0}
    assert store.get(SEARXNG_RUN, candidate.key) is None


def test_public_summary_separates_source_counts_and_omits_batch(scenario):
    store, candidate, state = scenario
    state, _ = reserve_tavily(store, candidate, state, ["unverified_handle"], BATCH, NOW)
    summary = searxng_summary(state, NOW)
    assert summary == {"reserve_size": 1, "tavily": {"reserved": 1, "released": 0, "in_reserve": 1}}
    assert BATCH not in repr(summary) and "unverified_handle" not in repr(summary)
    malformed = {**state, "tavily_stats": {"reserved": 0, "released": 0}}
    assert searxng_summary(malformed, NOW) == {"reserve_size": 1}


def test_restricted_at_release_does_not_receive_a_registry_row(scenario):
    store, candidate, state = scenario
    state, _ = reserve_tavily(
        store, candidate, state, ["late_restricted", "late_duplicate", "real_candidate"], BATCH, NOW,
    )
    registry = TelegramCommunityRegistry(store)
    registry.stage_public_handle_if_new(product_id=candidate.key, handle="late_duplicate", title="Known",
                                        kind="UNKNOWN", metadata={})
    TelegramCommunityRestrictionMemory(store).remember(
        candidate.project, "late_restricted", reason="WRITE_FORBIDDEN",
    )
    store.put(SEARXNG_RUN, candidate.key, state)
    release(store, candidate, state, NOW, guard=lambda: False)
    assert store.get(SEARXNG_RUN, candidate.key) == state
    assert not registry.knows_public_handle(candidate.key, "real_candidate")
    release(store, candidate, state, NOW)
    final = store.get(SEARXNG_RUN, candidate.key)
    assert final["reserve_size"] == 0
    assert final["tavily_stats"] == {"reserved": 3, "released": 1}
    assert not registry.knows_public_handle(candidate.key, "late_restricted")
    assert registry.knows_public_handle(candidate.key, "real_candidate")
