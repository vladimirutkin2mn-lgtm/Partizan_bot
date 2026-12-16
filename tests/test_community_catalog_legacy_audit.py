"""Synthetic snapshots only. This module has no production access."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.community_catalog import CommunityCatalog, CommunityIdentity, FactAttributes
from app.community_catalog_legacy_audit import audit_legacy_coverage
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_audience_semantic_fit import AUDIENCE_FIT_CACHE_NAMESPACE
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
    TelegramCommunityRegistry,
)

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_PROJECTS = "customer_acquisition_projects"
_DRAFT = "telegram_community_audience_catalog"


def _project(store):
    project, product = uuid4(), str(uuid4())
    store.put(_PROJECTS, str(project), {"id": str(project), "product_id": product})
    return project, product


def _row(store, product, key, peer_id, *, peer_type="CHANNEL", kind="GROUP", decision="UNKNOWN", **extra):
    snapshot = {
        "native_research_status": "VERIFIED",
        "surface_kind": kind,
        "telegram_entity_id": peer_id,
    }
    if peer_type is not None:
        snapshot["telegram_peer_type"] = peer_type
    store.put(
        TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
        key,
        {
            "id": key,
            "product_id": product,
            "kind": kind,
            "audience_fit": {"status": decision},
            "native_snapshot": snapshot,
            **extra,
        },
    )


def _facts(store, project, peer_id, *, scope="GLOBAL", attributes=None, peer_type="CHANNEL"):
    catalog = CommunityCatalog(store)
    source = f"synthetic_{peer_id}"
    catalog.set_permission(
        source,
        source_revision="v1",
        source_kind="SYNTHETIC",
        scope=scope,
        project_id=str(project) if scope == "PROJECT" else None,
        purposes=("STORE", "REUSE"),
        basis_id="test",
        expires_at=_NOW + timedelta(days=5),
        expected_revision=0,
        now=_NOW,
    )
    catalog.put_facts(
        CommunityIdentity(peer_id, "GROUP", peer_type),
        project_id=str(project),
        source_id=source,
        source_revision="v1",
        attributes=attributes or FactAttributes(languages=("en",), audiences=("developers",)),
        method="review",
        verified_at=_NOW,
        expires_at=_NOW + timedelta(days=2),
        expected_revision=0,
        now=_NOW,
    )
    return source


def test_saved_main_rows_and_draft_portraits_are_scoped_inventory_only():
    store = MemoryRuntimeStateStore()
    project, product = _project(store)
    _, other = _project(store)
    for owner in (product, other):
        TelegramCommunityRegistry(store).upsert(
            product_id=owner,
            canonical_key="telegram:42:community",
            title="synthetic title",
            kind="GROUP",
            url=None,
            metadata={
                "telegram_entity_id": 42,
                "surface_kind": "GROUP",
                "native_research_status": "VERIFIED",
                "community_fit_pass": True,
                "handle": "synthetic_handle",
                "source_checked_at": _NOW.isoformat(),
            },
        )
        store.put(
            AUDIENCE_FIT_CACHE_NAMESPACE,
            owner,
            {
                "product_id": owner,
                "telegram_entity_id": 42,
                "rationale": "synthetic text",
            },
        )
        store.put(
            _DRAFT,
            owner,
            {
                "product_id": owner,
                "description_status": "DESCRIBED",
                "audience": ["synthetic portrait"],
            },
        )
    _facts(store, project, 42)
    before = deepcopy(store._payloads)

    class ReadOnly:
        get = store.get

        def list_namespace(self, namespace, *, match):
            assert namespace in {
                _PROJECTS,
                TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
                TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
                AUDIENCE_FIT_CACHE_NAMESPACE,
                _DRAFT,
            }
            assert match == {"product_id": product}
            return store.list_namespace(namespace, match=match)

    result = audit_legacy_coverage(ReadOnly(), project_id=project, now=_NOW)
    assert store._payloads == before
    assert result["registry_rows"] == result["identity_rows"]["verified_untyped"] == 1
    assert result["semantic_cache_rows"] == result["semantic_cache_numeric_id_rows"] == 1
    assert result["draft_audience_rows"] == result["draft_described_rows"] == 1
    assert result["global_reuse_ready_peers"] == result["legacy_rows_auto_migrated"] == 0
    assert "synthetic" not in str(result) and product not in str(result) and str(project) not in str(result)
    for value in result.values():
        assert type(value) is int or all(type(count) is int for count in value.values())


def test_synthetic_overlap_counts_rejections_without_importing_decisions_or_grants():
    store = MemoryRuntimeStateStore()
    project, product = _project(store)
    _row(store, product, "a", 11, decision="REJECTED")
    _row(store, product, "b", 11)
    _row(
        store,
        product,
        "c",
        12,
        decision="CONFIRMED",
        metadata={"source_kind": "SYNTHETIC", "reuse_permitted": True, "languages": ["en"]},
    )
    _row(store, product, "d", 13)
    _row(store, product, "e", 14, peer_type=None)
    _row(store, product, "f", None)
    _row(
        store,
        product,
        "g",
        15,
        native_snapshot={
            "telegram_entity_id": 15,
            "telegram_peer_type": "CHANNEL",
            "native_research_status": "NOT_CHECKED",
        },
    )
    assert audit_legacy_coverage(store, project_id=project, now=_NOW)["global_reuse_ready_peers"] == 0
    source = _facts(store, project, 11)
    _facts(store, project, 13, scope="PROJECT")

    before = deepcopy(store._payloads)
    result = audit_legacy_coverage(store, project_id=project, now=_NOW)
    assert store._payloads == before
    assert result["registry_rows"] == 7
    assert result["identity_rows"] == {
        "verified_typed": 4,
        "verified_untyped": 1,
        "missing_or_invalid_id": 1,
        "unverified": 1,
        "invalid_kind_or_peer_type": 0,
    }
    assert result["product_fit_counts"] == {"CONFIRMED": 1, "REJECTED": 1, "UNKNOWN": 5}
    assert result["verified_unique_peers"] == 3
    assert result["duplicate_typed_rows"] == 1
    assert result["global_reuse_ready_peers"] == 1
    assert result["global_fact_field_peers"] == {"languages": 1, "audiences": 1, "topics": 0, "markets": 0}
    assert result["project_only_facts_peers"] == result["no_current_permitted_facts_peers"] == 1
    assert result["legacy_rows_auto_migrated"] == 0

    expired = audit_legacy_coverage(store, project_id=project, now=_NOW + timedelta(days=2))
    assert expired["no_current_permitted_facts_peers"] == 3
    assert expired["global_reuse_ready_peers"] == 0
    CommunityCatalog(store).revoke_permission(source, expected_revision=1, now=_NOW)
    assert audit_legacy_coverage(store, project_id=project, now=_NOW)["global_reuse_ready_peers"] == 0


def test_identity_namespace_duplicates_surface_changes_and_public_alias_conflicts():
    store = MemoryRuntimeStateStore()
    project, product = _project(store)
    _row(store, product, "a", 11, peer_type="CHAT")
    _row(store, product, "b", 11, aliases=["handle:old_name"])
    _row(store, product, "c", 12)
    _row(store, product, "d", 13)
    _row(store, product, "e", 13, kind="CHANNEL")
    _row(store, product, "f", 14, peer_type="CHAT", kind="CHANNEL")
    _row(store, product, "g", 15, peer_type=None, metadata={"telegram_peer_type": "CHANNEL"})
    _row(store, product, "h", 15, peer_type=None)
    for target, handle in (("c", "OLD_NAME"), ("missing", "unused_name")):
        store.put(
            TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
            target,
            {
                "product_id": product,
                "alias": f"handle:{handle}",
                "registry_id": target,
            },
        )
    _facts(store, project, 11, peer_type="CHAT")
    _facts(store, project, 12)
    _facts(store, project, 13)
    result = audit_legacy_coverage(store, project_id=project, now=_NOW)
    assert result["verified_unique_peers"] == 4
    assert result["identity_rows"]["invalid_kind_or_peer_type"] == 1
    assert result["identity_rows"]["verified_untyped"] == 2
    assert result["repeated_untyped_id_rows"] == 1
    assert result["conflicting_kinds_peers"] == result["duplicate_typed_rows"] == 1
    assert result["conflicting_handles"] == result["orphan_handle_alias_rows"] == 1
    assert result["conflicted_peers"] == 3
    assert result["global_reuse_ready_peers"] == 1
    assert "old_name" not in str(result).casefold()


def test_invalid_native_values_stale_fit_and_unusable_facts():
    store = MemoryRuntimeStateStore()
    project, product = _project(store)
    for i, value in enumerate((True, "1", 1.0, -1001, 2**63)):
        _row(store, product, str(i), value, decision="CONFIRMED")
    _row(store, product, "a", 1, decision="REJECTED")
    _row(store, product, "b", 2, metadata="malformed")
    store.put("product_intake", product, {"product": {"revision_id": "updated"}})
    _facts(store, project, 1, attributes=FactAttributes())
    other, _ = _project(store)
    _facts(store, other, 2, scope="PROJECT")
    result = audit_legacy_coverage(store, project_id=project, now=_NOW)
    assert result["identity_rows"]["missing_or_invalid_id"] == 5
    assert result["product_fit_counts"]["UNKNOWN"] == 7
    assert result["empty_global_facts_peers"] == result["no_current_permitted_facts_peers"] == 1
    assert result["global_reuse_ready_peers"] == result["project_only_facts_peers"] == 0


def test_ambiguous_product_deleted_or_missing_project_cannot_be_audited():
    store = MemoryRuntimeStateStore()
    project, product = _project(store)
    second = uuid4()
    with pytest.raises(ValueError, match="^PROJECT_NOT_FOUND$"):
        audit_legacy_coverage(store, project_id=second)
    shared = {"id": str(second), "product_id": product}
    store.put(_PROJECTS, str(second), shared)
    with pytest.raises(ValueError, match="^PROJECT_NOT_FOUND$"):
        audit_legacy_coverage(store, project_id=project)
    store.put(_PROJECTS, str(second), {**shared, "deleted_at": _NOW.isoformat()})
    with pytest.raises(ValueError, match="^PROJECT_NOT_FOUND$"):
        audit_legacy_coverage(store, project_id=second)
    assert audit_legacy_coverage(store, project_id=project)["registry_rows"] == 0
