"""Read-only, count-only preview for one authorized project's legacy inventory.

No legacy source grants exist in these schemas. Only independently vetted P4
facts, keyed by an unambiguous native peer, can contribute to global overlap.
The caller must authorize the project before requesting this report.
"""

from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID

from app.community_catalog import CatalogError, CommunityCatalog, CommunityIdentity
from app.runtime_store import MemoryRuntimeStateStore, RuntimeStateStore
from app.telegram_audience_semantic_fit import AUDIENCE_FIT_CACHE_NAMESPACE
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
    TelegramCommunityRegistry,
)
from app.telegram_legacy_registry_bootstrap import _public_handle

# Draft #619 saved portraits by product. Its separate index lacks product_id
# and must never be scanned. A description or a semantic verdict is not a grant.
_DRAFT_PORTRAITS = "telegram_community_audience_catalog"


def _active(project: dict) -> bool:
    return (
        not project.get("deleted_at")
        and not project.get("archived_at")
        and project.get("status") not in ("ARCHIVED", "DELETED")
    )


def _product_id(store: RuntimeStateStore, project_id: UUID) -> str:
    namespace = "customer_acquisition_projects"
    if not isinstance(project_id, UUID):
        raise ValueError("PROJECT_NOT_FOUND")
    project = store.get(namespace, str(project_id))
    if not isinstance(project, dict) or project.get("id") != str(project_id) or not _active(project):
        raise ValueError("PROJECT_NOT_FOUND")
    try:
        product_id = str(UUID(str(project.get("product_id"))))
    except ValueError:
        raise ValueError("PROJECT_NOT_FOUND") from None
    # Legacy rows have product_id only. No project can claim a shared product.
    owners = store.list_namespace(namespace, match={"product_id": product_id})
    if [owner for owner in owners if _active(owner)] != [project]:
        raise ValueError("PROJECT_NOT_FOUND")
    return product_id


def _native(row: dict) -> dict:
    # Never assemble an identity from different observations. In particular,
    # the compatibility metadata may retain old fields absent from the snapshot.
    source = row.get("native_snapshot", row.get("metadata"))
    return source if isinstance(source, dict) else {}


def _valid_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _classify(row: dict) -> tuple[str, CommunityIdentity | None]:
    snapshot = _native(row)
    peer_id = snapshot.get("telegram_entity_id")
    if not _valid_id(peer_id):
        return "missing_or_invalid_id", None
    if snapshot.get("native_research_status") != "VERIFIED":
        return "unverified", None
    kind = snapshot.get("surface_kind", row.get("kind"))
    if kind not in ("CHANNEL", "GROUP") or row.get("kind", kind) != kind:
        return "invalid_kind_or_peer_type", None
    # main stores raw entity.id, not a signed/marked ID. Even GROUP can
    # correspond to either protocol type. Only a typed observation suffices.
    peer_type = snapshot.get("telegram_peer_type")
    if peer_type is None:
        return "verified_untyped", None
    try:
        return "verified_typed", CommunityIdentity(peer_id, kind, peer_type)
    except CatalogError:
        return "invalid_kind_or_peer_type", None


def _handle_alias(value: object) -> str | None:
    if isinstance(value, str) and value.casefold().startswith("handle:"):
        return _public_handle(value[7:])
    return None


def _handle_conflicts(
    rows: list[dict], aliases: list[dict], identities: list[CommunityIdentity | None]
) -> tuple[int, int, set[str]]:
    """Count conflicting public handle claims. Aliases cannot establish identity."""
    by_id = defaultdict(set)
    claims = defaultdict(set)
    for index, row in enumerate(rows):
        if isinstance(row.get("id"), str):
            by_id[row["id"]].add(index)
        if handle := _public_handle(_native(row).get("handle")):
            claims[handle].add(index)
        if isinstance(row.get("aliases"), list):
            for alias in row["aliases"]:
                if handle := _handle_alias(alias):
                    claims[handle].add(index)
    orphan_rows = 0
    for row in aliases:
        if handle := _handle_alias(row.get("alias")):
            target = row.get("registry_id")
            owners = by_id.get(target) if isinstance(target, str) else None
            if owners:
                claims[handle].update(owners)
            else:
                orphan_rows += 1

    conflicts = 0
    blocked = set()
    for owners in claims.values():
        # An unresolved row is a separate claim, never an implicit merge.
        keys = {identities[i].key if identities[i] else i for i in owners}
        if len(keys) > 1:
            conflicts += 1
            blocked.update(identities[i].key for i in owners if identities[i])
    return conflicts, orphan_rows, blocked


