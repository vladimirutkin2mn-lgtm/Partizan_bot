import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from threading import Barrier
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from app.project_growth_plan_store import (
    HEAD_NAMESPACE,
    IDEMPOTENCY_NAMESPACE,
    VERSION_NAMESPACE,
    GrowthPlanConflictError,
    GrowthPlanVersionStore,
    fingerprint,
)
from app.runtime_store import MemoryRuntimeStateStore

FIXED_TIME = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def _save(repository, scope, *, revision=0, key="first", input_value="120.001", **kwargs):
    payload = {
        "request": {"budget_usd": input_value},
        "quote": {"execution_authorized": False, "variants": [{"accounts": 1}, {"accounts": 2}]},
        "snapshot_hash": fingerprint({"input": input_value}),
    }
    return repository.save(
        *scope,
        expected_revision=revision,
        idempotency_key=key,
        request_hash=fingerprint({
            "scope": [str(i) for i in scope], "revision": revision, "payload": payload,
        }),
        payload=payload,
        now=FIXED_TIME,
        **kwargs,
    )


def _assert_records(store, count):
    assert len(store.list_namespace(HEAD_NAMESPACE)) == int(count > 0)
    assert len(store.list_namespace(VERSION_NAMESPACE)) == count
    assert len(store.list_namespace(IDEMPOTENCY_NAMESPACE)) == count


def test_reads_on_empty_scope_do_not_create_rows():
    store = MemoryRuntimeStateStore()
    plans = GrowthPlanVersionStore(store)
    scope = (uuid4(), uuid4())

    assert plans.get_current(*scope) is None
    assert plans.get_version(*scope, 1) is None
    assert plans.find_idempotent(*scope, idempotency_key="miss", request_hash=fingerprint({})) is None
    _assert_records(store, 0)


def test_version_history_and_replay_after_new_revision_survive_new_store_instance():
    store = MemoryRuntimeStateStore()
    scope = (uuid4(), uuid4())
    first = _save(GrowthPlanVersionStore(store), scope)
    plans = GrowthPlanVersionStore(store)
    second = _save(plans, scope, revision=1, key="second", input_value="121.003")

    assert first["revision"] == 1
    assert second["revision"] == 2
    assert first["id"] != second["id"]
    assert first["created_at"] == FIXED_TIME.isoformat()
    assert first["project_id"] == str(scope[0])
    assert first["product_id"] == str(scope[1])
    assert first["payload"]["quote"]["execution_authorized"] is False
    assert plans.get_current(*scope) == second
    assert plans.get_version(*scope, 1) == first
    assert plans.get_version(*scope, 2) == second
    assert _save(plans, scope) == first
    _assert_records(store, 2)


def test_same_key_other_request_conflicts_and_same_request_retains_old_version():
    store = MemoryRuntimeStateStore()
    plans = GrowthPlanVersionStore(store)
    scope = (uuid4(), uuid4())
    first = _save(plans, scope)

    with pytest.raises(GrowthPlanConflictError) as conflict:
        _save(plans, scope, input_value="122")

    assert conflict.value.reason == "idempotency_conflict"
    assert plans.get_current(*scope) == first
    assert _save(plans, scope) == first
    _assert_records(store, 1)


def test_stale_revision_returns_conflict_with_actual_revision_without_new_rows():
    store = MemoryRuntimeStateStore()
    plans = GrowthPlanVersionStore(store)
    scope = (uuid4(), uuid4())
    first = _save(plans, scope)

    with pytest.raises(GrowthPlanConflictError) as conflict:
        _save(plans, scope, revision=0, key="stale")
    assert conflict.value.reason == "revision_conflict"
    assert conflict.value.current_revision == 1
    assert plans.get_current(*scope) == first
    assert plans.get_version(*scope, 2) is None
    _assert_records(store, 1)


def test_scopes_isolate_heads_history_and_idempotency_even_with_the_same_key():
    store = MemoryRuntimeStateStore()
    plans = GrowthPlanVersionStore(store)
    project, product = uuid4(), uuid4()
    scopes = [(project, product), (project, uuid4()), (uuid4(), product)]
    versions = [_save(plans, scope, input_value=str(i)) for i, scope in enumerate(scopes, 2)]

    assert len({v["id"] for v in versions}) == 3
    assert all(v["revision"] == 1 for v in versions)
    for scope, version in zip(scopes, versions, strict=True):
        assert plans.get_current(*scope) == version
        assert plans.get_version(*scope, 1) == version
        assert plans.get_version(*scope, 2) is None


