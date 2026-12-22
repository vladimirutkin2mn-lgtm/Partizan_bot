"""Synthetic registry and project history. No external services."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.autonomous_opportunity_refresh import completed_refresh_evidence
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_channel_discovery_window import channel_window, public_channel_window
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE

NOW = datetime(2026, 12, 23, 5, tzinfo=UTC)


def test_channel_count_uses_new_verified_peers_per_project_across_renames_failures_and_expiry():
    product, project = uuid4(), uuid4()
    store = MemoryRuntimeStateStore()

    def save(peer, handle, hour, *, owner=product, status="VERIFIED"):
        store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, handle, {
            "product_id": str(owner), "first_seen_at": (NOW + timedelta(hours=hour)).isoformat(),
            "native_snapshot": {
                "telegram_entity_id": peer, "handle": handle, "native_research_status": status,
            },
        })

    def complete(hour, peers, previous=None, active=project):
        start = NOW + timedelta(hours=hour)
        end = start + timedelta(minutes=1)
        return {
            "status": "REFRESHED", "product_id": str(product), "telegram_preflight_project_id": str(active),
            "attempted_at": start.isoformat(), "last_success_at": end.isoformat(),
            "telegram_channel_window": channel_window(
                store, product, active, completed_refresh_evidence(previous), peers, start, end,
            ),
        }

    save(1234567, "first_channel", 0)
    save(2, "old_channel", -1)
    save(3, "unchecked", 0, status="UNKNOWN")
    save(4, "unrelated", 0, owner=uuid4())
    save(5, "not_yet_eligible", 0)
    first = complete(0, {1234567, 2, 3, 4})
    assert public_channel_window(first) == {"since": NOW, "count": 1}
    assert "1234567" not in str(first) and "first_channel" not in str(first)
    failure = {
        "status": "FAILED", "last_completed_search": completed_refresh_evidence(first),
        "last_success_at": first["last_success_at"],
    }
    save(1234567, "renamed", 6)
    save(6, "next_channel", 6)
    second = complete(6, {1234567, 5, 6}, failure)
    assert public_channel_window(second) == {"since": NOW, "count": 3}
    assert public_channel_window(complete(12, set(), second))["count"] == 3
    assert public_channel_window(complete(12, {1234567}, second, uuid4()))["count"] == 0
    later = complete(72, {1234567}, second)
    assert public_channel_window(later) == {"since": NOW + timedelta(minutes=1), "count": 1}
    assert public_channel_window(complete(78, set(), later))["count"] == 0


def test_missing_or_invalid_search_evidence_is_not_a_measured_zero():
    assert public_channel_window({"last_success_at": NOW.isoformat()}) is None
    for digest, when in (("bad", NOW), ("a" * 64, NOW + timedelta(minutes=1))):
        assert public_channel_window({
            "last_success_at": NOW.isoformat(),
            "telegram_channel_window": {"since": NOW.isoformat(), "channels": {digest: when.isoformat()}},
        }) is None
