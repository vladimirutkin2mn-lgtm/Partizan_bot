"""Two new peers among eleven saved communities. No production data or external calls."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from telethon.errors import UserNotParticipantError
from telethon.tl.functions.channels import GetParticipantRequest, JoinChannelRequest
from test_telegram_registered_native_refresh import _icp, _product, _snapshot, _stored

from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService
from app.community_first_audience_engine import CommunityFirstAudienceIntelligenceEngine
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_autonomous_membership_recovery import TelegramAutonomousMembershipRecovery
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService
from app.telegram_publisher_access import TelegramPublisherAccessGate
from app.telegram_research import TelegramKnownCommunityInspection


class Groups:
    def __init__(self):
        self.joined = []
        self.read = []

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def get_me(self):
        return SimpleNamespace(id=42)

    async def is_user_authorized(self):
        return True

    async def get_entity(self, name):
        peer = 100 + int(name.removeprefix("@founders"))
        return SimpleNamespace(id=peer, username=name[1:], megagroup=True)

    async def __call__(self, request):
        peer = request.channel.id
        if isinstance(request, GetParticipantRequest):
            if peer >= 111 and peer not in self.joined:
                raise UserNotParticipantError(request)
            return SimpleNamespace(participant=SimpleNamespace())
        assert isinstance(request, JoinChannelRequest)
        self.joined.append(peer)

    async def inspect_known(self, handles):
        result = []
        for handle in handles:
            self.read.append(handle)
            snapshot = _snapshot(handle, 100 + int(handle.removeprefix("founders")))
            result.append(TelegramKnownCommunityInspection(
                handle, "VERIFIED", replace(snapshot, source_checked_at=datetime.now(UTC)),
            ))
        return result


@pytest.mark.asyncio
async def test_grant_reaches_pending_groups_then_only_qualified_group_joins_on_next_sweep(monkeypatch):
    store, project, product, client = MemoryRuntimeStateStore(), uuid4(), _product(), Groups()
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(product.id), "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"}, "telegram_review_policy": "REQUIRE_APPROVAL",
    })
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 42})
    store.put("growth_mandate", str(product.id), {
        "status": "ACTIVE", "autonomous_prepare": True, "allowed_platforms": ["TELEGRAM"],
        "allowed_actions": ["STANDALONE_POST"],
    })
    preflight = TelegramOpportunityPreflightService(
        session_provider=lambda _: "test", client_factory=lambda _: client,
        restriction_memory=TelegramCommunityRestrictionMemory(store),
    )
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=client, store=store,
        publisher_access_gate=TelegramPublisherAccessGate(store, preflight),
    )
    scheduler = AutonomousOpportunityRefreshService(
        store=store,
        telegram_membership_service=TelegramAutonomousMembershipRecovery(store, preflight=preflight),
    )
    for i in range(11):
        _stored(store, product.id, f"founders{i}", 100 + i)
    registry = TelegramCommunityRegistry(store)
    for i in (11, 12):
        handle = f"founders{i}"
        registry.upsert(
            product_id=product.id, canonical_key=f"telegram:{100+i}:community", title=handle,
            url=f"https://t.me/{handle}", kind="GROUP", metadata={
                "handle": handle, "telegram_entity_id": 100+i, "audience_decision": "UNKNOWN",
                "native_research_status": "VERIFIED", "access_state": "JOIN_REQUIRED",
            },
        )
        assert (await preflight.check_community(project, handle)).status == "JOIN_REQUIRED"
    now = datetime.now(UTC)
    store.put("telegram_registered_native_refresh_cursor", str(product.id), {
        "last_attempt_at": (now - timedelta(hours=6)).isoformat(),
        "rotation": [f"founders{i}" for i in range(5)],
    })
    store.put("customer_telegram_automation_authorization", str(project), {
        "status": "ENABLED", "allow_community_joins": True, "authorized_at": now.isoformat(),
    })
    decisions = []

    async def evaluate(*, handle, cache_only=False, **kwargs):
        if cache_only:
            return {"status": "CACHE_MISS"}
        decisions.append(handle)
        direct = handle == "founders11"
        return {
            "status": "EVALUATED", "confidence": 0.98, "evidence": ["founders"],
            "verdict": "DIRECT" if direct else "UNRELATED", "direct_fit": direct, "rejected_fit": not direct,
        }

    monkeypatch.setattr(adapter._semantic_fit, "evaluate", evaluate)
    prepare = scheduler._prepare_saved_memberships_for_review
    assert await prepare(project, product.id, ["STANDALONE_POST"]) is None
    report = {}
    rows = await adapter.refresh_registered(product, [_icp()], batch_report=report)
    assert set(client.read) == {"founders11", "founders12", "founders0"}
    assert sorted(decisions) == ["founders11", "founders12"]
    assert not client.joined
    assert len(rows) == 12 and report["registry_batch"] == {"verified": 3, "unavailable": 0, "retry": 0}
    first = next(row for row in rows if row.metadata["handle"] == "founders11")
    assert first.metadata["audience_decision"] == "CONFIRMED" and not first.metadata["action_target_url"]
    assert (await prepare(project, product.id, ["STANDALONE_POST"]))["joined_and_ready"] == 1
    assert client.joined == [111]
    rows = await adapter.refresh_registered(product, [_icp()])
    assert next(row for row in rows if row.metadata["handle"] == "founders11").metadata[
        "publisher_target_eligible"
    ] is True
    assert await prepare(project, product.id, ["STANDALONE_POST"]) is None
    assert len(decisions) == 2 and not store.list_namespace("distribution_action")


@pytest.mark.parametrize("retry", [0, 1])
def test_retained_registry_size_is_separate_from_actual_batch_and_access_restrictions(retry):
    store, product = MemoryRuntimeStateStore(), uuid4()
    queue = TelegramDiscoveryStageQueue(store, product)
    batch = {"verified": 2 - retry, "unavailable": 1, "retry": retry}
    saved = [SimpleNamespace(metadata={"registry_refresh_status": "RETRYABLE_FAILED"})]
    saved.extend(SimpleNamespace(metadata={}) for _ in range(12))
    CommunityFirstAudienceIntelligenceEngine._record_registry_stage(queue, saved, {"registry_batch": batch})
    stage = CustomerTelegramDiscoveryService(store)._public_stages(queue.snapshot())[0]
    assert stage.candidate_count == 13 and stage.registry_batch == batch
    assert stage.status == ("FAILED_RETRYABLE" if retry else "COMPLETED")
    queue.mark("registry", "COMPLETED", reason="PEER_INSPECTION_COMPLETED",
               inspection={"registry_batch": {**batch, "retry": True}})
    assert "registry_batch" not in queue.snapshot()["stages"][0]