def test_payload_is_immutable_across_input_and_all_returned_nested_containers():
    store = MemoryRuntimeStateStore()
    plans = GrowthPlanVersionStore(store)
    scope = (uuid4(), uuid4())
    payload = {"quote": {"variants": [{"accounts": 2}], "cost": "120.001"}}
    request_hash = fingerprint({"request": "one"})
    save_args = {"expected_revision": 0, "idempotency_key": "key", "request_hash": request_hash}
    saved = plans.save(*scope, payload=payload, **save_args)
    payload["quote"]["variants"][0]["accounts"] = 999
    saved["payload"]["quote"]["cost"] = "-1"
    plans.get_current(*scope)["payload"]["quote"]["variants"].clear()
    plans.find_idempotent(*scope, idempotency_key="key", request_hash=request_hash)["payload"].clear()
    plans.get_version(*scope, 1)["payload"]["quote"].clear()

    assert plans.get_version(*scope, 1)["payload"] == {
        "quote": {"variants": [{"accounts": 2}], "cost": "120.001"}
    }
    _assert_records(store, 1)


class _BarrierStore(MemoryRuntimeStateStore):
    """Ensure two separate sessions race after reading the same head."""

    def __init__(self):
        super().__init__()
        self.barrier = Barrier(2)

    def replace_snapshots(self, changes):
        if self.barrier is not None:
            self.barrier.wait(timeout=10)
        return super().replace_snapshots(changes)


@pytest.mark.parametrize(
    ("same_key", "same_intent", "conflict_reason"),
    [
        (False, False, "revision_conflict"),
        (True, False, "idempotency_conflict"),
        (True, True, None),
    ],
)
def test_atomic_concurrent_writers(same_key, same_intent, conflict_reason):
    store = _BarrierStore()
    scope = (uuid4(), uuid4())

    def writer(index):
        try:
            return _save(
                GrowthPlanVersionStore(store),
                scope,
                key="first" if same_key or index == 1 else "second",
                input_value="120.001" if same_intent or index == 1 else "121.003",
            )
        except GrowthPlanConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(writer, (1, 2)))

    successes = [r for r in outcomes if isinstance(r, dict)]
    failures = [r for r in outcomes if isinstance(r, GrowthPlanConflictError)]
    if conflict_reason is None:
        assert len(successes) == 2
        assert successes[0] == successes[1]
        assert failures == []
    else:
        assert len(successes) == len(failures) == 1
        assert failures[0].reason == conflict_reason

    plans = GrowthPlanVersionStore(store)
    assert plans.get_current(*scope) == successes[0]
    assert plans.get_version(*scope, 2) is None
    _assert_records(store, 1)


def test_concurrent_update_keeps_original_and_exactly_one_next_revision():
    store = _BarrierStore()
    store.barrier = None
    scope = (uuid4(), uuid4())
    plans = GrowthPlanVersionStore(store)
    original = _save(plans, scope)
    store.barrier = Barrier(2)

    def writer(index):
        try:
            return _save(
                GrowthPlanVersionStore(store),
                scope,
                revision=1,
                key=f"update-{index}",
                input_value=f"121.00{index}",
            )
        except GrowthPlanConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(writer, (1, 2)))

    successes = [r for r in outcomes if isinstance(r, dict)]
    failures = [r for r in outcomes if isinstance(r, GrowthPlanConflictError)]
    assert len(successes) == len(failures) == 1
    assert failures[0].reason == "revision_conflict"
    assert failures[0].current_revision == 2
    assert successes[0]["revision"] == 2
    assert plans.get_current(*scope) == successes[0]
    assert plans.get_version(*scope, 1) == original
    assert plans.get_version(*scope, 3) is None
    _assert_records(store, 2)


def test_deduplicates_same_retry_if_winner_commits_between_idempotency_read_and_head_read():
    scope = (uuid4(), uuid4())

    class InterposedStore(MemoryRuntimeStateStore):
        winner = None

        def get(self, namespace, key):
            if self.winner is None and namespace == HEAD_NAMESPACE:
                self.winner = "committing"
                self.winner = _save(GrowthPlanVersionStore(self), scope)
            return super().get(namespace, key)

    store = InterposedStore()

    assert _save(GrowthPlanVersionStore(store), scope) == store.winner
    _assert_records(store, 1)