def _overlap(
    catalog: CommunityCatalog,
    peers: dict[str, CommunityIdentity],
    blocked: set[str],
    project_id: str,
    now: datetime,
) -> dict:
    """Partition distinct typed peers, measuring current catalog coverage only."""
    missing = local = empty = ready = 0
    fields = dict.fromkeys(("languages", "topics", "markets", "audiences"), 0)
    for key, peer in peers.items():
        if key in blocked:
            continue
        facts = catalog.get_facts(peer, project_id=project_id, purpose="REUSE", now=now)
        if not facts or facts.identity != peer:
            missing += 1
            continue
        grant = catalog.get_permission(facts.source_id, project_id=project_id, purpose="REUSE", now=now)
        if (
            not grant
            or grant.source_id != facts.source_id
            or grant.source_revision != facts.source_revision
            or grant.revision != facts.permission_revision
        ):
            missing += 1
        elif grant.scope != "GLOBAL":
            local += 1
        elif not any(getattr(facts.attributes, field) for field in fields):
            empty += 1
        else:
            ready += 1
            for field in fields:
                fields[field] += bool(getattr(facts.attributes, field))
    return {
        "conflicted_peers": len(blocked),
        "no_current_permitted_facts_peers": missing,
        "project_only_facts_peers": local,
        "empty_global_facts_peers": empty,
        "global_reuse_ready_peers": ready,
        "global_fact_field_peers": fields,
    }


def audit_legacy_coverage(store: RuntimeStateStore, *, project_id: UUID, now: datetime | None = None) -> dict:
    """Inventory saved rows, including rejections, superseded handles and duplicates."""
    product_id = _product_id(store, project_id)
    now = now or datetime.now(UTC)

    def scoped(namespace: str) -> list[dict]:
        return store.list_namespace(namespace, match={"product_id": product_id})

    rows = scoped(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE)
    # Hydrate all rows against the same product/audience revision pair.
    revisions = MemoryRuntimeStateStore()
    for namespace in ("product_intake", "icp_generation"):
        revision = store.get(namespace, product_id)
        if revision is not None:
            revisions.put(namespace, product_id, revision)
    registry = TelegramCommunityRegistry(revisions)
    fit = dict.fromkeys(("CONFIRMED", "REJECTED", "UNKNOWN"), 0)
    counts = dict.fromkeys(
        (
            "verified_typed",
            "verified_untyped",
            "missing_or_invalid_id",
            "unverified",
            "invalid_kind_or_peer_type",
        ),
        0,
    )
    peers = {}
    identities = []
    kind_conflicts = set()
    untyped_ids = set()
    for row in rows:
        try:
            decision = registry.hydrate_metadata(row)["audience_decision"]
        except (AttributeError, KeyError, TypeError, ValueError):
            decision = "UNKNOWN"  # Malformed historical metadata is never a confirmation.
        fit[decision] += 1
        reason, identity = _classify(row)
        counts[reason] += 1
        identities.append(identity)
        if reason == "verified_untyped":
            untyped_ids.add(_native(row)["telegram_entity_id"])
        if identity and peers.setdefault(identity.key, identity) != identity:
            kind_conflicts.add(identity.key)

    conflicts, orphans, blocked = _handle_conflicts(
        rows, scoped(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE), identities
    )
    semantic = scoped(AUDIENCE_FIT_CACHE_NAMESPACE)
    portraits = scoped(_DRAFT_PORTRAITS)
    return {
        "registry_rows": len(rows),
        "identity_rows": counts,
        "product_fit_counts": fit,
        "verified_unique_peers": len(peers),
        "duplicate_typed_rows": counts["verified_typed"] - len(peers),
        "repeated_untyped_id_rows": counts["verified_untyped"] - len(untyped_ids),
        "conflicting_kinds_peers": len(kind_conflicts),
        "conflicting_handles": conflicts,
        "orphan_handle_alias_rows": orphans,
        "semantic_cache_rows": len(semantic),
        "semantic_cache_numeric_id_rows": sum(_valid_id(r.get("telegram_entity_id")) for r in semantic),
        "draft_audience_rows": len(portraits),
        "draft_described_rows": sum(r.get("description_status") == "DESCRIBED" for r in portraits),
        **_overlap(CommunityCatalog(store), peers, blocked | kind_conflicts, str(project_id), now),
        "legacy_rows_auto_migrated": 0,
    }
