"""Atomic replacement with read-only guards; no provider or customer data."""

import os
from uuid import uuid4

import pytest

from app.runtime_store import DatabaseRuntimeStateStore, MemoryRuntimeStateStore


@pytest.fixture(params=["memory", "postgres"])
def store_and_ns(request):
    if request.param == "postgres":
        # The isolated CI PostgreSQL database is migrated before pytest.
        # Never perform this write test against a configured production DSN.
        if (os.environ.get("CI") != "true" or os.environ.get("DATABASE_URL") !=
                "postgresql+asyncpg://partizan:partizan@localhost:5432/partizan"):
            pytest.skip("Isolated CI PostgreSQL is not available")
        store = DatabaseRuntimeStateStore()
    else:
        store = MemoryRuntimeStateStore()
    namespace = "test_guarded_replace_" + uuid4().hex
    try:
        yield store, namespace
    finally:
        store.clear_namespace(namespace)


def test_guarded_replace_all_or_nothing(store_and_ns):
    store, ns = store_and_ns
    store.put(ns, "reserve", {"count": 0})
    store.put(ns, "permission", {"enabled": True})
    guards = {(ns, "permission"): {"enabled": True}, (ns, "restriction"): None}
    changes = [
        (ns, "reserve", {"count": 0}, {"count": 42}),
        (ns, "receipt", None, {"added": 42}),
    ]
    # Receipt sorts before restriction: failure must roll back the prior writes.
    store.put(ns, "restriction", {"blocked": True})
    assert not store.replace_snapshots(changes, expected=guards)
    assert store.get(ns, "reserve") == {"count": 0}
    assert store.get(ns, "receipt") is None
    store.delete(ns, "restriction")
    store.put(ns, "permission", {"enabled": False})
    assert not store.replace_snapshots(changes, expected=guards)
    assert store.get(ns, "receipt") is None
    store.put(ns, "permission", {"enabled": 1})
    assert type(store.get(ns, "permission")["enabled"]) is int
    assert not store.replace_snapshots(changes, expected=guards)
    assert store.get(ns, "receipt") is None
    # The existing ORM put() compares assigned JSON dictionaries in Python,
    # where 1 == True; it can skip this type-only update. Set the actual
    # JSONB value using an explicit conditional UPDATE before testing success.
    assert store.compare_and_swap(ns, "permission", {"enabled": 1}, {"enabled": True})
    assert store.get(ns, "permission")["enabled"] is True
    assert store.replace_snapshots(changes, expected=guards)
    assert store.get(ns, "reserve") == {"count": 42}
    assert store.get(ns, "receipt") == {"added": 42}
    assert store.get(ns, "permission")["enabled"] is True
    assert store.get(ns, "restriction") is None
    assert not store.replace_snapshots(changes, expected=guards)


def test_conflicting_guard_and_duplicate_targets_refused(store_and_ns):
    store, ns = store_and_ns
    store.put(ns, "reserve", {"count": 0})
    change = (ns, "reserve", {"count": 0}, {"count": 42})
    assert not store.replace_snapshots([change], expected={(ns, "reserve"): None})
    assert not store.replace_snapshots([change, change], expected={})
    assert store.get(ns, "reserve") == {"count": 0}
