"""Public channel discovery through comment preparation with a simulated Telegram account."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from telethon.errors import UserNotParticipantError
from telethon.tl.functions.channels import GetFullChannelRequest, GetParticipantRequest, JoinChannelRequest

from app.action_drafting import DistributionActionDraftingService
from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.distribution_play_planner import DistributionPlayPlanner
from app.distribution_schemas import (
    AudienceDistributionMapView,
    CampaignSlotView,
    DistributionIdentityView,
    DistributionOpportunityView,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_autonomous_membership_recovery import (
    AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS,
    TelegramAutonomousJoinBlocked,
    TelegramAutonomousMembershipRecovery,
)
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService
from app.telegram_publisher_access import TelegramPublisherAccessGate
from app.telegram_research import (
    SurfaceAvailability,
    TelegramCommunitySnapshot,
    TelegramKnownCommunityInspection,
    TelegramRecentContext,
    TelegramSurfaceKind,
)


class Channel:
    handle = "founders_channel"
    url = "https://t.me/founders_channel"
    about = "Founders discussing new products. Advertising is allowed."

    def __init__(self):
        self.source = SimpleNamespace(id=106, broadcast=True, megagroup=False)
        self.discussion = SimpleNamespace(
            id=704, megagroup=True, min=False, join_to_send=True, username="founders_public_chat",
        )
        self.joined = []
        self.post_id = 14
        self.post_discussion = 704

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return SimpleNamespace(id=12345)

    async def get_entity(self, name):
        assert name == "@" + self.handle
        return self.source

    async def get_messages(self, entity, *, limit):
        assert entity is self.source and limit == 1
        return [
            SimpleNamespace(
                id=self.post_id, replies=SimpleNamespace(comments=True, channel_id=self.post_discussion)
            )
        ]

    async def __call__(self, request):
        if isinstance(request, GetFullChannelRequest):
            assert request.channel is self.source
            return SimpleNamespace(
                full_chat=SimpleNamespace(linked_chat_id=self.discussion.id), chats=[self.discussion]
            )
        if isinstance(request, GetParticipantRequest):
            assert request.channel is self.discussion
            if self.discussion.id not in self.joined:
                raise UserNotParticipantError(request)
            return SimpleNamespace(participant=SimpleNamespace())
        assert isinstance(request, JoinChannelRequest) and request.channel is self.discussion
        self.joined.append(request.channel.id)

    async def inspect_known(self, handles):
        assert handles == [self.handle]
        checked = datetime.now(UTC)
        snapshot = TelegramCommunitySnapshot(
            entity_id=self.source.id,
            username=self.handle,
            title="Founders",
            kind=TelegramSurfaceKind.CHANNEL,
            url=self.url,
            about=self.about,
            source_checked_at=checked,
            linked_discussion_id=self.discussion.id,
            comment_surface=SurfaceAvailability.AVAILABLE,
            recent_context=(
                TelegramRecentContext(
                    message_id=self.post_id,
                    url=f"{self.url}/{self.post_id}",
                    text="How do founders find customers?",
                    published_at=checked,
                ),
            ),
        )
        return [TelegramKnownCommunityInspection(self.handle, "VERIFIED", snapshot)]


def setup_scenario(monkeypatch, *, policy="REQUIRE_APPROVAL", grant=True, actions=("COMMENT",)):
    store, project = MemoryRuntimeStateStore(), uuid4()
    product = SimpleNamespace(
        id=uuid4(),
        name="Founders",
        market="US",
        language="English",
        goal="Acquire users",
        budget=200,
        max_cac=10,
    )
    icp = SimpleNamespace(
        id=uuid4(), title="Founders", pain="Find customers", trigger="Product launch", alternatives=[]
    )
    store.put(
        "customer_acquisition_projects",
        str(project),
        {
            "id": str(project),
            "product_id": str(product.id),
            "channel_preferences": {"TELEGRAM": "AUTO"},
            "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
            "telegram_review_policy": policy,
        },
    )
    store.put(
        "growth_mandate",
        str(product.id),
        {
            "status": "ACTIVE",
            "allowed_platforms": ["TELEGRAM"],
            "autonomous_prepare": True,
            "allowed_actions": list(actions),
        },
    )
    store.put(
        "customer_telegram_automation_authorization",
        str(project),
        {
            "status": "ENABLED",
            "allow_community_joins": grant,
        },
    )
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 12345})
    channel = Channel()
    registry = TelegramCommunityRegistry(store)
    assert registry.stage_public_handle_if_new(
        product_id=product.id, title="Founders", handle=channel.handle, kind="UNKNOWN", metadata={}
    )
    preflight = TelegramOpportunityPreflightService(
        session_provider=lambda _: "test",
        client_factory=lambda _: channel,
        restriction_memory=TelegramCommunityRestrictionMemory(store),
    )
    gate = TelegramPublisherAccessGate(store, preflight)
    recovery = TelegramAutonomousMembershipRecovery(store, preflight=preflight)
    scheduler = AutonomousOpportunityRefreshService(store=store, telegram_membership_service=recovery)
    adapter = CommunityFirstTelegramDiscoveryAdapter(research_connector=channel, store=store)
    adapter._publisher_access = gate
    evaluations = []

    async def assess(**params):
        if params.get("cache_only"):
            return {"status": "CACHE_MISS"}
        evaluations.append(params["handle"])
        return {
            "status": "EVALUATED",
            "verdict": "DIRECT",
            "direct_fit": True,
            "confidence": 0.99,
            "evidence": ["community of founders"],
        }

    monkeypatch.setattr(adapter._semantic_fit, "evaluate", assess)
    return SimpleNamespace(
        store=store,
        project=project,
        product=product,
        icp=icp,
        channel=channel,
        recovery=recovery,
        scheduler=scheduler,
        adapter=adapter,
        gate=gate,
        evaluations=evaluations,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["REQUIRE_APPROVAL", "AUTOMATIC"])
async def test_public_channel_to_ready_comment_for_bound_publisher(monkeypatch, policy):
    c = setup_scenario(monkeypatch, policy=policy)
    (candidate,) = await c.adapter.refresh_registered(c.product, [c.icp])
    assert c.evaluations == [c.channel.handle]
    assert candidate.metadata["audience_decision"] == "CONFIRMED"
    assert candidate.metadata["action_target_url"] is None
    assert not c.channel.joined
    report = await c.scheduler._prepare_saved_memberships_for_review(c.project, c.product.id, ["COMMENT"])
    assert report == {"attempted": 1, "joined_and_ready": 1, "already_ready": 0, "blocked": 0}
    assert c.channel.joined == [704]
    receipt = c.store.get(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS, f"{c.project}:704")
    assert receipt["source_channel_id"] == 106 and receipt["source_post_url"] == c.channel.url + "/14"
    assert receipt["status"] == "JOINED_AND_READY"
    c.channel.post_id = 15
    (candidate,) = await c.adapter.refresh_registered(c.product, [c.icp])
    opportunity = DistributionOpportunityView(
        id=uuid4(),
        icp_id=c.icp.id,
        platform="TELEGRAM",
        kind=candidate.kind,
        title=candidate.title,
        canonical_key=candidate.canonical_key,
        url=candidate.url,
        metadata=candidate.metadata,
    )
    assert opportunity.metadata["action_target_url"] == c.channel.url + "/15"
    assert opportunity.metadata["surface_capabilities"]["comment"] == "AVAILABLE"
    identity = DistributionIdentityView(
        id=uuid4(),
        platform="TELEGRAM",
        language="English",
        theme="Founders",
        public_positioning="Founders",
        status="ACTIVE",
        profile_config={"publisher_mode": "CLIENT_OWNED", "customer_project_id": str(c.project)},
    )
    slot = CampaignSlotView(
        id=uuid4(),
        product_id=c.product.id,
        distribution_identity_id=identity.id,
        platform="TELEGRAM",
        status="ACTIVE",
    )
    plays = DistributionPlayPlanner().plan(
        product=c.product,
        distribution_map=AudienceDistributionMapView(
            product_id=c.product.id, top_icp_count=1, opportunity_count=1, opportunities=[opportunity]
        ),
        identities=[identity],
        campaign_slots=[slot],
    )
    comment = next(play for play in plays if play.action_type == "COMMENT")
    assert comment.status == "READY", comment.blockers
    drafting = DistributionActionDraftingService(publisher_access_gate=c.gate, composer=object())
    monkeypatch.setattr(
        "app.action_drafting.audience_intelligence_service.find_opportunity", lambda _: opportunity
    )
    monkeypatch.setattr(
        "app.action_drafting.distribution_execution_service.require_active_slot", lambda *_: slot
    )
    compose = AsyncMock(return_value=("target", "draft"))
    monkeypatch.setattr(drafting, "_compose_single", compose)
    assert await drafting._draft_single(product=c.product, play=comment, project_id=c.project) == (
        "target",
        "draft",
    )
    compose.assert_awaited_once()
    assert c.evaluations == [c.channel.handle]
    assert (
        await c.scheduler._prepare_saved_memberships_for_review(c.project, c.product.id, ["COMMENT"]) is None
    )
    assert c.channel.joined == [704]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["no_grant", "no_comment", "different_thread", "automatic_without_rules"])
async def test_ineligible_channel_costs_no_qualification_and_cannot_join(monkeypatch, reason):
    c = setup_scenario(
        monkeypatch,
        grant=reason != "no_grant",
        actions=["STANDALONE_POST"] if reason == "no_comment" else ["COMMENT"],
        policy="AUTOMATIC" if reason == "automatic_without_rules" else "REQUIRE_APPROVAL",
    )
    if reason == "different_thread":
        c.channel.post_discussion = 705
    if reason == "automatic_without_rules":
        c.channel.about = "Founders discussing product launches."
    (candidate,) = await c.adapter.refresh_registered(c.product, [c.icp])
    assert c.evaluations == [] and candidate.metadata["action_target_url"] is None
    assert (
        await c.scheduler._prepare_saved_memberships_for_review(c.project, c.product.id, ["COMMENT"]) is None
    )
    assert not c.channel.joined and not c.store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["mapping", "latest", "revoked", "private_discussion", "project_pause"])
async def test_membership_revalidates_saved_community_and_latest_post(monkeypatch, change):
    c = setup_scenario(monkeypatch)
    await c.adapter.refresh_registered(c.product, [c.icp])
    if change == "mapping":
        c.channel.discussion.id = c.channel.post_discussion = 705
    elif change == "latest":
        c.channel.post_id += 1
    elif change == "private_discussion":
        c.channel.discussion.username = None
    elif change == "project_pause":
        project = c.store.get("customer_acquisition_projects", str(c.project))
        c.store.put("customer_acquisition_projects", str(c.project), {
            **project, "autopilot_pause_reason": "CUSTOMER",
        })
    else:
        c.store.put(
            "customer_telegram_automation_authorization",
            str(c.project),
            {"status": "ENABLED", "allow_community_joins": False},
        )
    with pytest.raises(TelegramAutonomousJoinBlocked):
        await c.recovery.prepare_discussion_for_review(
            project_id=c.project,
            product_id=c.product.id,
            target_url=c.channel.url + "/14",
        )
    assert not c.channel.joined and not c.store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)


@pytest.mark.asyncio
@pytest.mark.parametrize("primary", [None, "founders_public_chat"])
async def test_membership_checks_restrictions_on_active_discussion_aliases(monkeypatch, primary):
    c = setup_scenario(monkeypatch)
    await c.adapter.refresh_registered(c.product, [c.icp])
    c.channel.discussion.username = primary
    c.channel.discussion.usernames = [SimpleNamespace(active=True, username="Restricted_Alias")]
    c.recovery.restriction_checker = lambda _, name: {} if name == "restricted_alias" else None
    with pytest.raises(TelegramAutonomousJoinBlocked, match="KNOWN_ACCOUNT_COMMUNITY_RESTRICTION"):
        await c.recovery.prepare_discussion_for_review(
            project_id=c.project, product_id=c.product.id, target_url=c.channel.url + "/14",
        )
    assert not c.channel.joined and not c.store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_join", "after_join"])
async def test_discussion_reassignment_during_membership_never_records_ready(monkeypatch, when):
    c = setup_scenario(monkeypatch)
    await c.adapter.refresh_registered(c.product, [c.icp])
    if when == "before_join":
        check = c.recovery.preflight.check_target

        async def change_after_preflight(*args, **kwargs):
            result = await check(*args, **kwargs)
            c.channel.discussion.id = c.channel.post_discussion = 705
            return result

        monkeypatch.setattr(c.recovery.preflight, "check_target", change_after_preflight)
    else:
        join = c.recovery.joiner

        async def change_after_join(client, peer):
            await join(client, peer)
            c.channel.discussion.id = c.channel.post_discussion = 705

        monkeypatch.setattr(c.recovery, "joiner", change_after_join)
    report = await c.scheduler._prepare_saved_memberships_for_review(c.project, c.product.id, ["COMMENT"])
    assert report["blocked"] == 1 and not report["joined_and_ready"]
    records = c.store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)
    if when == "before_join":
        assert not c.channel.joined and not records
    else:
        assert c.channel.joined == [704]
        assert [row["status"] for row in records] == ["JOIN_ATTEMPTED"]