def test_created_at_is_normalized_to_utc_and_fingerprint_is_stable():
    plans = GrowthPlanVersionStore(MemoryRuntimeStateStore())
    scope = (uuid4(), uuid4())
    request = {"c": ["0.1", False], "a": {"y": "1.001"}}
    assert fingerprint(request) == fingerprint({"a": {"y": "1.001"}, "c": ["0.1", False]})
    assert fingerprint(request) != fingerprint({**request, "a": {"y": "1.002"}})

    saved = plans.save(
        *scope,
        expected_revision=0,
        idempotency_key="timezone",
        request_hash=fingerprint(request),
        payload=request,
        now=datetime(2026, 12, 16, 16, 0, tzinfo=timezone(timedelta(hours=4))),
    )
    assert saved["created_at"] == FIXED_TIME.isoformat()


@pytest.mark.parametrize(
    "override",
    [
        {"expected_revision": -1},
        {"expected_revision": True},
        {"idempotency_key": ""},
        {"idempotency_key": " "},
        {"idempotency_key": "x" * 129},
        {"request_hash": "abc"},
        {"payload": []},
        {"payload": {"invalid": float("nan")}},
        {"now": datetime(2026, 12, 16)},
    ],
)
def test_invalid_save_arguments_do_not_create_rows(override):
    store = MemoryRuntimeStateStore()
    plans = GrowthPlanVersionStore(store)
    params = {
        "expected_revision": 0,
        "idempotency_key": "valid",
        "request_hash": fingerprint({"input": "v"}),
        "payload": {"quote": {"execution_authorized": False}},
        **override,
    }
    with pytest.raises(ValueError):
        plans.save(uuid4(), uuid4(), **params)
    _assert_records(store, 0)



def test_database_atomic_growth_plan_revision():
    # CI provisions an isolated, migrated local postgres service. Never open a
    # connection for this test in an ordinary local or production environment.
    database = urlsplit(os.environ.get("DATABASE_URL", ""))
    if os.environ.get("CI") != "true" or database.hostname not in ("localhost", "127.0.0.1", "::1"):
        pytest.skip("requires an isolated CI PostgreSQL service")

    from app.runtime_store import DatabaseRuntimeStateStore

    class InterposedDatabaseStore(DatabaseRuntimeStateStore):
        barrier = Barrier(2)

        def replace_snapshots(self, changes):
            self.barrier.wait(timeout=10)
            return super().replace_snapshots(changes)

    store = InterposedDatabaseStore()
    scope = (uuid4(), uuid4())
    scope_key = ":".join(str(value) for value in scope)

    def writer(index):
        try:
            return _save(
                GrowthPlanVersionStore(store),
                scope,
                key=f"db-{index}",
                input_value=f"120.00{index}",
            )
        except GrowthPlanConflictError as exc:
            return exc

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(writer, (1, 2)))
        successes = [value for value in outcomes if isinstance(value, dict)]
        failures = [value for value in outcomes if isinstance(value, GrowthPlanConflictError)]
        assert len(successes) == len(failures) == 1
        assert failures[0].reason == "revision_conflict"
        plans = GrowthPlanVersionStore(DatabaseRuntimeStateStore())
        assert plans.get_current(*scope) == successes[0]
        assert plans.get_version(*scope, 2) is None
        match = {"project_id": str(scope[0]), "product_id": str(scope[1])}
        assert len(store.list_namespace(VERSION_NAMESPACE, match=match)) == 1
        assert len(store.list_namespace(IDEMPOTENCY_NAMESPACE, match=match)) == 1
    finally:
        store.delete(HEAD_NAMESPACE, scope_key)
        store.delete(VERSION_NAMESPACE, f"{scope_key}:1")
        store.delete(VERSION_NAMESPACE, f"{scope_key}:2")
        for index in (1, 2):
            key_hash = hashlib.sha256(f"db-{index}".encode()).hexdigest()
            store.delete(IDEMPOTENCY_NAMESPACE, f"{scope_key}:{key_hash}")
