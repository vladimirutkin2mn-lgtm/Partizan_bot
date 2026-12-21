"""Exercise the scheduled publisher check against native snapshots and old live cards."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.audience_intelligence_service import InMemoryAudienceIntelligenceService
from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService, _RefreshPreflight
from app.customer_live_opportunities import CustomerLiveOpportunityService, CustomerLiveOpportunityUpsert
from app.distribution_schemas import AudienceDistributionMapView, DistributionOpportunityView
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService
from app.telegram_participation_target import latest_linked_comment_target

CHANNEL = "https://t.me/book_group"


class Publisher:
    latest = None

    def __init__(self):
        self.read = []

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return SimpleNamespace(id=71)

    async def get_entity(self, handle):
        assert handle == "@book_group"
        return SimpleNamespace(id=400)

    async def get_messages(self, entity, *, limit):
        self.read.append((entity.id, limit))
        if not self.latest:
            return []
        return [SimpleNamespace(id=self.latest, replies=SimpleNamespace(comments=True, channel_id=900))]


@pytest.fixture
def scenario(monkeypatch):
    store, project, product = MemoryRuntimeStateStore(), uuid4(), uuid4()
    store.put("customer_acquisition_projects", str(project), {"id": str(project), "product_id": str(product)})
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 71})
    registry = TelegramCommunityRegistry(store)
    restrictions = TelegramCommunityRestrictionMemory(store)
    client = Publisher()
    access = TelegramOpportunityPreflightService(
        session_provider=lambda _: "test", client_factory=lambda _: client, restriction_memory=restrictions,
        access_checker=AsyncMock(return_value=SimpleNamespace(status="READY", linked_chat_id=900)),
    )
    runner = AutonomousOpportunityRefreshService(
        store=store, telegram_preflight_service=access, audience_service=SimpleNamespace(),
    )
    live = CustomerLiveOpportunityService(store)
    monkeypatch.setattr("app.autonomous_opportunity_refresh.customer_live_opportunity_service", live)

    def save(number, *, age=timedelta(0), published=None):
        checked = datetime.now(UTC) - age
        url = f"{CHANNEL}/{number}" if number else None
        metadata = {
            "handle": "book_group", "telegram_entity_id": 400, "audience_decision": "CONFIRMED",
            "community_fit_pass": True, "native_research_status": "VERIFIED",
            "source_checked_at": checked.isoformat(), "surface_kind": "CHANNEL",
            "action_target_mode": "CHANNEL_COMMENT" if url else None,
            "action_target_url": url, "action_target_specific": bool(url),
            "surface_capabilities": {"comment": "AVAILABLE" if url else "UNAVAILABLE"},
            "recent_context": [{"url": url, "message_id": number, "published_at": published}] if url else [],
        }
        registry.upsert(
            product_id=product, canonical_key="telegram:400:community", title="Book club",
            url=CHANNEL, kind="CHANNEL", metadata=metadata,
        )
        return DistributionOpportunityView(
            id=uuid4(), icp_id=uuid4(), platform="TELEGRAM", kind="CHANNEL", title="Book club",
            url=CHANNEL, canonical_key="telegram:400:community", metadata=metadata,
        )

    async def check(opportunity):
        # An adaptive pass can recreate an ACTIVE card for a historical URL.
        live.upsert(project, CustomerLiveOpportunityUpsert(
            platform="TELEGRAM", kind="COMMENT", title="Book club",
            url=opportunity.metadata["action_target_url"],
            rationale="Saved opportunity", recommended_action="Review",
        ))
        mapping = AudienceDistributionMapView(
            product_id=product, top_icp_count=1, opportunity_count=1, opportunities=[opportunity],
        )
        scope = _RefreshPreflight()
        result = await runner._check_round(project, SimpleNamespace(), mapping, scope)
        return scope, result.opportunities[0].metadata

    return SimpleNamespace(
        runner=runner, client=client, save=save, check=check,
        project=project, store=store, restrictions=restrictions,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["expired", "removed", "superseded", "fresh_read_old_post"])
async def test_old_post_never_reappears_from_either_live_card_or_discovery_map(scenario, case):
    old = scenario.save(41, age=timedelta(days=20 if case == "expired" else 1))
    if case == "fresh_read_old_post":
        old = scenario.save(41, published="2023-06-15T00:00:00Z")
    elif case != "expired":
        scenario.save(None if case == "removed" else 42)
    scope, metadata = await scenario.check(old)
    assert not scope.checked and not scenario.client.read
    assert metadata["surface_capabilities"]["comment"] == "UNAVAILABLE"
    assert metadata["publisher_comment_preflight"]["reason"] == "CHANNEL_POST_NEEDS_REFRESH"


@pytest.mark.asyncio
@pytest.mark.parametrize("latest,reason", [(None, "TARGET_NOT_FOUND"), (42, "TARGET_NO_LONGER_LATEST")])
async def test_missing_post_waits_for_new_source_without_banning_community(scenario, latest, reason):
    old = scenario.save(41)
    scenario.client.latest = latest
    first, metadata = await scenario.check(old)
    assert len(first.checked) == 1
    assert metadata["publisher_comment_preflight"]["reason"] == reason
    assert not scenario.restrictions.get(scenario.project, "book_group")
    pending, _ = await scenario.check(old)
    assert not pending.checked and scenario.client.read == [(400, 1)]
    scenario.client.latest = 42
    refreshed, metadata = await scenario.check(scenario.save(42))
    assert len(refreshed.current) == 1
    assert metadata["publisher_comment_preflight"]["status"] == "READY"
    assert scenario.client.read == [(400, 1), (400, 1)]


def test_adaptive_pass_with_empty_native_target_cannot_resurrect_old_url(scenario):
    old = scenario.save(41)
    old.metadata["publisher_comment_preflight"] = {"status": "READY"}
    new = scenario.save(None).model_copy(update={"icp_id": old.icp_id})
    service = InMemoryAudienceIntelligenceService(scenario.store)
    [merged] = service._merge_opportunities([old], [new])
    assert not merged.metadata.get("action_target_url")
    assert not merged.metadata.get("recent_context")
    assert not merged.metadata.get("publisher_comment_preflight")
    assert merged.metadata["audience_decision"] == "CONFIRMED"


@pytest.mark.asyncio
async def test_late_failure_for_an_older_message_does_not_mask_new_target(scenario):
    current = scenario.save(42)
    scenario.client.latest = 42
    failure = await scenario.runner._preflight_target(scenario.project, f"{CHANNEL}/41", "CHANNEL_COMMENT")
    assert failure.reason == "TARGET_NO_LONGER_LATEST"
    _, metadata = await scenario.check(current)
    assert metadata["publisher_comment_preflight"]["status"] == "READY"


def test_linked_discussion_recovery_cannot_restore_archived_post(scenario):
    metadata = scenario.save(41, published="2023-06-15T00:00:00Z").metadata
    metadata.update(linked_discussion_id=900, action_target_url=None)
    assert latest_linked_comment_target(metadata, "book_group") is None
