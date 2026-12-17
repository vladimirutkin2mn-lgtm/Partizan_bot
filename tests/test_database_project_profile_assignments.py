"""P5 concurrency integration tests against only the disposable, migrated CI DB."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Lock
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url
from test_project_profile_assignments import NOW, make_fixture

from app.account_pool_store import ACCOUNT_NAMESPACE, SESSION_NAMESPACE
from app.config import get_settings
from app.project_profile_assignments import (
    ASSIGN_RECEIPTS,
    BINDING_INDEX,
    BINDINGS,
    CLAIMS,
    AssignmentError,
    ProfileAssignments,
)
from app.runtime_store import DatabaseRuntimeStateStore


def _safe_ci_database() -> bool:
    if os.getenv("CI") != "true":
        return False
    url = make_url(get_settings().database_url)
    return (
        url.get_backend_name() == "postgresql"
        and url.host in ("localhost", "127.0.0.1")
        and url.port == 5432
        and url.database == "partizan"
        and url.username == "partizan"
    )


pytestmark = pytest.mark.skipif(not _safe_ci_database(), reason="requires isolated CI PostgreSQL")


class _Scope:
    """Only private UUID-prefixed namespaces are visible or cleared."""

    def __init__(self):
        self.prefix = f"p5-{uuid4().hex[:20]}:"
        self.namespaces = set()
        self.lock = Lock()

    def namespace(self, namespace):
        name = self.prefix + namespace
        assert len(name) <= 80
        with self.lock:
            self.namespaces.add(name)
        return name

    def cleanup(self):
        store = DatabaseRuntimeStateStore()
        for namespace in self.namespaces:
            assert namespace.startswith(self.prefix)
            store.clear_namespace(namespace)


class _ScopedStore(DatabaseRuntimeStateStore):
    def __init__(self, scope):
        self.scope = scope

    def get(self, namespace, entity_key):
        return super().get(self.scope.namespace(namespace), entity_key)

    def put(self, namespace, entity_key, payload):
        return super().put(self.scope.namespace(namespace), entity_key, payload)

    def put_if_absent(self, namespace, entity_key, payload):
        return super().put_if_absent(self.scope.namespace(namespace), entity_key, payload)

    def insert_snapshots(self, rows):
        return super().insert_snapshots([
            (self.scope.namespace(ns), key, payload) for ns, key, payload in rows
        ])

    def compare_and_swap(self, namespace, entity_key, expected, replacement):
        return super().compare_and_swap(self.scope.namespace(namespace), entity_key, expected, replacement)

    def replace_snapshots(self, changes):
        return super().replace_snapshots([
            (self.scope.namespace(ns), key, old, new) for ns, key, old, new in changes
        ])

    def delete(self, namespace, entity_key):
        return super().delete(self.scope.namespace(namespace), entity_key)

    def clear_namespace(self, namespace):
        return super().clear_namespace(self.scope.namespace(namespace))

    def list_namespace(self, namespace, *, match=None):
        return super().list_namespace(self.scope.namespace(namespace), match=match)


@pytest.fixture()
def isolated_scope():
    scope = _Scope()
    try:
        yield scope
    finally:
        scope.cleanup()


def _assign(store, fixture, request_id=None):
    return ProfileAssignments(store, fixture.applications).assign(
        fixture.context,
        strategy_id=fixture.version.strategy_id,
        strategy_revision=fixture.version.revision,
        requirement=fixture.requirement,
        account_id=fixture.account_ids[0],
        role="PUBLISH",
        expected_revision=0,
        request_id=request_id or uuid4(),
        now=NOW,
    )


def test_postgres_parallel_projects_cannot_bind_same_native_account(isolated_scope):
    store = _ScopedStore(isolated_scope)
    first = make_fixture(store, accounts=1)
    native_ids = tuple(store.get(ACCOUNT_NAMESPACE, aid)["native_id"] for aid in first.account_ids)
    second = make_fixture(store, account_ids=first.account_ids, native_ids=native_ids)
    assert first.context.project_id != second.context.project_id
    barrier = Barrier(2)

    class RacingStore(_ScopedStore):
        def replace_snapshots(self, changes):
            if any(ns == BINDINGS and old is None for ns, _, old, _ in changes):
                barrier.wait(timeout=30)
            return super().replace_snapshots(changes)

    def attempt(fixture):
        try:
            return _assign(RacingStore(isolated_scope), fixture)
        except AssignmentError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        a, b = executor.map(attempt, (first, second))
    assert (a is None) != (b is None)
    winner = a or b
    fresh = _ScopedStore(isolated_scope)
    winning_view = ProfileAssignments(fresh, first.applications)
    assert winning_view.list_project(winner.project_id) == (winner,)
    loser_id = second.context.project_id if a is not None else first.context.project_id
    assert winning_view.list_project(loser_id) == ()
    assert len(fresh.list_namespace(BINDINGS)) == 1
    assert len(fresh.list_namespace(BINDING_INDEX)) == 1
    assert len(fresh.list_namespace(ASSIGN_RECEIPTS)) == 1
    assert winner.execution_authorized is False


def test_postgres_pool_revision_race_rolls_back_binding_and_receipt(isolated_scope):
    store = _ScopedStore(isolated_scope)
    fixture = make_fixture(store)
    ready, release = Event(), Event()

    class PausedStore(_ScopedStore):
        def replace_snapshots(self, changes):
            if any(ns == BINDINGS and old is None for ns, _, old, _ in changes):
                ready.set()
                assert release.wait(timeout=30)
            return super().replace_snapshots(changes)

    sid = store.get(ACCOUNT_NAMESPACE, fixture.account_ids[0])["session_ids"]["PUBLISH"]
    old = store.get(SESSION_NAMESPACE, sid)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(_assign, PausedStore(isolated_scope), fixture)
        try:
            assert ready.wait(timeout=30)
            assert store.compare_and_swap(
                SESSION_NAMESPACE, sid, old,
                {**old, "status": "REVOKED", "revision": old["revision"] + 1},
            )
        finally:
            release.set()
        with pytest.raises(AssignmentError):
            pending.result(timeout=30)
    fresh = _ScopedStore(isolated_scope)
    assert not fresh.list_namespace(BINDINGS)
    assert not fresh.list_namespace(BINDING_INDEX)
    assert not fresh.list_namespace(ASSIGN_RECEIPTS)
    assert fresh.get(SESSION_NAMESPACE, sid)["status"] == "REVOKED"


def test_postgres_sequential_claims_share_same_persisted_binding(isolated_scope):
    store = _ScopedStore(isolated_scope)
    fixture = make_fixture(store)
    binding = _assign(store, fixture)
    first = fixture.reserve(binding, index=0)
    fresh_store = _ScopedStore(isolated_scope)
    reopened = ProfileAssignments(fresh_store, fixture.applications)
    assert reopened.list_project(fixture.context.project_id) == (binding,)
    assert reopened.list_claims(fixture.context.project_id) == (first,)
    confirmed = reopened.close_action(
        binding.project_id, binding.id, generation=binding.generation,
        action_id=first.action_id, outcome="SIMULATED_CONFIRMED", now=NOW,
    )
    assert confirmed.status == "SIMULATED_CONFIRMED"
    second = reopened.reserve_action(
        binding.project_id, binding.id,
        generation=binding.generation, expected_binding_revision=binding.revision,
        action_id=uuid4(), candidate=fixture.candidates[1], slot_at=fixture.slots[1], now=NOW,
    )
    assert second.target_key != first.target_key
    assert second.generation == binding.generation
    assert second.binding_id == binding.id
    reopened.close_action(
        binding.project_id, binding.id, generation=binding.generation,
        action_id=second.action_id, outcome="SIMULATED_CONFIRMED", now=NOW,
    )
    last = ProfileAssignments(_ScopedStore(isolated_scope), fixture.applications)
    assert last.list_project(binding.project_id) == (binding,)
    claims = last.list_claims(binding.project_id)
    assert len(claims) == 2
    assert all(row.status == "SIMULATED_CONFIRMED" and not row.execution_authorized for row in claims)
    assert len(fresh_store.list_namespace(CLAIMS)) == 2


def test_postgres_native_binding_survives_duplicate_internal_identity(isolated_scope):
    store = _ScopedStore(isolated_scope)
    original = make_fixture(store, accounts=1)
    binding = _assign(store, original)
    # Explicitly simulate a corrupt import after first binding. Even if the
    # native index now points to a different internal ID, ownership is still
    # locked by the same real Telegram native key and cannot be duplicated.
    duplicate = make_fixture(store, native_ids=original.native_ids, accounts=1)
    assert duplicate.account_ids[0] != original.account_ids[0]
    with pytest.raises(AssignmentError):
        _assign(_ScopedStore(isolated_scope), duplicate)
    fresh = ProfileAssignments(_ScopedStore(isolated_scope), original.applications)
    assert fresh.list_project(binding.project_id) == (binding,)
    assert fresh.list_project(duplicate.context.project_id) == ()
    assert len(store.list_namespace(BINDINGS)) == 1
    assert len(store.list_namespace(BINDING_INDEX)) == 1
    assert len(store.list_namespace(ASSIGN_RECEIPTS)) == 1
