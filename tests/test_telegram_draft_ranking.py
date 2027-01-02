"""Rank manual group drafts and comments in the same regular preparation turn."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_telegram_group_review_end_to_end import (
    ACCOUNT_ID,
    DRAFT_TEXT,
    GROUP_URL,
    _saved_group,
    _saved_project,
)

from app.action_drafting import DistributionContentDraft, distribution_action_drafting_service
from app.audience_intelligence_service import AUDIENCE_MAP_NAMESPACE, AUDIENCE_OPPORTUNITY_NAMESPACE
from app.autonomous_controlled_growth import autonomous_controlled_growth_sweep_service
from app.autonomous_opportunity_refresh import AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.distribution_control_plane_schemas import (
    CampaignSlotCreateRequest,
    DistributionIdentityCreateRequest,
)
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_growth_manager_service import distribution_growth_manager_service
from app.distribution_play_service import distribution_play_service
from app.distribution_schemas import AudienceDistributionMapView, DistributionOpportunityView
from app.main import app
from app.runtime_store import get_runtime_store
from app.telegram_autonomous_membership_recovery import TelegramAutonomousMembershipRecovery
from app.telegram_client_governance import CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE
from app.telegram_client_publishing import customer_telegram_client_publish_service
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_group_format import choose_group_format
from app.telegram_opportunity_preflight import (
    TelegramOpportunityPreflightResult,
    TelegramOpportunityPreflightService,
)

CHANNEL = "https://t.me/fixture_ranked_channel"
POST = f"{CHANNEL}/123"
QUESTION = "Какие форматы встреч вы предпочитаете и почему?"


@pytest.fixture
def mixed(monkeypatch):
    store = get_runtime_store()
    with TestClient(app) as client:
        project, product = _saved_project(store, client)
        # This ranking scenario deliberately has room for both ranked targets.
        grant = store.get(CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project))
        store.put(CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project), {
            **grant, "max_publishes_per_day": 2,
        })
        identity = distribution_control_plane_service.create_identity(DistributionIdentityCreateRequest(
            platform="TELEGRAM", theme="Community conversations", language="ru",
            public_positioning="Comments in relevant communities",
            profile_config={"customer_project_id": str(project), "publisher_mode": "CLIENT_OWNED",
                            "telegram_user_id": ACCOUNT_ID, "rollout_scope": "CHANNEL_COMMENT_ONLY"},
            allowed_opportunity_kinds=["CHANNEL"], allowed_actions=["COMMENT"],
        ))
        slot = distribution_control_plane_service.create_campaign_slot(product.id, CampaignSlotCreateRequest(
            distribution_identity_id=identity.id, status="ACTIVE",
            metadata={"customer_project_id": str(project)},
        ))
        group = _saved_group(store, project, product)
        checked = group.metadata["source_checked_at"]
        channel = DistributionOpportunityView(
            id=uuid4(), icp_id=group.icp_id, platform="TELEGRAM", kind="CHANNEL",
            title="Synthetic channel", canonical_key="telegram:991111:community",
            url=CHANNEL, relevance_score=72,
            metadata={
                **group.metadata,
                "handle": "fixture_ranked_channel", "telegram_entity_id": 991111,
                "action_target_specific": True, "action_target_mode": "CHANNEL_COMMENT",
                "action_target_url": POST, "surface_capabilities": {"comment": "AVAILABLE"},
                "publisher_participation_preflight": {
                    "status": "READY", "handle": "fixture_ranked_channel", "checked_at": checked,
                    "action_target_mode": "CHANNEL_COMMENT", "post_id": 123,
                },
                "recent_context": [{"url": POST, "message_id": 123, "text": QUESTION,
                                    "published_at": checked}],
            },
        )

        def plan(*opportunities, sender=identity):
            mapping = AudienceDistributionMapView(
                product_id=product.id, product_revision_id=product.revision_id, top_icp_count=1,
                opportunity_count=len(opportunities), opportunities=list(opportunities),
            )
            store.put(AUDIENCE_MAP_NAMESPACE, str(product.id), mapping.model_dump(mode="json"))
            for row in opportunities:
                store.put(AUDIENCE_OPPORTUNITY_NAMESPACE, str(row.id), row.model_dump(mode="json"))
            return distribution_play_service.generate(
                product, mapping, identities=[sender], campaign_slots=[slot],
            )

        async def compose(*, target, **_):
            return DistributionContentDraft(
                context_text=target.context_text, content_text=DRAFT_TEXT, rationale="Synthetic draft",
            )

        composer = AsyncMock(side_effect=compose)
        monkeypatch.setattr(distribution_action_drafting_service._composer, "compose", composer)
        ready = TelegramOpportunityPreflightResult("READY")
        access = AsyncMock(return_value=ready)
        monkeypatch.setattr(TelegramOpportunityPreflightService, "check_target", access)
        monkeypatch.setattr(
            TelegramOpportunityPreflightService, "check_community", AsyncMock(return_value=ready),
        )
        publish = AsyncMock(side_effect=AssertionError("No send during draft ranking"))
        join = AsyncMock(side_effect=AssertionError("No join during draft ranking"))
        monkeypatch.setattr(customer_telegram_client_publish_service._transport, "publish", publish)
        monkeypatch.setattr(TelegramAutonomousMembershipRecovery, "_join_and_recheck", join)

        def sweep():
            result = asyncio.run(autonomous_controlled_growth_sweep_service.run_once(product_id=product.id))
            assert result.executed_count == 0
            return result

        yield SimpleNamespace(
            store=store, plan=plan, product=product, identity=identity, group=group, channel=channel,
            project=project,
            sweep=sweep, composer=composer, access=access,
            queue=lambda: client.get(f"/customer/workspace/{project}/community-actions").json(),
            rank=lambda **kwargs: distribution_growth_manager_service.portfolio(
                product.id, allowed_actions=["COMMENT", "REPLY", "STANDALONE_POST"], **kwargs,
            ).items,
        )
        publish.assert_not_awaited()
        join.assert_not_awaited()


@pytest.mark.parametrize("score,first,second", [
    (99, "STANDALONE_POST", "COMMENT"),
    (55, "COMMENT", "STANDALONE_POST"),
])
def test_group_competes_before_cap_then_other_target_gets_next_turn(mixed, score, first, second):
    m = mixed
    group = m.group.model_copy(update={"relevance_score": score})
    m.plan(group, m.channel)
    # Execution portfolios must never include a review-only plan.
    assert [item.play.action_type for item in m.rank()] == ["COMMENT"]
    [winner] = m.rank(include_telegram_review_drafts=True, max_items=1)
    assert winner.play.action_type == first
    for index, expected in enumerate((first, second), start=1):
        [decision] = m.sweep().decisions
        assert (decision.action_type, decision.outcome) == (expected, "WAITING_APPROVAL")
        assert m.composer.await_count == index
        row = next(item for item in m.queue() if item["action_type"] == expected)
        if expected == "STANDALONE_POST":
            assert row["review_only"] and not row["review_publish_allowed"]
            assert row["target_url"] == GROUP_URL
    m.plan(*(row.model_copy(update={"id": uuid4()}) for row in (group, m.channel)))
    assert m.sweep().decisions[0].outcome == "SKIPPED"
    assert m.composer.await_count == 2


def test_human_reservations_and_mandate_exclusions_apply_before_ranking(mixed):
    m = mixed
    generation = m.plan(m.group, m.channel)
    group = next(play for play in generation.plays if play.action_type == "STANDALONE_POST")
    for exclusions in ({"excluded_play_ids": {group.id}},
                       {"excluded_telegram_opportunity_ids": {group.opportunity_id}}):
        items = m.rank(include_telegram_review_drafts=True, max_items=1, **exclusions)
        assert [item.play.action_type for item in items] == ["COMMENT"]
    items = distribution_growth_manager_service.portfolio(
        m.product.id, include_telegram_review_drafts=True, allowed_actions=["COMMENT"],
    ).items
    assert [item.play.action_type for item in items] == ["COMMENT"]


def test_policy_change_after_ranking_cannot_make_blocked_group_executable(mixed, monkeypatch):
    m = mixed
    m.plan(m.group)
    original = distribution_growth_manager_service.portfolio

    def change_policy(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs.get("include_telegram_review_drafts"):
            [candidate] = result.items
            assert candidate.play.status == "BLOCKED"
            key = str(m.project)
            project = m.store.get(CUSTOMER_PROJECT_NAMESPACE, key)
            m.store.put(CUSTOMER_PROJECT_NAMESPACE, key, {**project, "telegram_review_policy": "AUTOMATIC"})
        return result

    with monkeypatch.context() as during_sweep:
        during_sweep.setattr(distribution_growth_manager_service, "portfolio", change_policy)
        assert m.sweep().decisions[0].outcome == "SKIPPED"
    assert not m.rank(include_telegram_review_drafts=True)
    m.composer.assert_not_awaited()


def test_no_second_generation_after_uncertain_writer_failure(mixed):
    m = mixed
    m.plan(m.group.model_copy(update={"relevance_score": 55}), m.channel)
    m.composer.side_effect = RuntimeError("Unknown writer outcome")
    [decision] = m.sweep().decisions
    assert (decision.action_type, decision.outcome) == ("COMMENT", "ERROR")
    m.composer.assert_awaited_once()
    assert m.queue() == []


def test_channel_access_failure_yields_turn_to_group_before_writing(mixed):
    m = mixed
    m.plan(m.group.model_copy(update={"relevance_score": 55}), m.channel)
    m.access.return_value = TelegramOpportunityPreflightResult("NO_WRITE_ACCESS")
    result = m.sweep()
    assert [(d.action_type, d.outcome) for d in result.decisions] == [
        ("COMMENT", "BLOCKED"), ("STANDALONE_POST", "WAITING_APPROVAL"),
    ]
    m.composer.assert_awaited_once()
    assert m.composer.await_args.kwargs["target"].url == GROUP_URL


def test_expired_access_or_additional_policy_blocker_excludes_group(mixed):
    m = mixed
    m.plan(m.group, m.channel)
    key = str(m.product.id)
    refresh = m.store.get(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, key)
    m.store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, key, {
        **refresh, "next_attempt_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
    })
    assert [item.play.action_type for item in m.rank(include_telegram_review_drafts=True)] == ["COMMENT"]
    m.store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, key, refresh)
    plan = m.store.get("distribution_play_generation", key)
    for play in plan["plays"]:
        if play["status"] == "BLOCKED":
            play["blockers"].append("Community policy disallows participation")
    m.store.put("distribution_play_generation", key, plan)
    assert [item.play.action_type for item in m.rank(include_telegram_review_drafts=True)] == ["COMMENT"]


def test_one_ranked_group_across_segments_and_exact_question_reply(mixed):
    m = mixed
    group = m.group
    checked = group.metadata["source_checked_at"]
    message = {"url": f"{GROUP_URL}/42", "message_id": 42, "text": QUESTION, "published_at": checked}
    refreshed = (datetime.fromisoformat(checked) + timedelta(milliseconds=1)).isoformat()
    native = {**group.metadata, "recent_context": [message], "source_checked_at": refreshed}
    TelegramCommunityRegistry(m.store).upsert(
        product_id=m.product.id, canonical_key=group.canonical_key, title=group.title,
        url=GROUP_URL, kind="GROUP", metadata=native,
    )
    metadata = choose_group_format(native, GROUP_URL, now=datetime.now(UTC))
    assert metadata["action_target_mode"] == "GROUP_REPLY"
    metadata["publisher_participation_preflight"] = {
        **native["publisher_participation_preflight"], "action_target_mode": "GROUP_REPLY", "post_id": 42,
    }
    group = group.model_copy(update={"metadata": metadata, "relevance_score": 99})
    other = group.model_copy(update={"id": uuid4(), "icp_id": uuid4(), "relevance_score": 94})
    m.plan(group, other, m.channel)
    items = m.rank(include_telegram_review_drafts=True, max_items=2)
    assert [item.play.action_type for item in items] == ["REPLY", "COMMENT"]
    assert items[0].play.status == "BLOCKED"
    assert items[0].play.opportunity_id == group.id
    [decision] = m.sweep().decisions
    assert (decision.action_type, decision.outcome) == ("REPLY", "WAITING_APPROVAL")
    [draft] = m.queue()
    assert draft["target_url"] == message["url"] and draft["review_only"]
    assert not draft["review_publish_allowed"]
    m.composer.assert_awaited_once()


def test_worker_uses_only_preflighted_mode_even_when_both_group_plays_are_ready(mixed):
    m = mixed
    sender = m.identity.model_copy(update={
        "eligibility": {**m.identity.eligibility,
            "allowed_opportunity_kinds": ["GROUP"], "allowed_actions": ["STANDALONE_POST", "REPLY"],
        },
    })
    # Simulate a retained plan from before format selection was enforced.
    m.plan(m.group, sender=sender)
    plan = m.store.get("distribution_play_generation", str(m.product.id))
    for play in plan["plays"]:
        if play["action_type"] == "REPLY":
            if play["status"] != "READY":
                plan["ready_count"] += 1
                plan["blocked_count"] -= 1
            play.update(status="READY", blockers=[], selected_identity_id=str(sender.id), priority_score=100)
    m.store.put("distribution_play_generation", str(m.product.id), plan)
    assert sorted(item.play.action_type for item in m.rank()) == ["REPLY", "STANDALONE_POST"]
    [candidate] = m.rank(exclude_processed_telegram_targets=True)
    assert candidate.play.action_type == "STANDALONE_POST"
