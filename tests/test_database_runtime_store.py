from uuid import uuid4

from sqlalchemy import event, inspect

from app.db import get_sync_engine
from app.runtime_store import DatabaseRuntimeStateStore


def test_database_runtime_store_round_trip() -> None:
    store = DatabaseRuntimeStateStore()
    namespace = f"ci-{uuid4()}"
    first_key = str(uuid4())
    second_key = str(uuid4())

    try:
        store.put(namespace, first_key, {"name": "Oracle", "count": 1})
        store.put(namespace, second_key, {"name": "Partizan", "count": 2})

        assert store.get(namespace, first_key) == {"name": "Oracle", "count": 1}
        rows = store.list_namespace(namespace)
        assert {row["name"] for row in rows} == {"Oracle", "Partizan"}
        assert store.list_namespace(namespace, match={"name": "Oracle"}) == [{"name": "Oracle", "count": 1}]
        assert store.list_namespace(namespace, match={"absent": "value"}) == []

        store.delete(namespace, first_key)
        assert store.get(namespace, first_key) is None
        assert store.get(namespace, second_key) == {"name": "Partizan", "count": 2}
    finally:
        store.clear_namespace(namespace)


def test_database_runtime_store_put_if_absent_reports_insert_and_conflict() -> None:
    store = DatabaseRuntimeStateStore()
    namespace = f"ci-reservation-{uuid4()}"
    key = str(uuid4())

    try:
        assert store.put_if_absent(namespace, key, {"winner": "first"}) is True
        assert store.get(namespace, key) == {"winner": "first"}

        assert store.put_if_absent(namespace, key, {"winner": "second"}) is False
        assert store.get(namespace, key) == {"winner": "first"}
    finally:
        store.clear_namespace(namespace)


def test_migrations_create_channel_first_runtime_tables() -> None:
    table_names = set(inspect(get_sync_engine()).get_table_names())
    expected = {
        "runtime_snapshots",
        "distribution_plays",
        "distribution_experiments",
        "distribution_analytics_events",
        "distribution_experiment_spend",
        "distribution_growth_decisions",
        "distribution_learning_entries",
    }

    assert expected.issubset(table_names)


def test_database_runtime_store_compare_and_swap_prevents_lost_updates() -> None:
    store = DatabaseRuntimeStateStore()
    namespace = f"ci-voice-cas-{uuid4()}"
    key = str(uuid4())
    try:
        first = {"assignment_revision": 1, "voice": "v1"}
        second = {"assignment_revision": 2, "voice": "v2"}
        store.put(namespace, key, first)
        assert store.compare_and_swap(namespace, key, first, second) is True
        assert store.compare_and_swap(namespace, key, first, {"voice": "stale"}) is False
        assert store.get(namespace, key) == second
    finally:
        store.clear_namespace(namespace)


def test_database_snapshot_batch_rolls_back_even_when_only_one_key_already_exists():
    store = DatabaseRuntimeStateStore()
    namespace = f"ci-group-draft-{uuid4()}"
    try:
        assert store.insert_snapshots([(namespace, "a", {"text": "reviewed"}), (namespace, "b", {})])
        assert not store.insert_snapshots([(namespace, "c", {}), (namespace, "a", {"text": "replacement"})])
        assert store.get(namespace, "a") == {"text": "reviewed"}
        assert store.get(namespace, "c") is None
    finally:
        store.clear_namespace(namespace)


def test_database_snapshot_insert_checks_all_expectations_without_writing_them() -> None:
    store = DatabaseRuntimeStateStore()
    guards = f"ci-guards-{uuid4()}"
    targets = f"ci-targets-{uuid4()}"
    rows = [(targets, "a", {"lead": 1}), (targets, "b", {"lead": 2})]
    expected = {(guards, "approval"): {"revision": 1}, (guards, "restriction"): None}
    try:
        # Each attempt uses the same earlier observation, even if another writer changed it.
        for approval, restriction in (({"revision": 2}, None), (None, None), ({"revision": 1}, {})):
            for key, value in (("approval", approval), ("restriction", restriction)):
                if value is None:
                    store.delete(guards, key)
                else:
                    store.put(guards, key, value)
            assert store.insert_snapshots(rows, expected=expected) is False
            assert store.list_namespace(targets) == []
            assert store.get(guards, "approval") == approval
            assert store.get(guards, "restriction") == restriction

        store.put(guards, "approval", {"revision": 1})
        store.delete(guards, "restriction")
        assert store.insert_snapshots(rows, expected=expected) is True
        assert store.insert_snapshots(rows, expected=expected) is False
        conflict = [(targets, "c", {"lead": 3}), (targets, "a", {"lead": 4})]
        assert store.insert_snapshots(conflict, expected=expected) is False
        assert store.get_many(targets, ["a", "b", "c"]) == {"a": {"lead": 1}, "b": {"lead": 2}}
        assert store.get(guards, "approval") == {"revision": 1}
        assert store.get(guards, "restriction") is None
    finally:
        store.clear_namespace(guards)
        store.clear_namespace(targets)


def test_absent_guard_added_by_another_writer_after_select_blocks_the_batch() -> None:
    store = DatabaseRuntimeStateStore()
    engine = get_sync_engine()
    namespace = f"ci-absence-{uuid4()}"

    def another_writer(conn, cursor, statement, parameters, context, executemany):
        if "FOR UPDATE" in statement:
            # Independent transaction between the guard read and the attempted insert.
            store.put(namespace, "restriction", {"blocked": True})

    event.listen(engine, "after_cursor_execute", another_writer)
    try:
        assert not store.insert_snapshots(
            [(namespace, "lead", {}), (namespace, "receipt", {})],
            expected={(namespace, "restriction"): None},
        )
        assert store.list_namespace(namespace) == [{"blocked": True}]
    finally:
        event.remove(engine, "after_cursor_execute", another_writer)
        store.clear_namespace(namespace)


def test_database_snapshot_pair_rolls_back_after_second_row_changes():
    store = DatabaseRuntimeStateStore()
    namespace = f"ci-group-review-bind-{uuid4()}"
    try:
        assert store.insert_snapshots(
            [(namespace, "action", {"text": "edited"}), (namespace, "plan", {"v": 2})]
        )
        changes = [
            (namespace, "action", {"text": "edited"}, {"text": "bound"}),
            (namespace, "plan", {"v": 1}, {"v": 3}),
        ]
        assert not store.replace_snapshots(changes)
        assert store.get(namespace, "action") == {"text": "edited"}
        changes[1] = (namespace, "plan", {"v": 2}, {"v": 3})
        assert store.replace_snapshots(changes)
        assert store.get(namespace, "plan") == {"v": 3}
    finally:
        store.clear_namespace(namespace)


def test_database_batch_reads_only_requested_keys_and_namespace():
    store = DatabaseRuntimeStateStore()
    namespace = f"ci-stock-{uuid4()}"
    other = f"ci-other-{uuid4()}"
    keys = [str(i) for i in range(501)]
    try:
        assert store.insert_snapshots([(namespace, key, {"key": key}) for key in keys])
        store.put(namespace, "extra", {"not_requested": True})
        store.put(other, "1", {"other": True})
        assert store.get_many(namespace, []) == {}
        assert store.get_many(namespace, [*keys, "missing", "1"]) == {k: {"key": k} for k in keys}
    finally:
        store.clear_namespace(namespace)
        store.clear_namespace(other)
