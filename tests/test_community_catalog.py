from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from app.community_catalog import (
    CatalogConflict,
    CatalogError,
    CommunityCatalog,
    CommunityIdentity,
    FactAttributes,
    FitAssessment,
    FitContext,
)
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 12, 17, tzinfo=UTC)
DAY = timedelta(days=1)
IDENTITY = CommunityIdentity(12345, "GROUP", "CHANNEL")
ATTRIBUTES = FactAttributes(("ru", "en", "en"), ("technology",), ("AE",), ("professionals",))


def grant(catalog, *, source="source1", purposes=("STORE", "REUSE", "LLM"), **kwargs):
    params = dict(
        source_revision="v1", source_kind="SYNTHETIC", scope="GLOBAL", purposes=purposes,
        basis_id="basis1", expires_at=NOW + 10 * DAY, expected_revision=0, now=NOW,
    )
    return catalog.set_permission(source, **{**params, **kwargs})


def facts(catalog, *, identity=IDENTITY, source="source1", project="projectA", **kwargs):
    params = dict(
        project_id=project, source_id=source, source_revision="v1", attributes=ATTRIBUTES,
        method="fixture-v1", verified_at=NOW, expires_at=NOW + DAY, expected_revision=0, now=NOW,
    )
    return catalog.put_facts(identity, **{**params, **kwargs})


def context(fact, *, project="projectA", product="productA"):
    return FitContext(project, product, "a" * 64, "segment", "b" * 64, fact.identity, fact.revision)


@pytest.fixture()
def store():
    return MemoryRuntimeStateStore()


@pytest.fixture()
def catalog(store):
    return CommunityCatalog(store)


def test_verified_identity_namespace_not_surface_or_alias(catalog):
    grant(catalog)
    original = facts(catalog)
    # Same username/link cannot be provided as identity or carried to a new ID.
    assert catalog.get_facts(CommunityIdentity(54321, "GROUP", "CHANNEL"),
                             project_id="projectA", now=NOW) is None
    # Chat and channel numeric namespaces collide; supergroup uses protocol CHANNEL.
    chat = CommunityIdentity(12345, "GROUP", "CHAT")
    assert chat.key != IDENTITY.key
    assert catalog.get_facts(chat, project_id="projectA", now=NOW) is None
    # Surface alone is not canonical identity.
    assert catalog.get_facts(CommunityIdentity(12345, "CHANNEL", "CHANNEL"),
                             project_id="projectA", now=NOW) == original
    for peer_id in ("@somealias", "-10012345", -10012345, True, 0):
        with pytest.raises(CatalogError, match="unverified_identity"):
            CommunityIdentity(peer_id, "GROUP", "CHANNEL")
    with pytest.raises(CatalogError, match="unverified_identity"):
        CommunityIdentity(12345, "CHANNEL", "CHAT")


def test_no_permission_and_no_public_or_telegram_derived_bypass(catalog, store):
    with pytest.raises(CatalogError, match="permission_required"):
        facts(catalog)
    for source_kind in ("TELEGRAM_DERIVED", "PUBLIC"):
        with pytest.raises(CatalogError, match="source_not_supported"):
            grant(catalog, source_kind=source_kind)
    with pytest.raises(CatalogError, match="permission_required"):
        grant(catalog, purposes=("REUSE",))
    with pytest.raises(CatalogError, match="invalid_identifier"):
        grant(catalog, basis_id="https://example.com")
    assert not store._payloads


def test_categories_are_closed_and_safe_immutable(catalog):
    assert ATTRIBUTES.languages == ("en", "ru")
    for attribute, value in (
        ("topics", ["arbitrary message text"]),
        ("topics", ["https://secret.example"]),
        ("audiences", ["religion"]),
        ("audiences", ["person-name"]),
        ("markets", ["person-specific-location"]),
        ("languages", "ru"),
    ):
        with pytest.raises(CatalogError, match="invalid_categories"):
            FactAttributes(**{attribute: value})
    with pytest.raises(TypeError):
        FactAttributes(raw_text="text")
    grant(catalog)
    values = ["en"]
    attributes = FactAttributes(languages=values)
    saved = facts(catalog, attributes=attributes)
    values.append("ru")
    assert saved.languages == ("en",)
    assert catalog.get_facts(IDENTITY, project_id="projectB", now=NOW) == saved


