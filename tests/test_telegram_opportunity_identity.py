"""Native community deduplication preserves ICP matches and historical IDs."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.audience_intelligence_service import InMemoryAudienceIntelligenceService
from app.distribution_schemas import AudienceDistributionMapView, DistributionOpportunityView
from app.distribution_types import DistributionPlatform, OpportunityKind
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_opportunity_identity import coalesce_communities
from app.telegram_saved_target_bridge import sync_verified_telegram_opportunity


def row(*, entity=42, icp=None, key=None, id=None, metadata=None):
    return DistributionOpportunityView(
        id=id or uuid4(),
        icp_id=icp or uuid4(),
        platform=DistributionPlatform.TELEGRAM,
        kind=OpportunityKind.CHANNEL,
        canonical_key=key or f"telegram:{entity}:community",
        title="Native community",
        url="https://t.me/example",
        relevance_score=80,
        metadata={
            "handle": "example",
            "telegram_entity_id": entity,
            "native_research_status": "VERIFIED",
            "action_target_url": "https://t.me/example/1",
            **(metadata or {}),
        },
        evidence=[{"url": f"https://t.me/example/{entity}", "title": "Source"}],
    )


def seed(store, rows, product=None):
    product = product or uuid4()
    store.put(
        "audience_distribution_map",
        str(product),
        AudienceDistributionMapView(
            product_id=product,
            top_icp_count=2,
            opportunity_count=len(rows),
            opportunities=rows,
        ).model_dump(mode="json"),
    )
    return product


def test_one_card_retains_both_icps_and_historical_ids_without_changing_actions():
    store = MemoryRuntimeStateStore()
    a, b = row(id=UUID(int=1)), row(id=UUID(int=2))
    product = seed(store, [a, b])
    original = b.model_dump(mode="json")
    store.put("distribution_action", "old", {"opportunity_id": str(b.id), "content_text": "Human edit"})
    store.put("distribution_play_generation", "old", {"opportunity_id": str(b.id)})
    store.put("distribution_experiment", "old", {"opportunity_id": str(b.id), "status": "DRAFT"})
    before = {
        ns: deepcopy(store.list_namespace(ns))
        for ns in (
            "distribution_action",
            "distribution_play_generation",
            "distribution_experiment",
        )
    }
    service = InMemoryAudienceIntelligenceService(store)
    mapping = service.reconcile_telegram_communities(product)
    assert len(mapping.opportunities) == mapping.opportunity_count == 1
    canonical = mapping.opportunities[0]
    assert set(canonical.metadata["matched_icp_ids"]) == {str(a.icp_id), str(b.icp_id)}
    alias = a if a.id != canonical.id else b
    assert service.find_opportunity(alias.id).model_dump(mode="json") == alias.model_dump(mode="json")
    assert service.reconcile_telegram_communities(product).opportunities[0].id == canonical.id
    for ns, rows in before.items():
        assert store.list_namespace(ns) == rows
    other = seed(store, [row(), row()])
    other_before = deepcopy(store.get("audience_distribution_map", str(other)))
    service.reconcile_telegram_communities(product)
    assert store.get("audience_distribution_map", str(other)) == other_before
    assert original == b.model_dump(mode="json")


def test_existing_canonical_id_stays_stable_when_lower_uuid_arrives():
    a = row(id=UUID(int=20))
    b = row(id=UUID(int=30))
    result, _ = coalesce_communities([a, b])
    c = row(id=UUID(int=1))
    again, _ = coalesce_communities([c, *result])
    assert len(again) == 1 and again[0].id == a.id
    assert set(again[0].metadata["matched_icp_ids"]) == {str(a.icp_id), str(b.icp_id), str(c.icp_id)}


@pytest.mark.parametrize(
    "change",
    [
        {"metadata": {"native_research_status": "UNVERIFIED"}},
        {"key": "telegram:42:post:2"},
        {"entity": 43},
        {"metadata": {"telegram_entity_id": 99}},
        {"metadata": {"opportunity_scope": "POST"}},
    ],
)
def test_similar_handle_does_not_merge_different_or_unverified_surface(change):
    a, b = row(), row(**change)
    rows, aliases = coalesce_communities([a, b])
    assert len(rows) == 2 and aliases == []


def test_native_refresh_repairs_duplicate_map_but_keeps_alias_snapshot():
    store = MemoryRuntimeStateStore()
    a, b = row(), row()
    product = seed(store, [a, b])
    now = datetime.now(UTC)
    candidate = SimpleNamespace(
        kind=OpportunityKind.CHANNEL,
        title="Native",
        url="https://t.me/example",
        metadata={
            "handle": "example",
            "telegram_entity_id": 42,
            "native_research_status": "VERIFIED",
            "registry_refresh_attempted": True,
            "registry_refresh_status": "VERIFIED",
            "community_fit_pass": True,
            "source_checked_at": now.isoformat(),
            "surface_capabilities": {"comment": "AVAILABLE"},
            "action_target_mode": "CHANNEL_COMMENT",
            "action_target_specific": True,
            "action_target_url": "https://t.me/example/2",
            "recent_context": [
                {
                    "message_id": 2,
                    "text": "A new native community post",
                    "url": "https://t.me/example/2",
                    "published_at": (now - timedelta(minutes=5)).isoformat(),
                }
            ],
        },
    )
    report = sync_verified_telegram_opportunity(store, product, candidate, now=now)
    assert report["status"] == "SAVED_TARGET_SYNCED"
    service = InMemoryAudienceIntelligenceService(store)
    canonical = service.get(product).opportunities[0]
    assert canonical.metadata["action_target_url"] == "https://t.me/example/2"
    assert len(canonical.metadata["matched_icp_ids"]) == 2
    alias = next(r for r in [a, b] if r.id != canonical.id)
    assert service.find_opportunity(alias.id).metadata["action_target_url"] == "https://t.me/example/1"


def test_cas_retry_preserves_concurrent_map_change():
    class RacingStore(MemoryRuntimeStateStore):
        attempted = False

        def compare_and_swap(self, namespace, key, expected, replacement):
            if namespace == "audience_distribution_map" and not self.attempted:
                self.attempted = True
                concurrent = deepcopy(expected)
                concurrent["diagnostics"]["concurrent_marker"] = "keep"
                self.put(namespace, key, concurrent)
                return False
            return super().compare_and_swap(namespace, key, expected, replacement)

    store = RacingStore()
    product = seed(store, [row(), row()])
    result = InMemoryAudienceIntelligenceService(store).reconcile_telegram_communities(product)
    assert result.opportunity_count == 1 and result.diagnostics["concurrent_marker"] == "keep"


def test_failed_cas_does_not_commit_a_smaller_map():
    class BusyStore(MemoryRuntimeStateStore):
        def compare_and_swap(self, *args):
            return False

    store = BusyStore()
    product = seed(store, [row(), row()])
    before = deepcopy(store.get("audience_distribution_map", str(product)))
    with pytest.raises(RuntimeError, match="RECONCILIATION_CONFLICT"):
        InMemoryAudienceIntelligenceService(store).reconcile_telegram_communities(product)
    assert store.get("audience_distribution_map", str(product)) == before


def test_reconcile_can_limit_changes_to_one_native_community():
    store = MemoryRuntimeStateStore()
    a, b, c, d = row(), row(), row(entity=99), row(entity=99)
    product = seed(store, [a, b, c, d])
    service = InMemoryAudienceIntelligenceService(store)
    result = service.reconcile_telegram_communities(product, entity_id=42)
    assert result.opportunity_count == 3
    assert {r.id for r in result.opportunities if r.metadata["telegram_entity_id"] == 99} == {c.id, d.id}


def test_confirmed_entity_sync_does_not_retarget_a_concrete_post_surface():
    store = MemoryRuntimeStateStore()
    community = row(metadata={"handle": "old_name"})
    post = row(key="telegram:42:post:77", metadata={"opportunity_scope": "POST"})
    product = seed(store, [community, post])
    now = datetime.now(UTC)
    candidate = SimpleNamespace(
        kind=OpportunityKind.CHANNEL,
        title="Renamed",
        url="https://t.me/new_name",
        metadata={
            "handle": "new_name",
            "telegram_entity_id": 42,
            "native_research_status": "VERIFIED",
            "registry_refresh_attempted": True,
            "registry_refresh_status": "VERIFIED",
            "community_fit_pass": True,
            "source_checked_at": now.isoformat(),
            "surface_capabilities": {"comment": "AVAILABLE"},
            "action_target_mode": "CHANNEL_COMMENT",
            "action_target_specific": True,
            "action_target_url": "https://t.me/new_name/2",
            "recent_context": [
                {
                    "message_id": 2,
                    "text": "A new native community post",
                    "url": "https://t.me/new_name/2",
                    "published_at": (now - timedelta(minutes=1)).isoformat(),
                }
            ],
        },
    )
    result = sync_verified_telegram_opportunity(store, product, candidate, now=now)
    assert result["status"] == "SAVED_TARGET_SYNCED"
    assert result["opportunity_id"] == str(community.id)
    rows = InMemoryAudienceIntelligenceService(store).get(product).opportunities
    assert next(o for o in rows if o.id == post.id).model_dump(mode="json") == post.model_dump(mode="json")


def test_single_card_gets_stable_identity_before_another_icp_arrives():
    store = MemoryRuntimeStateStore()
    current = row(id=UUID(int=20))
    product = seed(store, [current])
    service = InMemoryAudienceIntelligenceService(store)
    persisted = service.reconcile_telegram_communities(product).opportunities[0]
    newcomer = row(id=UUID(int=1))
    mapping = service.get(product).model_copy(
        update={"opportunities": [newcomer, persisted], "opportunity_count": 2}
    )
    store.put("audience_distribution_map", str(product), mapping.model_dump(mode="json"))
    result = service.reconcile_telegram_communities(product)
    assert result.opportunities[0].id == current.id
    assert len(result.opportunities[0].metadata["matched_icp_ids"]) == 2
