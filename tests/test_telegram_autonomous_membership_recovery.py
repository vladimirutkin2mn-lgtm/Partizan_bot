"""Automatic Telegram membership is part of authorized execution, not discovery."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from telethon.tl.functions.channels import JoinChannelRequest

import app.telegram_autonomous_membership_recovery as module
from app.distribution_schemas import (
    AudienceDistributionMapView,
    DistributionActionView,
    DistributionOpportunityView,
)
from app.distribution_types import (
    AttributionLevel,
    AutomationLevel,
    DistributionActionStatus,
    DistributionActionType,
    DistributionPlatform,
    OpportunityKind,
)
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_autonomous_membership_recovery import (
    AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS,
    TelegramAutonomousJoinBlocked,
    TelegramAutonomousMembershipRecovery,
)
from app.telegram_comment_access import TelegramCommentAccess
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult


class FakeClient:
    def __init__(self, *, mode, channel_id=456, linked_id=789):
        self.mode = mode
        self.channel_id = channel_id
        self.linked_id = linked_id
        self.joined = False
        self.joins = 0
        self.disconnected = False
        self.entity = SimpleNamespace(
            id=channel_id, megagroup=mode != "CHANNEL_COMMENT", username="community",
            default_banned_rights=None,
        )
        self.linked = SimpleNamespace(id=linked_id, default_banned_rights=None)

    async def connect(self):
        pass

    async def disconnect(self):
        self.disconnected = True

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return SimpleNamespace(id=42)

    async def get_entity(self, handle):
        assert handle == "@community"
        return self.entity

    async def __call__(self, request):
        assert isinstance(request, JoinChannelRequest)
        assert request.channel is (self.linked if self.mode == "CHANNEL_COMMENT"
                                   else self.entity)
        self.joins += 1
        self.joined = True
        return SimpleNamespace()


class FakePreflight:
    def __init__(self, client, *, locked=False):
        self.client = client
        self.locked = locked
        self.calls = []

    async def check_target(self, _project, target, mode):
        self.calls.append((target, mode))
        status = "NO_WRITE_ACCESS" if self.locked else (
            "READY" if self.client.joined else "JOIN_REQUIRED"
        )
        return TelegramOpportunityPreflightResult(
            status=status, handle="community",
            linked_chat_id=(self.client.linked_id if mode == "CHANNEL_COMMENT" else None),
            action_target_mode=mode,
        )

    def _client_for_project(self, _project, _handle, _id, _mode):
        return self.client, None

    @staticmethod
    async def _disconnect_safely(client):
        await client.disconnect()

    async def _group_write_status(self, client, _entity):
        return ("READY" if client.joined else "JOIN_REQUIRED"), None


def _quality_evidence():
    now = datetime.now(UTC)
    return {
        "surface_kind": "GROUP", "member_count": 80, "group_evidence_version": 1,
        "source_checked_at": now.isoformat(),
        "recent_context": [{
            "message_id": 24, "published_at": (now - timedelta(hours=1)).isoformat(),
            "text": "We can help you find the right community for your project",
        }],
    }


def fixture(*, mode="CHANNEL_COMMENT", policy=True, native=True, register_group=True):
    project_id, product_id, opportunity_id = uuid4(), uuid4(), uuid4()
    kind = OpportunityKind.CHANNEL if mode == "CHANNEL_COMMENT" else OpportunityKind.GROUP
    action_type = {
        "CHANNEL_COMMENT": DistributionActionType.COMMENT,
        "GROUP_REPLY": DistributionActionType.REPLY,
        "STANDALONE_POST": DistributionActionType.STANDALONE_POST,
    }[mode]
    url = ("https://t.me/community/406" if mode == "CHANNEL_COMMENT" else
           "https://t.me/community/24" if mode == "GROUP_REPLY" else
           "https://t.me/community")
    rules = {
        "status": "VERIFIED_ALLOWED", "allows_participation": True,
        "allows_promotion": True,
        "source_url": "https://t.me/community/10",
    } if policy else None
    meta = {
        **(_quality_evidence() if kind == OpportunityKind.GROUP else {}),
        "handle": "community", "telegram_entity_id": 456,
        "native_research_status": "VERIFIED" if native else "UNVERIFIED",
        "research_audience_status": "DIRECT_CONFIRMED",
        "community_fit_pass": True,
        "action_target_mode": mode,
        "action_target_url": url,
        "community_commercial_rules": rules,
        "research_last_native_checked_at": datetime.now(UTC).isoformat(),
    }
    opp = DistributionOpportunityView(
        id=opportunity_id, icp_id=uuid4(), title="Community",
        platform=DistributionPlatform.TELEGRAM, kind=kind,
        canonical_key="telegram:456:community", url="https://t.me/community",
        metadata=meta,
    )
    store = MemoryRuntimeStateStore()
    if register_group and kind == OpportunityKind.GROUP:
        TelegramCommunityRegistry(store).upsert(
            product_id=product_id, canonical_key=opp.canonical_key,
            title=opp.title, url="https://t.me/community", kind="GROUP",
            metadata={**meta, "audience_decision": "CONFIRMED"},
        )
    store.put("audience_distribution_map", str(product_id), AudienceDistributionMapView(
        product_id=product_id, top_icp_count=1, opportunity_count=1,
        opportunities=[opp],
    ).model_dump(mode="json"))
    action = DistributionActionView(
        id=uuid4(), platform=DistributionPlatform.TELEGRAM,
        opportunity_id=opportunity_id,
        action_type=action_type,
        status=DistributionActionStatus.APPROVED,
        automation_level=AutomationLevel.FULL,
        attribution_level=AttributionLevel.ACTION,
        target_url=url, content_text="A relevant comment",
    )
    client = FakeClient(mode=mode)
    preflight = FakePreflight(client)
    return store, project_id, product_id, action, client, preflight


async def _fake_access(client, _entity):
    return TelegramCommentAccess(
        status="READY" if client.joined else "JOIN_REQUIRED",
        linked_chat_id=client.linked_id,
        _linked_entity=client.linked,
    )


def review_group_fixture(*, checked=None, about="", evidence=None):
    store, project, product, _action, client, preflight = fixture(
        mode="STANDALONE_POST", register_group=False,
    )
    # No action, plan or approval record is required to join for manual review.
    store.delete("audience_distribution_map", str(product))
    store.put("customer_acquisition_projects", str(project), {
        "product_id": str(product),
        "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": 42})
    store.put("growth_mandate", str(product), {
        "status": "ACTIVE", "allowed_platforms": ["TELEGRAM"],
        "allowed_actions": ["STANDALONE_POST"], "autonomous_prepare": True,
    })
    store.put("customer_telegram_automation_authorization", str(project), {
        "status": "ENABLED", "allow_community_joins": True,
    })
    TelegramCommunityRegistry(store).upsert(
        product_id=product, canonical_key="telegram:456:community",
        title="Example group", url="https://t.me/community", kind="GROUP",
        metadata={
            **_quality_evidence(),
            **(evidence or {}),
            "handle": "community", "telegram_entity_id": 456,
            "audience_decision": "CONFIRMED", "community_fit_pass": True,
            "native_research_status": "VERIFIED", "about": about,
            "source_checked_at": (checked or datetime.now(UTC)).isoformat(),
        },
    )
    recovery = TelegramAutonomousMembershipRecovery(store, preflight=preflight)
    kwargs = {"project_id": project, "product_id": product, "target_url": "https://t.me/community"}
    return store, recovery, kwargs, client, preflight


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", [
    {"group_evidence_version": None},
    {"member_count": 5},
    {"member_count": None},
    {"recent_context": []},
    {"recent_context": [{"message_id": 24, "published_at": "2023-06-01T00:00:00+00:00",
                         "text": "This is the last post we made"}]},
])
async def test_review_join_blocks_unsuitable_or_legacy_group_before_access(evidence):
    store, recovery, kwargs, client, preflight = review_group_fixture(evidence=evidence)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="GROUP_SUITABILITY_NOT_VERIFIED"):
        await recovery.prepare_group_for_review(**kwargs)
    assert preflight.calls == [] and not client.joins
    assert not store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["size", "language"])
async def test_review_rechecks_group_quality_at_write_time(change):
    store, recovery, kwargs, client, preflight = review_group_fixture()
    check = preflight._group_write_status

    async def change_after_read(session, entity):
        if change == "size":
            entity.participants_count = 5
        else:
            store.put("product_intake", str(kwargs["product_id"]), {
                "product": {"telegram_search_languages": ["ru"]},
            })
        return await check(session, entity)

    preflight._group_write_status = change_after_read
    with pytest.raises(TelegramAutonomousJoinBlocked, match="GROUP_SUITABILITY_NOT_VERIFIED"):
        await recovery.prepare_group_for_review(**kwargs)
    assert not client.joins and not store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)


@pytest.mark.asyncio
async def test_manual_review_membership_joins_once_and_rechecks_exact_group():
    store, recovery, kwargs, client, preflight = review_group_fixture()
    assert await recovery.prepare_group_for_review(**kwargs) == "JOINED_AND_READY"
    assert await recovery.prepare_group_for_review(**kwargs) == "READY"
    assert client.joins == 1
    assert client.disconnected
    assert preflight.calls == [("https://t.me/community", "STANDALONE_POST")] * 3
    saved, = store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)
    assert (saved["status"], saved["handle"], saved["target_id"]) == ("JOINED_AND_READY", "community", 456)
    assert saved["ready_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("primary", ["community", "renamed_community", None])
async def test_review_join_requires_same_public_handle_and_checks_other_active_aliases(primary):
    store, recovery, kwargs, client, _ = review_group_fixture()
    client.entity.username = primary
    if primary == "community":
        client.entity.usernames = [SimpleNamespace(active=True, username="old_group_name")]
    recovery.restriction_checker = lambda _, name: {} if name == "old_group_name" else None
    reason = "KNOWN_ACCOUNT_COMMUNITY_RESTRICTION" if primary == "community" else "PUBLIC_MEMBERSHIP_TARGET"
    with pytest.raises(TelegramAutonomousJoinBlocked, match=reason):
        await recovery.prepare_group_for_review(**kwargs)
    assert client.joins == 0 and not store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)


@pytest.mark.asyncio
async def test_automatic_group_preparation_requires_direct_audience_and_verified_rules():
    store, recovery, kwargs, client, _ = review_group_fixture()
    project_id, product_id = kwargs["project_id"], kwargs["product_id"]
    project = store.get("customer_acquisition_projects", str(project_id))
    project["telegram_review_policy"] = "AUTOMATIC"
    store.put("customer_acquisition_projects", str(project_id), project)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="COMMERCIAL_COMMUNITY_RULES_UNVERIFIED"):
        await recovery.prepare_group_for_review(**kwargs)
    registry = TelegramCommunityRegistry(store)
    row, = registry.list_for_product(product_id)
    metadata = registry.hydrate_metadata(row)
    metadata["community_commercial_rules"] = {
        "status": "VERIFIED_ALLOWED", "allows_participation": True, "allows_promotion": True,
        "source_url": row["url"],
    }
    group = dict(product_id=product_id, canonical_key=row["canonical_key"], title=row["title"],
                 url=row["url"], kind="GROUP")
    registry.upsert(**group, metadata=metadata)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="NATIVE_TARGET_OR_AUDIENCE_NOT_VERIFIED"):
        await recovery.prepare_group_for_review(**kwargs)
    assert client.joins == 0
    registry.upsert(**group, metadata={**metadata, "research_audience_status": "DIRECT_CONFIRMED"})
    assert await recovery.prepare_group_for_review(**kwargs) == "JOINED_AND_READY"
    assert client.joins == 1


@pytest.mark.asyncio
async def test_failed_connection_before_join_is_retryable_but_ambiguous_write_keeps_claim(monkeypatch):
    store, recovery, kwargs, client, _ = review_group_fixture()
    connect = client.connect
    async def offline():
        raise ConnectionError()
    monkeypatch.setattr(client, "connect", offline)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="PREFLIGHT_RETRYABLE"):
        await recovery.prepare_group_for_review(**kwargs)
    assert store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS) == []
    monkeypatch.setattr(client, "connect", connect)
    async def uncertain_join(*_args):
        raise ConnectionError()
    monkeypatch.setattr(recovery, "joiner", uncertain_join)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="REMOTE_RESULT_UNCERTAIN"):
        await recovery.prepare_group_for_review(**kwargs)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="PREVIOUS_JOIN_ATTEMPT"):
        await recovery.prepare_group_for_review(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", [
    {"status": "ENABLED"},
    {"status": "PAUSED", "allow_community_joins": True},
    {"status": "REVOKED", "allow_community_joins": True},
])
async def test_review_join_requires_explicit_enabled_scope(grant):
    store, recovery, kwargs, client, preflight = review_group_fixture()
    store.put("customer_telegram_automation_authorization", str(kwargs["project_id"]), grant)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="REVIEW_JOIN_NOT_AUTHORIZED"):
        await recovery.prepare_group_for_review(**kwargs)
    assert preflight.calls == []
    assert client.joins == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("options", "reason"), [
    ({"about": "Разговоры о настольных играх, реклама запрещена"}, "COMMUNITY_PROHIBITS_PROMOTION"),
    ({"checked": datetime.now(UTC) - timedelta(days=2)}, "LATEST_NATIVE_EVIDENCE_STALE"),
])
async def test_review_join_blocks_prohibited_groups_and_stale_evidence(options, reason):
    _store, recovery, kwargs, client, preflight = review_group_fixture(**options)
    with pytest.raises(TelegramAutonomousJoinBlocked, match=reason):
        await recovery.prepare_group_for_review(**kwargs)
    assert client.joins == 0
    assert preflight.calls == []


@pytest.mark.asyncio
async def test_review_join_rechecks_authorization_after_last_provider_read():
    store, recovery, kwargs, client, preflight = review_group_fixture()

    async def rights_after_pause(_client, _entity):
        store.put("customer_telegram_automation_authorization", str(kwargs["project_id"]), {
            "status": "PAUSED", "allow_community_joins": True,
        })
        return "JOIN_REQUIRED", None

    preflight._group_write_status = rights_after_pause
    with pytest.raises(TelegramAutonomousJoinBlocked, match="REVIEW_JOIN_NOT_AUTHORIZED"):
        await recovery.prepare_group_for_review(**kwargs)
    assert client.joins == 0


@pytest.mark.asyncio
async def test_review_join_never_marks_permissions_ready_when_still_not_a_member():
    store, recovery, kwargs, client, _preflight = review_group_fixture()

    async def join_request_only(candidate, _entity):
        candidate.joins += 1

    recovery.joiner = join_request_only
    with pytest.raises(TelegramAutonomousJoinBlocked, match="POST_JOIN_WRITE_PREFLIGHT_JOIN_REQUIRED"):
        await recovery.prepare_group_for_review(**kwargs)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="PREVIOUS_JOIN_ATTEMPT_REQUIRES_REVIEW"):
        await recovery.prepare_group_for_review(**kwargs)
    assert client.joins == 1
    saved, = store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)
    assert saved["status"] == "JOIN_ATTEMPTED"
    assert "ready_at" not in saved


@pytest.mark.asyncio
async def test_autonomous_comment_join_one_time_then_rechecks_provider(monkeypatch):
    monkeypatch.setattr(module, "preflight_comment_access", _fake_access)
    store, project, product, action, client, preflight = fixture()
    service = TelegramAutonomousMembershipRecovery(
        store, preflight=preflight,
        restriction_checker=lambda *_args: None,
    )
    status = await service.ensure_ready(
        project_id=project, product_id=product, action=action,
        allow_community_joins=True,
    )
    assert status == "JOINED_AND_READY"
    assert preflight.calls == [
        ("https://t.me/community/406", "CHANNEL_COMMENT"),
        ("https://t.me/community/406", "CHANNEL_COMMENT"),
    ]
    assert client.joins == 1
    assert client.disconnected
    saved = store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)
    assert len(saved) == 1 and saved[0]["status"] == "JOIN_ATTEMPTED"
    # A second action can reuse existing membership without a new join.
    assert await service.ensure_ready(
        project_id=project, product_id=product, action=action,
        allow_community_joins=True,
    ) == "READY"
    assert client.joins == 1


@pytest.mark.asyncio
async def test_autojoin_without_scope_never_connects():
    store, project, product, action, client, preflight = fixture()
    service = TelegramAutonomousMembershipRecovery(
        store, preflight=preflight, restriction_checker=lambda *_args: None,
    )
    with pytest.raises(TelegramAutonomousJoinBlocked, match="AUTONOMOUS_JOIN_NOT_AUTHORIZED"):
        await service.ensure_ready(
            project_id=project, product_id=product,
            action=action, allow_community_joins=False,
        )
    assert client.joins == 0
    assert store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("policy,native", [(False, True), (True, False)])
async def test_unverified_commercial_rules_or_native_evidence_stops_join(policy, native):
    store, project, product, action, client, preflight = fixture(
        policy=policy, native=native
    )
    service = TelegramAutonomousMembershipRecovery(
        store, preflight=preflight, restriction_checker=lambda *_args: None,
    )
    with pytest.raises(TelegramAutonomousJoinBlocked):
        await service.ensure_ready(
            project_id=project, product_id=product,
            action=action, allow_community_joins=True,
        )
    assert client.joins == 0


@pytest.mark.asyncio
async def test_approved_action_on_currently_suitable_peer_survives_map_rotation():
    store, project, product, action, client, preflight = fixture(mode="STANDALONE_POST")
    client.joined = True
    snapshot = store.get("audience_distribution_map", str(product))["opportunities"][0]
    snapshot["metadata"].pop("group_evidence_version")
    store.put("audience_distribution_opportunity", str(action.opportunity_id), snapshot)
    store.delete("audience_distribution_map", str(product))
    service = TelegramAutonomousMembershipRecovery(store, preflight=preflight)
    assert await service.ensure_ready(
        project_id=project, product_id=product, action=action, allow_community_joins=False,
    ) == "READY"
    assert not client.joins


@pytest.mark.asyncio
@pytest.mark.parametrize("joined", [False, True])
async def test_approved_group_action_cannot_bypass_new_disqualification(joined):
    store, project, product, action, client, preflight = fixture(mode="GROUP_REPLY", register_group=False)
    client.joined = joined
    TelegramCommunityRegistry(store).upsert(
        product_id=product, canonical_key="telegram:456:community",
        title="Example group", url="https://t.me/community", kind="GROUP",
        metadata={**_quality_evidence(), "member_count": 5, "handle": "community",
                  "telegram_entity_id": 456, "audience_decision": "CONFIRMED",
                  "native_research_status": "VERIFIED"},
    )
    service = TelegramAutonomousMembershipRecovery(store, preflight=preflight)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="GROUP_SUITABILITY_NOT_VERIFIED"):
        await service.ensure_ready(
            project_id=project, product_id=product, action=action, allow_community_joins=True,
        )
    assert client.joins == 0


@pytest.mark.asyncio
async def test_group_standalone_root_uses_exact_group_entity():
    store, project, product, action, client, preflight = fixture(
        mode="STANDALONE_POST",
    )
    service = TelegramAutonomousMembershipRecovery(
        store, preflight=preflight, restriction_checker=lambda *_args: None,
    )
    assert await service.ensure_ready(
        project_id=project, product_id=product,
        action=action, allow_community_joins=True,
    ) == "JOINED_AND_READY"
    assert client.joins == 1


@pytest.mark.asyncio
async def test_group_reply_uses_native_message_target_without_other_posts():
    store, project, product, action, client, preflight = fixture(mode="GROUP_REPLY")
    service = TelegramAutonomousMembershipRecovery(
        store, preflight=preflight, restriction_checker=lambda *_args: None,
    )
    assert await service.ensure_ready(
        project_id=project, product_id=product,
        action=action, allow_community_joins=True,
    ) == "JOINED_AND_READY"
    assert preflight.calls[-1][0] == "https://t.me/community/24"


@pytest.mark.asyncio
async def test_known_ban_or_restricted_target_never_joins():
    store, project, product, action, client, preflight = fixture()
    service = TelegramAutonomousMembershipRecovery(
        store, preflight=preflight,
        restriction_checker=lambda *_args: {"reason": "ACCOUNT_BANNED"},
    )
    with pytest.raises(TelegramAutonomousJoinBlocked, match="KNOWN_ACCOUNT"):
        await service.ensure_ready(
            project_id=project, product_id=product,
            action=action, allow_community_joins=True,
        )
    assert client.joins == 0


@pytest.mark.asyncio
async def test_native_linked_group_id_drift_blocks_without_consuming_a_join(monkeypatch):
    async def mismatched(client, _entity):
        return TelegramCommentAccess(
            status="JOIN_REQUIRED", linked_chat_id=99999,
            _linked_entity=client.linked,
        )
    monkeypatch.setattr(module, "preflight_comment_access", mismatched)
    store, project, product, action, client, preflight = fixture()
    service = TelegramAutonomousMembershipRecovery(
        store, preflight=preflight, restriction_checker=lambda *_args: None,
    )
    with pytest.raises(TelegramAutonomousJoinBlocked, match="LINKED_DISCUSSION_CHANGED"):
        await service.ensure_ready(
            project_id=project, product_id=product,
            action=action, allow_community_joins=True,
        )
    assert client.joins == 0
    assert store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS) == []
    with pytest.raises(TelegramAutonomousJoinBlocked, match="LINKED_DISCUSSION_CHANGED"):
        await service.ensure_ready(
            project_id=project, product_id=product,
            action=action, allow_community_joins=True,
        )
    assert client.joins == 0


@pytest.mark.asyncio
async def test_approved_action_required_even_with_scope():
    store, project, product, action, client, preflight = fixture()
    action = action.model_copy(update={"status": DistributionActionStatus.PREPARED})
    service = TelegramAutonomousMembershipRecovery(store, preflight=preflight)
    with pytest.raises(TelegramAutonomousJoinBlocked, match="ACTION_NOT_APPROVED"):
        await service.ensure_ready(
            project_id=project, product_id=product,
            action=action, allow_community_joins=True,
        )
    assert not preflight.calls