def test_store_reuse_and_llm_are_distinct_permissions(catalog):
    grant(catalog, purposes=("STORE",))
    with pytest.raises(CatalogError, match="permission_required"):
        facts(catalog)
    grant(catalog, source="private", scope="PROJECT", project_id="projectA", purposes=("STORE",))
    private = facts(catalog, source="private")
    assert catalog.get_facts(IDENTITY, project_id="projectA", purpose="STORE", now=NOW) == private
    assert catalog.get_facts(IDENTITY, project_id="projectA", now=NOW) is None
    assert catalog.get_facts(IDENTITY, project_id="projectB", purpose="STORE", now=NOW) is None
    grant(catalog, source="neutral", purposes=("STORE", "REUSE"))
    public = facts(catalog, source="neutral")
    assert catalog.get_facts(IDENTITY, project_id="projectB", now=NOW) == public
    assert catalog.get_facts(IDENTITY, project_id="projectB", purpose="LLM", now=NOW) is None
    called = []
    assert catalog.get_or_evaluate(
        context(public), method="v1", evaluator=called.append, ttl=DAY, now=NOW,
    ) is None
    assert not called


def test_cache_exact_scope_and_revision_no_cross_product_rejection(catalog):
    grant(catalog)
    saved = facts(catalog)
    a = context(saved)
    calls = []

    def reject(neutral):
        calls.append(neutral)
        return FitAssessment("REJECTED", "nonmatching_segment")

    first = catalog.get_or_evaluate(a, method="v1", evaluator=reject, ttl=DAY, now=NOW)
    assert first and first.decision == "REJECTED"
    assert catalog.get_or_evaluate(a, method="v1", evaluator=reject, ttl=DAY, now=NOW) == first
    assert calls == [ATTRIBUTES]
    for changed in (replace(a, project_id="projectB"), replace(a, product_id="productB"),
                    replace(a, product_revision="changed"), replace(a, segment_id="different"),
                    replace(a, segment_revision="changed")):
        assert catalog.get_fit(changed, method="v1", now=NOW) is None
    assert catalog.get_fit(a, method="v2", now=NOW) is None
    b = context(saved, project="projectB", product="productB")
    confirmed = catalog.get_or_evaluate(
        b, method="v1", evaluator=lambda _: FitAssessment("CONFIRMED", "matching_segment"),
        ttl=DAY, now=NOW,
    )
    assert confirmed and confirmed.decision == "CONFIRMED"
    assert catalog.get_fit(a, method="v1", now=NOW) == first


def test_project_fact_permissions_and_no_cross_tenant_fallback(catalog):
    grant(catalog)
    global_fact = facts(catalog)
    grant(catalog, source="private", scope="PROJECT", project_id="projectA",
          purposes=("STORE", "REUSE"))
    own = facts(catalog, source="private")
    assert own.revision != global_fact.revision
    assert catalog.list_facts(project_id="projectA", now=NOW) == (own,)
    assert catalog.list_facts(project_id="projectB", now=NOW) == (global_fact,)
    # Newest own fact has no LLM permission, not silently replaced with old global.
    assert catalog.list_facts(project_id="projectA", purpose="LLM", now=NOW) == ()
    assert catalog.list_facts(project_id="projectB", purpose="LLM", now=NOW) == (global_fact,)
    assert catalog.get_fit(context(global_fact), method="v1", now=NOW) is None
    with pytest.raises(CatalogError, match="permission_required"):
        facts(catalog, source="private", project="projectB")


def test_manual_decision_precedence_across_methods(catalog):
    grant(catalog)
    ctx = context(facts(catalog))
    initial = catalog.get_or_evaluate(
        ctx, method="v1", evaluator=lambda _: FitAssessment("CONFIRMED", "matching_segment"),
        ttl=DAY, now=NOW,
    )
    manual = catalog.record_fit(
        ctx, method="review-v1", assessment=FitAssessment("REJECTED", "manual_review"),
        manual=True, ttl=timedelta(hours=1), expected_revision=0, now=NOW,
    )
    assert initial and initial.revision < manual.revision
    assert catalog.get_fit(ctx, method="v1", now=NOW) == manual
    assert catalog.get_fit(ctx, method="v2", now=NOW) == manual
    called = []
    assert catalog.get_or_evaluate(ctx, method="v3", evaluator=called.append, ttl=DAY, now=NOW) == manual
    assert not called
    with pytest.raises(CatalogConflict, match="manual_fit_precedence"):
        catalog.record_fit(
            ctx, method="v4", assessment=FitAssessment("CONFIRMED", "matching_segment"),
            manual=False, ttl=DAY, expected_revision=0, now=NOW,
        )
    with pytest.raises(CatalogConflict, match="fit_revision_conflict"):
        catalog.record_fit(
            ctx, method="review-v2", assessment=FitAssessment("UNKNOWN", "manual_review"),
            manual=True, ttl=DAY, expected_revision=0, now=NOW,
        )
    # Expired manual does not revive earlier contrary automated result.
    assert catalog.get_fit(ctx, method="v1", now=NOW + timedelta(hours=1)) is None


