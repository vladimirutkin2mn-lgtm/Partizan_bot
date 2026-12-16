"""PostgreSQL integration checks for CI's isolated, migrated database."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event, Lock
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from app.community_catalog import (
    CatalogConflict,
    CommunityCatalog,
    CommunityIdentity,
    FactAttributes,
    FitAssessment,
    FitContext,
)
from app.config import get_settings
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

NOW = datetime(2026, 12, 17, tzinfo=UTC)
DAY = timedelta(days=1)
PEER = CommunityIdentity(123, "GROUP", "CHANNEL")


class _TestScope:
    """Private UUID namespace prefix shared by fresh store instances."""

    def __init__(self):
        self.prefix = f"{uuid4().hex}:"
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
    scope = _TestScope()
    try:
        yield scope
    finally:
        scope.cleanup()


def _grant(catalog, *, expected_revision=0, source_revision="v1", purposes=("STORE", "REUSE", "LLM")):
    return catalog.set_permission(
        "source", source_revision=source_revision, source_kind="SYNTHETIC",
        scope="GLOBAL", purposes=purposes, basis_id="ci-fixture",
        expires_at=NOW + DAY, expected_revision=expected_revision, now=NOW,
    )


def _facts(catalog, *, source_revision="v1", topic="business"):
    return catalog.put_facts(
        PEER, project_id="project-a", source_id="source", source_revision=source_revision,
        attributes=FactAttributes(topics=(topic,), languages=("en",)), method="v1",
        verified_at=NOW, expires_at=NOW + DAY, expected_revision=0, now=NOW,
    )


def test_persisted_facts_and_fit_remain_scoped_after_reopen(isolated_scope):
    initial = CommunityCatalog(_ScopedStore(isolated_scope))
    _grant(initial)
    facts = _facts(initial)
    ctx = FitContext("project-a", "product-a", "product-rev", "segment", "segment-rev", PEER, facts.revision)
    fit = initial.record_fit(
        ctx, method="v1", assessment=FitAssessment("REJECTED", "nonmatching_segment"),
        manual=False, ttl=DAY, expected_revision=0, now=NOW,
    )
    fresh = CommunityCatalog(_ScopedStore(isolated_scope))
    assert fresh.list_facts(project_id="project-b", now=NOW) == (facts,)
    assert fresh.get_fit(ctx, method="v1", now=NOW) == fit
    b_ctx = FitContext(
        "project-b", "product-a", "product-rev", "segment", "segment-rev", PEER, facts.revision,
    )
    assert fresh.get_fit(b_ctx, method="v1", now=NOW) is None
    fresh.revoke_permission("source", expected_revision=1, now=NOW)
    assert initial.get_facts(PEER, project_id="project-a", now=NOW) is None
    assert initial.get_fit(ctx, method="v1", now=NOW) is None
    # No stale derivative is resurrected by an explicit new source grant.
    _grant(fresh, expected_revision=2, source_revision="v2")
    assert initial.get_fit(ctx, method="v1", now=NOW) is None


def test_postgres_revocation_races_fact_cas_and_rolls_back_derived_rows(isolated_scope):
    ready, release = Event(), Event()

    class PausedFactStore(_ScopedStore):
        def replace_snapshots(self, changes):
            if any(ns == "community_catalog_fact_heads_v1" for ns, _, _, _ in changes):
                ready.set()
                assert release.wait(10)
            return super().replace_snapshots(changes)

    writer = CommunityCatalog(PausedFactStore(isolated_scope))
    observer_store = _ScopedStore(isolated_scope)
    observer = CommunityCatalog(observer_store)
    _grant(writer)

    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(_facts, writer)
        try:
            assert ready.wait(10)
            _grant(observer, expected_revision=1, source_revision="v2", purposes=("STORE", "REUSE"))
        finally:
            release.set()
        with pytest.raises(CatalogConflict, match="fact_revision_conflict"):
            pending.result(timeout=10)
    assert not observer_store.list_namespace("community_catalog_fact_heads_v1")
    assert not observer_store.list_namespace("community_catalog_fact_history_v1")
    assert not observer_store.list_namespace("community_catalog_fact_counters_v1")
    permitted = _facts(observer, source_revision="v2")
    assert permitted.revision == 1
    assert observer.get_facts(PEER, project_id="project-a", now=NOW) == permitted
    assert observer.get_facts(PEER, project_id="project-a", purpose="LLM", now=NOW) is None


def test_postgres_concurrent_fact_writes_have_one_winner(isolated_scope):
    barrier = Barrier(2)

    class ConcurrentStore(_ScopedStore):
        def replace_snapshots(self, changes):
            if any(ns == "community_catalog_fact_heads_v1" for ns, _, _, _ in changes):
                barrier.wait(timeout=10)
            return super().replace_snapshots(changes)

    _grant(CommunityCatalog(_ScopedStore(isolated_scope)))

    def write(topic):
        try:
            return _facts(CommunityCatalog(ConcurrentStore(isolated_scope)), topic=topic)
        except CatalogConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(write, ("business", "education"))
    winner = first or second
    assert winner is not None and (first is None) != (second is None)
    store = _ScopedStore(isolated_scope)
    catalog = CommunityCatalog(store)
    assert catalog.get_facts(PEER, project_id="project-a", now=NOW) == winner
    assert len(store.list_namespace("community_catalog_fact_history_v1")) == 1
