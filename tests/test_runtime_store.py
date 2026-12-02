from unittest.mock import MagicMock

from sqlalchemy.dialects import postgresql

from app import runtime_store
from app.runtime_store import MemoryRuntimeStateStore


def test_memory_runtime_store_round_trip_and_namespace_clear() -> None:
    store = MemoryRuntimeStateStore()
    store.put("product", "one", {"name": "Oracle", "status": "CONFIRMED"})
    store.put("icp", "one", {"count": 10})

    assert store.get("product", "one") == {"name": "Oracle", "status": "CONFIRMED"}
    assert store.get("icp", "one") == {"count": 10}

    store.clear_namespace("product")
    assert store.get("product", "one") is None
    assert store.get("icp", "one") == {"count": 10}


def test_memory_runtime_store_returns_copy() -> None:
    store = MemoryRuntimeStateStore()
    store.put("test", "one", {"value": 1})
    payload = store.get("test", "one")
    assert payload is not None
    payload["value"] = 2
    assert store.get("test", "one") == {"value": 1}


def test_database_namespace_filter_applies_bound_jsonb_match(monkeypatch) -> None:
    session = MagicMock()
    factory = MagicMock()
    factory.return_value.__enter__.return_value = session
    monkeypatch.setattr(runtime_store, "get_sync_session_factory", lambda: factory)
    runtime_store.DatabaseRuntimeStateStore().list_namespace("events", match={"results_revision": "example"})
    statement = session.scalars.call_args.args[0].compile(dialect=postgresql.dialect())
    assert "runtime_snapshots.payload @>" in str(statement)
    assert set(statement.params) == {"namespace_1", "payload_1"}
    assert statement.params == {"namespace_1": "events", "payload_1": {"results_revision": "example"}}


def test_memory_snapshot_batch_is_all_or_nothing_on_a_conflicting_key():
    store = MemoryRuntimeStateStore()
    assert store.insert_snapshots([("plans", "a", {"text": "reviewed"}), ("plans", "b", {})])
    assert not store.insert_snapshots([("plans", "c", {}), ("plans", "a", {"text": "replacement"})])
    assert store.get("plans", "a") == {"text": "reviewed"}
    assert store.get("plans", "c") is None