def test_source_change_revoke_regrant_and_fact_versions(catalog, store):
    grant(catalog)
    saved = facts(catalog)
    ctx = context(saved)
    catalog.record_fit(
        ctx, method="manual", assessment=FitAssessment("CONFIRMED", "manual_review"),
        manual=True, ttl=DAY, expected_revision=0, now=NOW,
    )
    revoked = catalog.revoke_permission("source1", expected_revision=1, now=NOW)
    assert revoked.revoked
    assert catalog.get_permission("source1", project_id="projectA", now=NOW) is None
    assert catalog.get_facts(IDENTITY, project_id="projectA", now=NOW) is None
    assert catalog.get_fit(ctx, method="v1", now=NOW) is None
    grant(catalog, source_revision="v2", expected_revision=2)
    assert catalog.get_facts(IDENTITY, project_id="projectA", now=NOW) is None
    assert catalog.get_fit(ctx, method="v1", now=NOW) is None
    with pytest.raises(CatalogConflict, match="source_revision_conflict"):
        facts(catalog, expected_revision=saved.revision)
    new = facts(catalog, source_revision="v2", expected_revision=saved.revision)
    assert new.revision != saved.revision
    assert catalog.get_fit(context(new), method="v1", now=NOW) is None
    assert catalog.get_facts(IDENTITY, project_id="projectA", now=NOW) == new
    assert len(store.list_namespace("community_catalog_fact_history_v1")) == 2
    assert len(store.list_namespace("community_catalog_permission_history_v1")) == 3


def test_expiry_and_unknown_cached_then_selective_reevaluation(catalog):
    grant(catalog, expires_at=NOW + DAY)
    saved = facts(catalog)
    ctx = context(saved)
    calls = []

    def evaluate(attributes):
        calls.append(attributes)
        return FitAssessment("UNKNOWN", "insufficient_data")

    hour = timedelta(hours=1)
    unknown = catalog.get_or_evaluate(ctx, method="v1", evaluator=evaluate, ttl=hour, now=NOW)
    assert unknown and unknown.decision == "UNKNOWN"
    assert catalog.get_or_evaluate(ctx, method="v1", evaluator=evaluate, ttl=hour, now=NOW) == unknown
    refreshed = catalog.get_or_evaluate(ctx, method="v1", evaluator=evaluate, ttl=hour, now=NOW + hour)
    assert refreshed and refreshed.revision > unknown.revision
    assert len(calls) == 2
    assert catalog.get_or_evaluate(ctx, method="v1", evaluator=evaluate, ttl=hour, now=NOW + DAY) is None
    assert catalog.get_permission("source1", project_id="projectA", now=NOW + DAY) is None
    assert len(calls) == 2


def test_revoked_during_callback_does_not_persist_assessment(catalog, store):
    grant(catalog)
    ctx = context(facts(catalog))

    def evaluate(_):
        catalog.revoke_permission("source1", expected_revision=1, now=NOW)
        return FitAssessment("CONFIRMED", "matching_segment")

    assert catalog.get_or_evaluate(ctx, method="v1", evaluator=evaluate, ttl=DAY, now=NOW) is None
    assert catalog.get_fit(ctx, method="v1", now=NOW) is None
    assert not store.list_namespace("community_catalog_fit_history_v1")


def test_fact_cas_rejects_stale_revision_and_preserves_history(catalog, store):
    grant(catalog)
    saved = facts(catalog)
    with pytest.raises(CatalogConflict, match="fact_revision_conflict"):
        facts(catalog)
    updated = facts(
        catalog, expected_revision=saved.revision, attributes=FactAttributes(topics=("business",)),
    )
    assert updated.revision == saved.revision + 1
    assert catalog.get_facts(IDENTITY, project_id="projectA", now=NOW) == updated
    assert len(store.list_namespace("community_catalog_fact_history_v1")) == 2
    with pytest.raises(CatalogConflict, match="permission_revision_conflict"):
        grant(catalog)


def test_simultaneous_cached_evaluations_are_reserved(catalog):
    grant(catalog)
    ctx = context(facts(catalog))
    started, release = Event(), Event()
    calls = []

    def evaluate(neutral):
        calls.append(neutral)
        started.set()
        assert release.wait(3)
        return FitAssessment("CONFIRMED", "matching_segment")

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            catalog.get_or_evaluate, ctx, method="v1", evaluator=evaluate, ttl=DAY, now=NOW,
        )
        assert started.wait(3)
        try:
            second = executor.submit(
                catalog.get_or_evaluate, ctx, method="v1", evaluator=evaluate, ttl=DAY, now=NOW,
            )
            assert second.result(timeout=3) is None
        finally:
            release.set()
        result = first.result(timeout=3)
    assert result is not None
    assert catalog.get_or_evaluate(ctx, method="v1", evaluator=evaluate, ttl=DAY, now=NOW) == result
    assert calls == [ATTRIBUTES]


