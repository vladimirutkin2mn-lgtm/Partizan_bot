"""Two new peers among eleven saved communities. No production data or external calls."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import telethon
from telethon.errors import UserNotParticipantError
from telethon.tl.functions.channels import GetParticipantRequest, JoinChannelRequest
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    Message,
    MessageActionChatAddUser,
    MessageService,
    PeerChannel,
)
from test_autonomous_opportunity_refresh_adaptive import _mandate
from test_telegram_native_registry_replenishment import PaidSearchSpy
from test_telegram_registered_native_refresh import _icp, _product, _snapshot, _stored
from test_telegram_search_requests import bind_search_owner

from app.action_drafting import DistributionActionDraftingService
from app.audience_intelligence_service import InMemoryAudienceIntelligenceService
from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService
from app.community_first_audience_engine import CommunityFirstAudienceIntelligenceEngine
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.distribution_play_schemas import DistributionTacticClass
from app.distribution_play_service import InMemoryDistributionPlayService
from app.distribution_schemas import AudienceDistributionMapView, CampaignSlotView, DistributionIdentityView
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_autonomous_membership_recovery import TelegramAutonomousMembershipRecovery
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_group_suitability import group_language
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService
from app.telegram_public_post_links import referenced_public_communities
from app.telegram_publisher_access import TelegramPublisherAccessGate
from app.telegram_research import (
    TelegramKnownCommunityInspection,
    TelegramRecentContext,
    TelegramResearchConnector,
    TelethonTelegramResearchTransport,
)
from app.telegram_search_requests import TelegramSearchRequests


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

    async def inspect_known(self, handles, *, recent_message_limit=4):
        result = []
        for handle in handles:
            self.read.append(handle)
            snapshot = _snapshot(handle, 100 + int(handle.removeprefix("founders")))
            checked = datetime.now(UTC)
            message = TelegramRecentContext(
                message_id=10, text="We can help you find the right community for your project",
                published_at=checked - timedelta(minutes=10), url=f"https://t.me/{handle}/10",
            )
            result.append(TelegramKnownCommunityInspection(
                handle, "VERIFIED",
                replace(snapshot, source_checked_at=checked, member_count=80, recent_context=(message,),
                        telegram_peer_type="CHANNEL"),
            ))
        return result


@pytest.mark.asyncio
async def test_ordinary_discovery_has_no_join_side_effect_even_with_grant(monkeypatch):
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


def _after_join_transport(monkeypatch, *, service_only):
    """The newest event is a join. Prior history may be hidden from new members."""
    now = datetime.now(UTC)
    entity = Channel(
        id=111, title="Founders", username="founders11", megagroup=True,
        date=now - timedelta(days=60), photo=ChatPhotoEmpty(),
    )
    peer = PeerChannel(entity.id)
    history = [
        MessageService(id=12, peer_id=peer, date=now, action=MessageActionChatAddUser([42])),
        Message(id=11, peer_id=peer, date=now - timedelta(minutes=1), message="Founders meet this week."),
        Message(id=10, peer_id=peer, date=now - timedelta(minutes=10),
                message="We can help you find the right community for your project"),
    ]
    if service_only:
        history = history[:1]

    async def get_messages(group, *, limit, offset_id=0):
        assert group is entity
        return [msg for msg in history if not offset_id or msg.id < offset_id][:limit]

    client = AsyncMock(return_value=SimpleNamespace(full_chat=SimpleNamespace(id=111, participants_count=81)))
    client.is_user_authorized.return_value = True
    client.get_entity.return_value = client.get_input_entity.return_value = entity
    client.get_messages.side_effect = get_messages
    monkeypatch.setattr(telethon, "TelegramClient", lambda *args: client)
    monkeypatch.setattr(telethon.sessions, "StringSession", lambda _: None)
    return TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [
    "saved", "native", "identity_change", "manual", "workspace", "workspace_service_only",
    "button", "button_unrelated", "button_no_grant",
])
async def test_qualified_groups_join_and_reach_planning_in_the_same_search(monkeypatch, source):
    workspace = source in {"workspace", "workspace_service_only"}
    service_only = source == "workspace_service_only"
    store, project, product = MemoryRuntimeStateStore(), uuid4(), _product()
    product.name = "Founders"
    product.budget = 10
    product.goal = "Find users"
    product.status = "CONFIRMED"
    product.known_audience = ["New founders"]
    product.telegram_search_languages = ["en"]
    icp = _icp()
    icp.id, icp.description, icp.rank = uuid4(), "Founders", 1
    mandate = _mandate(product.id).model_copy(update={"allowed_actions": ["STANDALONE_POST"]})
    store.put("growth_mandate", str(product.id), mandate.model_dump(mode="json"))
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(product.id), "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"}, "telegram_review_policy": "REQUIRE_APPROVAL",
    })
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 42})
    store.put("customer_telegram_automation_authorization", str(project), {
        "status": "ENABLED", "allow_community_joins": True, "authorized_at": datetime.now(UTC).isoformat(),
    })
    store.put("product_intake", str(product.id), {"product": {**vars(product), "id": str(product.id)}})

    linked = source.startswith("button")
    if linked:
        if source == "button_no_grant":
            store.put("customer_telegram_automation_authorization", str(project), {
                "status": "ENABLED", "allow_community_joins": False,
            })
        # The account cannot post on the source channel. Only its saved
        # public button can introduce the destination to this search.
        message = SimpleNamespace(buttons=[[SimpleNamespace(url="https://t.me/founders11")]])
        urls = referenced_public_communities(message, own_handle="sourcechannel")
        TelegramCommunityRegistry(store).upsert(
            product_id=product.id, canonical_key="telegram:88:community", title="Source", kind="CHANNEL",
            url="https://t.me/sourcechannel",
            metadata={
                "handle": "sourcechannel", "telegram_entity_id": 88, "audience_decision": "CONFIRMED",
                "native_research_status": "VERIFIED", "source_checked_at": datetime.now(UTC).isoformat(),
                "recent_context": [{"message_id": 10, "text": "More", "linked_community_urls": list(urls)}],
            },
        )
        TelegramCommunityRestrictionMemory(store).remember(project, "sourcechannel", reason="NO_DISCUSSION")

    class Native(Groups):
        async def discover_public(self, *args, **kwargs):
            if source == "saved" or linked:
                return []
            rows = await super().inspect_known(["founders11", "founders12"])
            return [rows[0].snapshot, replace(rows[1].snapshot, member_count=5)]

        async def inspect_known(self, handles, **kwargs):
            if workspace and self.joined:
                self.read.extend(handles)
                transport = _after_join_transport(monkeypatch, service_only=service_only)
                return await transport.inspect_known(handles, **kwargs)
            rows = await super().inspect_known(handles, **kwargs)
            if source == "identity_change" and self.joined:
                return [replace(row, snapshot=replace(row.snapshot, entity_id=222)) for row in rows]
            return rows

    client = Native()
    preflight = TelegramOpportunityPreflightService(
        session_provider=lambda _: "test", client_factory=lambda _: client,
        restriction_memory=TelegramCommunityRestrictionMemory(store),
    )
    if source == "saved":
        _stored(store, product.id, "founders11", 111, invite=True)
        await preflight.check_community(project, "founders11")
    adapter = CommunityFirstTelegramDiscoveryAdapter(
        research_connector=TelegramResearchConnector(client), store=store,
        publisher_access_gate=TelegramPublisherAccessGate(store, preflight),
    )
    evaluations = []

    async def evaluate(*, handle, cache_only=False, **kwargs):
        if cache_only:
            return {"status": "CACHE_MISS"}
        evaluations.append(handle)
        if source == "button_unrelated":
            return {"status": "EVALUATED", "confidence": 0.98, "evidence": ["unrelated"],
                    "verdict": "UNRELATED", "direct_fit": False, "rejected_fit": True}
        return {"status": "EVALUATED", "confidence": 0.98, "evidence": ["founders"],
                "verdict": "DIRECT", "direct_fit": True}

    monkeypatch.setattr(adapter._semantic_fit, "evaluate", evaluate)
    audience = InMemoryAudienceIntelligenceService(store)
    web = PaidSearchSpy()
    engine = CommunityFirstAudienceIntelligenceEngine(web, store=store)
    engine._all_adapters = [adapter]
    monkeypatch.setattr(audience, "_build_engine", lambda *a, **kw: engine)
    service = AutonomousOpportunityRefreshService(
        store=store, audience_service=audience, telegram_preflight_service=preflight,
    )
    monkeypatch.setattr(service, "_adaptive_discovery_hints", lambda **kw: [])
    refresh = "app.autonomous_opportunity_refresh."
    monkeypatch.setattr(refresh + "product_intake_service.get_product", lambda p: product)
    monkeypatch.setattr(refresh + "icp_service.get", lambda p: SimpleNamespace(icps=[icp]))
    monkeypatch.setattr(refresh + "customer_live_opportunity_service.list_for_project", lambda p: [])
    identity = DistributionIdentityView(
        id=uuid4(), platform="TELEGRAM", language="English", theme="Founders",
        public_positioning="Founders", status="ACTIVE",
        profile_config={"publisher_mode": "CLIENT_OWNED", "customer_project_id": str(project)},
    )
    slot = CampaignSlotView(
        id=uuid4(), product_id=product.id, distribution_identity_id=identity.id,
        platform="TELEGRAM", status="ACTIVE",
    )
    control = refresh + "distribution_control_plane_service."
    monkeypatch.setattr(control + "list_identities", lambda: [identity])
    monkeypatch.setattr(control + "list_policies", lambda: [])
    monkeypatch.setattr(control + "list_campaign_slots", lambda: [slot])
    plans = InMemoryDistributionPlayService(store)
    monkeypatch.setattr(refresh + "distribution_play_service", plans)
    if workspace:
        bind_search_owner(store, project)
        timer = (datetime.now(UTC) + timedelta(hours=4)).isoformat()
        store.put("autonomous_opportunity_refresh", str(product.id), {
            "product_id": str(product.id), "status": "REFRESHED",
            "next_attempt_at": timer, "next_attempt_reason": "NORMAL_DISCOVERY_INTERVAL",
        })
        requests = TelegramSearchRequests(store)
        queued = requests.enqueue(project, uuid4())
        assert queued.state == "QUEUED" and queued.joins_allowed and not client.joined
    row, = await service.run_once(
        prepare_group_memberships=source != "manual", prospect_telegram=workspace,
    )
    if workspace:
        assert row.get("manual_search") is True and row["next_attempt_at"] == timer
        assert requests.view(project).state == "COMPLETED"
        result = CustomerTelegramDiscoveryService(store).for_project(project)
        assert result.latest_search.manual and result.latest_search.membership["joined_and_ready"] == 1
        assert result.latest_search.draftable_targets == (0 if service_only else 1)
    assert row["status"] == "REFRESHED", row
    assert not web.calls
    if source == "button_no_grant":
        assert not client.joined and row["telegram_draftable_target_count"] == 0
        assert not store.list_namespace("distribution_action")
        return
    assert evaluations == ([] if source == "saved" else ["founders11"])
    if source == "button_unrelated":
        assert not client.joined and row["telegram_draftable_target_count"] == 0
        saved = TelegramCommunityRegistry(store).list_for_product(product.id)
        partner, = [item for item in saved if item["url"] == "https://t.me/founders11"]
        assert partner["audience_fit"]["status"] == "REJECTED"
        assert not any(str(audience.find_opportunity(play.opportunity_id).url) == partner["url"]
                       for play in plans.get(product.id).plays)
        assert not store.list_namespace("distribution_action")
        return
    if source == "manual":
        assert not client.joined and "telegram_group_membership" not in row and not row["ready_play_count"]
        return
    assert client.joined == [111]
    assert row["telegram_group_membership"] == {
        "attempted": 1, "joined_and_ready": 1, "already_ready": 0, "blocked": 0,
    }
    assert client.read.count("founders11") == 2
    if service_only:
        registry = TelegramCommunityRegistry(store)
        saved = next(
            registry.hydrate_metadata(rec) for rec in registry.list_for_product(product.id)
            if rec["url"] == "https://t.me/founders11"
        )
        assert saved["member_count"] == 81 and not saved["recent_context"]
        assert group_language(saved, now=datetime.now(UTC)) == "en"
        assert saved["group_suitability"] == "ACTIVITY_UNKNOWN" and saved["last_activity_at"] is None
        assert not row["play_count"] and not row["telegram_preflight_ready"]
        assert not store.list_namespace("distribution_action")
        return
    if source == "identity_change":
        assert not row["play_count"] and not row["telegram_preflight_ready"]
        return
    assert row["telegram_preflight_ready"] == 1
    assert row["telegram_draftable_target_count"] == 1
    plan, = [p for p in plans.get(product.id).plays if p.action_type == "STANDALONE_POST"]
    assert plan.status == "READY", plan.blockers
    opportunity = audience.find_opportunity(plan.opportunity_id)
    assert opportunity.metadata["action_target_url"] == "https://t.me/founders11"
    if workspace:
        latest, = opportunity.metadata["recent_context"]
        assert latest["message_id"] == 11 and latest["text"] == "Founders meet this week."
        assert group_language(opportunity.metadata, now=datetime.now(UTC)) == "en"
        assert opportunity.metadata["member_count"] == 81
    drafting = DistributionActionDraftingService(publisher_access_gate=adapter._publisher_access,
                                               composer=object())
    monkeypatch.setattr("app.action_drafting.audience_intelligence_service", audience)
    monkeypatch.setattr("app.action_drafting.distribution_execution_service.require_active_slot",
                        lambda *_: slot)
    compose = AsyncMock(return_value=("target", "draft"))
    monkeypatch.setattr(drafting, "_compose_single", compose)
    assert await drafting._draft_single(product=product, play=plan, project_id=project) == ("target", "draft")
    compose.assert_awaited_once()
    assert not store.list_namespace("distribution_action")

    # A subsequent, successful search with no usable targets must not leave
    # the obsolete group in the execution portfolio. Preserve separate outreach.
    if source == "saved":
        outreach = plan.model_copy(update={"id": uuid4(), "tactic_class": DistributionTacticClass.OUTREACH})
        plans.register(outreach)
    empty = AudienceDistributionMapView(product_id=product.id, top_icp_count=1, opportunity_count=0)
    monkeypatch.setattr(audience, "discover", AsyncMock(return_value=empty))
    store.put("autonomous_opportunity_refresh", str(product.id),
              {**row, "next_attempt_at": datetime.now(UTC).isoformat()})
    next_row, = await service.run_once(prepare_group_memberships=True)
    assert next_row["status"] == "REFRESHED"
    with pytest.raises(KeyError):
        plans.find(product.id, plan.id)
    if source == "saved":
        assert plans.get(product.id).plays == [outreach]
    else:
        assert next_row["play_count"] == 0 and not next_row["telegram_play_ids"]

        # An inconsistent map must still surface a real planner error.
        with pytest.raises(RuntimeError, match="no MVP tactics"):
            invalid = empty.model_copy(update={"opportunity_count": 1})
            plans.generate(product, invalid, allow_empty_refresh=True)
    assert client.joined == [111]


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