def test_failed_callback_clears_reservation_no_raw_error_storage(catalog, store):
    grant(catalog)
    ctx = context(facts(catalog))

    def fail(_):
        raise RuntimeError("private content")

    with pytest.raises(CatalogError, match="evaluation_failed"):
        catalog.get_or_evaluate(ctx, method="v1", evaluator=fail, ttl=DAY, now=NOW)
    assert not store.list_namespace("community_catalog_evaluating_v1")
    assert not store.list_namespace("community_catalog_fit_history_v1")
    assert "private content" not in repr(store._payloads)


def test_concurrent_fact_writers_have_one_cas_winner():
    class PausedStore(MemoryRuntimeStateStore):
        def __init__(self):
            super().__init__()
            from threading import Barrier
            self.barrier = Barrier(2)

        def replace_snapshots(self, changes):
            if any(ns == "community_catalog_fact_heads_v1" for ns, _, _, _ in changes):
                self.barrier.wait(timeout=3)
            return super().replace_snapshots(changes)

    store = PausedStore()
    catalog = CommunityCatalog(store)
    grant(catalog)

    def attempt(topic):
        try:
            return facts(catalog, attributes=FactAttributes(topics=(topic,)))
        except CatalogConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(attempt, ("business", "education"))
    winner = first or second
    assert winner and (first is None) != (second is None)
    assert catalog.get_facts(IDENTITY, project_id="projectA", now=NOW) == winner
    assert len(store.list_namespace("community_catalog_fact_history_v1")) == 1


def test_revocation_racing_fact_write_rolls_back_all_rows():
    class PausedStore(MemoryRuntimeStateStore):
        ready, release = Event(), Event()

        def replace_snapshots(self, changes):
            if any(ns == "community_catalog_fact_heads_v1" for ns, _, _, _ in changes):
                self.ready.set()
                assert self.release.wait(3)
            return super().replace_snapshots(changes)

    store = PausedStore()
    catalog = CommunityCatalog(store)
    grant(catalog)

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(facts, catalog)
        assert store.ready.wait(3)
        try:
            catalog.revoke_permission("source1", expected_revision=1, now=NOW)
        finally:
            store.release.set()
        with pytest.raises(CatalogConflict, match="fact_revision_conflict"):
            result.result(timeout=3)
    assert not store.list_namespace("community_catalog_fact_history_v1")
    assert not store.list_namespace("community_catalog_fact_heads_v1")
    assert not store.list_namespace("community_catalog_fact_counters_v1")


def test_new_project_fact_racing_fit_write_rejects_superseded_assessment():
    class PausedStore(MemoryRuntimeStateStore):
        ready, release = Event(), Event()

        def replace_snapshots(self, changes):
            if any(ns == "community_catalog_fit_history_v1" for ns, _, _, _ in changes):
                self.ready.set()
                assert self.release.wait(3)
            return super().replace_snapshots(changes)

    store = PausedStore()
    catalog = CommunityCatalog(store)
    grant(catalog)
    ctx = context(facts(catalog))
    grant(catalog, source="private", scope="PROJECT", project_id="projectA")

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(
            catalog.record_fit, ctx, method="v1", assessment=FitAssessment("CONFIRMED", "matching_segment"),
            manual=False, ttl=DAY, expected_revision=0, now=NOW,
        )
        assert store.ready.wait(3)
        try:
            own = facts(catalog, source="private")
        finally:
            store.release.set()
        with pytest.raises(CatalogConflict, match="fit_revision_conflict"):
            result.result(timeout=3)
    assert catalog.get_facts(IDENTITY, project_id="projectA", now=NOW) == own
    assert catalog.get_fit(ctx, method="v1", now=NOW) is None
    assert not store.list_namespace("community_catalog_fit_history_v1")


def test_permission_scope_reassignment_does_not_adopt_old_facts(catalog):
    grant(catalog, source="private", scope="PROJECT", project_id="projectA")
    own = facts(catalog, source="private")
    ctx = context(own)
    catalog.record_fit(
        ctx, method="review", assessment=FitAssessment("CONFIRMED", "manual_review"),
        manual=True, ttl=DAY, expected_revision=0, now=NOW,
    )
    grant(catalog, source="private", scope="PROJECT", project_id="projectB", expected_revision=1)
    assert catalog.list_facts(project_id="projectA", now=NOW) == ()
    assert catalog.list_facts(project_id="projectB", now=NOW) == ()
    assert catalog.get_fit(ctx, method="review", now=NOW) is None
    fresh = facts(catalog, source="private", project="projectB")
    assert fresh.revision > own.revision
    assert catalog.get_fit(context(fresh, project="projectB"), method="review", now=NOW) is None
