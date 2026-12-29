"""Exercise the saved-group path through the regular worker and owner queue."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from fastapi.testclient import TestClient
from telethon.tl.types import Channel

from app.action_drafting import DistributionContentDraft, distribution_action_drafting_service
from app.audience_intelligence_service import AUDIENCE_MAP_NAMESPACE, AUDIENCE_OPPORTUNITY_NAMESPACE
from app.autonomous_controlled_growth import autonomous_controlled_growth_sweep_service
from app.autonomous_opportunity_refresh import AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE
from app.autonomy_schemas import GrowthMandateUpsertRequest
from app.autonomy_service import growth_mandate_service
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_live_opportunities import CustomerLiveOpportunityService, CustomerLiveOpportunityUpsert
from app.customer_schemas import CustomerPreviewRequest
from app.distribution_control_plane_schemas import (
    CampaignSlotCreateRequest,
    DistributionIdentityCreateRequest,
)
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_execution_schemas import DistributionExperimentView
from app.distribution_execution_service import distribution_execution_service
from app.distribution_play_service import distribution_play_service
from app.distribution_schemas import (
    AudienceDistributionMapView,
    DistributionActionView,
    DistributionOpportunityView,
)
from app.main import app
from app.product_intake import PRODUCT_INTAKE_NAMESPACE, product_intake_service
from app.runtime_store import get_runtime_store
from app.schemas import ProductProfileView
from app.telegram_client_governance import CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE
from app.telegram_client_publishing import (
    CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE,
    customer_telegram_client_publish_service,
)
from app.telegram_client_publishing_impl import TelegramPublishTarget, TelethonClientPublishTransport
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_opportunity_preflight import (
    TelegramOpportunityPreflightResult,
    TelegramOpportunityPreflightService,
)
from app.telegram_sender_formats import LEGACY_SOURCE, reconcile_reviewed_sender

GROUP_URL = "https://t.me/fixture_review_group"
GROUP_CONTEXT = "Здесь обсуждают тематические встречи и знакомятся с участниками сообщества."
DRAFT_TEXT = "Какие форматы встреч вам интереснее: спокойное знакомство или вечер с общей темой?"
ACCOUNT_ID = 100042


def _saved_project(store, client):
    description = "AI FemDom companion for people looking for interactive roleplay conversations."
    preview = customer_funnel_service.create_preview(CustomerPreviewRequest(brief=description, budget_usd=10))
    response = client.post("/customer/account/register", json={
        "email": f"{uuid4().hex}@example.test",
        "password": "synthetic-owner-42",
        "project_id": str(preview.project_id),
        "customer_token": preview.customer_token,
    })
    assert response.status_code == 200

    product = ProductProfileView(
        id=uuid4(), input_brief=description, name="Synthetic AI FemDom", description=description,
        problem_or_desire="Interactive roleplay", value_proposition="A roleplay companion",
        usp=None, use_cases=["Roleplay chat"], market="Russian-speaking", language="ru",
        price=None, pricing_model=None, goal="Acquire first customers", budget=10, max_cac=None,
        allowed_channels=["Telegram"], constraints=[], known_audience=["Roleplay community"],
        known_competitors=[], reference_links=["https://example.test/companion"], assumptions=[],
        contradictions=[], status="DRAFT",
    )
    store.put(PRODUCT_INTAKE_NAMESPACE, str(product.id), {
        "product": product.model_dump(mode="json"), "brief": description,
        "reference_links": product.reference_links,
    })
    product_intake_service.confirm(product.id)
    product = product_intake_service.get_product(product.id)

    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id))
    project.update({
        "product_id": str(product.id), "status": "RESEARCH_READY",
        "research_state": "READY", "launch_unlocked": True,
        "channel_preferences": {"TELEGRAM": "AUTO"},
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
        "telegram_review_policy": "REQUIRE_APPROVAL",
    })
    store.put(CUSTOMER_PROJECT_NAMESPACE, str(preview.project_id), project)
    connected_at = datetime.now(UTC) - timedelta(days=2)
    session = f"CUSTOMER_TELEGRAM_SESSION_{uuid4().hex}"
    store.put("provider_secret", session, {"reference": session, "ciphertext": "synthetic"})
    store.put(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, str(preview.project_id), {
        "project_id": str(preview.project_id), "status": "ACTIVE", "telegram_user_id": ACCOUNT_ID,
        "display_name": "Synthetic account", "username": "fixture_publisher",
        "secret_reference": session,
        "connected_at": connected_at.isoformat(), "last_verified_at": connected_at.isoformat(),
    })
    store.put(CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(preview.project_id), {
        "project_id": str(preview.project_id), "status": "ENABLED", "max_publishes_per_day": 1,
        "allow_community_joins": False, "authorized_at": connected_at.isoformat(),
    })
    growth_mandate_service.upsert(product.id, GrowthMandateUpsertRequest(
        total_budget_cap=10, max_autonomous_spend_per_experiment=0, max_autonomous_spend_per_day=0,
        max_concurrent_running_experiments=2, allowed_platforms=["TELEGRAM"],
        allowed_actions=["COMMENT", "REPLY", "STANDALONE_POST"], autonomous_prepare=True,
        autonomous_approve=True,
    ))
    return preview.project_id, product


def _saved_group(store, project_id, product):
    checked_at = datetime.now(UTC) - timedelta(minutes=1)
    metadata = {
        "handle": "fixture_review_group", "telegram_entity_id": 991042, "about": GROUP_CONTEXT,
        "product_revision_id": product.revision_id, "native_research_status": "VERIFIED",
        "community_fit_pass": True, "registry_confirmed": True, "audience_decision": "CONFIRMED",
        "research_audience_status": "DIRECT_CONFIRMED", "access_state": "PUBLIC",
        "member_count": 90, "group_evidence_version": 1, "surface_kind": "GROUP",
        "recent_context": [{"message_id": 8, "text": "The next meetup is in our new venue",
                            "published_at": (checked_at - timedelta(hours=1)).isoformat()}],
        "source_checked_at": checked_at.isoformat(),
        "research_last_native_checked_at": checked_at.isoformat(),
        "actionability": "NEEDS_PREFLIGHT", "action_target_mode": "STANDALONE_POST",
        "action_target_url": GROUP_URL, "action_target_specific": False,
        "surface_capabilities": {"standalone_post": "AVAILABLE", "reply": "AVAILABLE"},
        "publisher_participation_preflight": {
            "status": "READY", "handle": "fixture_review_group", "checked_at": checked_at.isoformat(),
            "action_target_mode": "STANDALONE_POST",
        },
        "community_commercial_rules": {"status": "UNVERIFIED"},
        "semantic_audience_fit": {"verdict": "DIRECT", "confidence": 0.98},
    }
    opportunity = DistributionOpportunityView(
        id=uuid4(), icp_id=uuid4(), platform="TELEGRAM", kind="GROUP", title="Synthetic Telegram group",
        canonical_key="telegram:991042:community", url=GROUP_URL, relevance_score=87, metadata=metadata,
    )
    TelegramCommunityRegistry(store).upsert(
        product_id=product.id, canonical_key=opportunity.canonical_key, title=opportunity.title,
        url=GROUP_URL, kind="GROUP", metadata=metadata,
    )
    store.put("telegram_publisher_access", f"{project_id}:fixture_review_group", {
        "project_id": str(project_id), "community_handle": "fixture_review_group",
        "publisher_account_key": TelegramCommunityRestrictionMemory.account_key_from_user_id(ACCOUNT_ID),
        "status": "READY", "group_message_free": True, "checked_at": checked_at.isoformat(),
    })
    store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product.id), {
        "product_id": str(product.id), "status": "REFRESHED",
        "telegram_preflight_project_id": str(project_id),
        "attempted_at": (checked_at - timedelta(seconds=1)).isoformat(),
        "last_success_at": (checked_at + timedelta(seconds=1)).isoformat(),
        "next_attempt_at": (checked_at + timedelta(hours=6)).isoformat(),
        "telegram_preflight_ready": 1,
    })
    CustomerLiveOpportunityService(store).upsert(project_id, CustomerLiveOpportunityUpsert(
        source="RESEARCH", platform="TELEGRAM", kind="STANDALONE_POST", title=opportunity.title,
        url=GROUP_URL, rationale="The verified group discusses the project's target topic.",
        recommended_action="Prepare a standalone message for review", publishability="READY",
        discovered_at=checked_at, last_checked_at=checked_at, expires_at=checked_at + timedelta(days=1),
        metadata={"handle": "fixture_review_group", "action_target_mode": "STANDALONE_POST"},
    ))
    return opportunity


def _save_plan_generation(store, product, opportunity, identity, slot):
    mapping = AudienceDistributionMapView(
        product_id=product.id, product_revision_id=product.revision_id,
        top_icp_count=1, opportunity_count=1, opportunities=[opportunity],
    )
    store.put(AUDIENCE_MAP_NAMESPACE, str(product.id), mapping.model_dump(mode="json"))
    store.put(AUDIENCE_OPPORTUNITY_NAMESPACE, str(opportunity.id), opportunity.model_dump(mode="json"))
    return distribution_play_service.generate(product, mapping, identities=[identity], campaign_slots=[slot])


def _old_comment(store, product, identity, slot, *, approved):
    action_id, experiment_id, play_id, opportunity_id = [uuid4() for _ in range(4)]
    action = DistributionActionView(
        id=action_id, experiment_id=experiment_id, opportunity_id=opportunity_id,
        distribution_identity_id=identity.id, campaign_slot_id=slot.id, platform="TELEGRAM",
        action_type="COMMENT", status="APPROVED" if approved else "PREPARED",
        automation_level="ASSISTED", attribution_level="CAMPAIGN",
        target_url="https://t.me/fixture_old_channel/123", content_text="Ранее сохранённый комментарий.",
        operational_metadata={"distribution_play_id": str(play_id), "operator_confirmation_required": True},
        prepared_at=datetime.now(UTC) - timedelta(days=9),
    )
    experiment = DistributionExperimentView(
        id=experiment_id, product_id=product.id, distribution_play_id=play_id,
        opportunity_id=opportunity_id, action_id=action_id, status="APPROVED" if approved else "DRAFT",
        attribution_level="CAMPAIGN",
        tracking_url="https://example.test/tracking",
        referral_token="synthetic",
    )
    store.put("distribution_action", str(action_id), action.model_dump(mode="json"))
    store.put("distribution_experiment", str(experiment_id), experiment.model_dump(mode="json"))
    return action, experiment


def test_comment_only_account_gets_one_group_draft_in_real_review_queue(monkeypatch):
    monkeypatch.setitem(globals(), "ACCOUNT_ID", uuid4().int >> 80)
    store = get_runtime_store()
    with TestClient(app) as client:
        project_id, product = _saved_project(store, client)
        identity = distribution_control_plane_service.create_identity(DistributionIdentityCreateRequest(
            platform="TELEGRAM", theme="Synthetic Telegram account", language="ru",
            public_positioning="Comments in relevant communities",
            profile_config={"customer_project_id": str(project_id), "publisher_mode": "CLIENT_OWNED",
                            "telegram_user_id": ACCOUNT_ID, "rollout_scope": "CHANNEL_COMMENT_ONLY"},
            allowed_opportunity_kinds=["CHANNEL"], allowed_actions=["COMMENT"],
        ))
        slot = distribution_control_plane_service.create_campaign_slot(product.id, CampaignSlotCreateRequest(
            distribution_identity_id=identity.id, status="ACTIVE",
            metadata={"customer_project_id": str(project_id), "source": LEGACY_SOURCE},
        ))
        group = _saved_group(store, project_id, product)
        generation = _save_plan_generation(store, product, group, identity, slot)
        assert [(plan.action_type, plan.status) for plan in generation.plays if plan.status == "READY"] == [
            ("PAID_CAMPAIGN", "READY"),
        ]
        [group_plan] = [plan for plan in generation.plays if plan.action_type == "STANDALONE_POST"]
        assert group_plan.status == "BLOCKED"
        assert group_plan.blockers == ["A Partizan Distribution Identity is required"]
        old_history = [
            _old_comment(store, product, identity, slot, approved=approved) for approved in (False, True)
        ]
        queue_url = f"/customer/workspace/{project_id}/community-actions"
        queue_before = client.get(queue_url)
        assert queue_before.status_code == 200
        assert not any(row["review_queue_eligible"] for row in queue_before.json())
        assert len(queue_before.json()) == len(old_history)
        for archived in queue_before.json():
            assert archived["saved_from_previous_plan"]
            assert archived["review_blocker_code"] == "PREVIOUS_PLAN"
            assert not archived["review_preview_only"]
            assert archived["review_group_reason"] is None
            assert archived["content_text"] == old_history[0][0].content_text
            assert not archived["review_publish_allowed"]
        authorization = store.get(CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project_id))

        async def compose(*, product, play, opportunity, target, **kwargs):
            assert play.action_type == "STANDALONE_POST"
            assert target.url == GROUP_URL
            assert GROUP_CONTEXT in target.context_text
            return DistributionContentDraft(context_text=target.context_text, content_text=DRAFT_TEXT,
                                            rationale="A group-context review draft")

        composer = AsyncMock(side_effect=compose)
        monkeypatch.setattr(distribution_action_drafting_service._composer, "compose", composer)
        telegram = customer_telegram_client_publish_service
        native_send = AsyncMock(side_effect=AssertionError("Unexpected Telegram send"))
        monkeypatch.setattr(telegram._transport, "publish", native_send)
        native_access = AsyncMock(side_effect=AssertionError("Unexpected Telegram access check"))
        monkeypatch.setattr(TelegramOpportunityPreflightService, "check_community", native_access)
        monkeypatch.setattr(TelegramOpportunityPreflightService, "check_target", native_access)

        sweep = autonomous_controlled_growth_sweep_service
        result = asyncio.run(sweep.run_once(product_id=product.id))
        assert result.waiting_approval_count == 1, result.decisions
        assert result.executed_count == 0
        [decision] = result.decisions
        assert decision.outcome == "WAITING_APPROVAL"
        assert decision.play_id == group_plan.id
        assert decision.action_id is not None
        prepared = distribution_execution_service.get_plan(decision.action_id)
        assert prepared.action.status == "PREPARED"
        assert prepared.experiment.status == "DRAFT"
        assert distribution_play_service.find(product.id, group_plan.id) == group_plan

        response = client.get(queue_url)
        assert response.status_code == 200
        [draft] = [row for row in response.json() if row["review_queue_eligible"]]
        assert draft["action_id"] == str(prepared.action.id)
        assert draft["action_type"] == "STANDALONE_POST"
        assert draft["target_url"] == GROUP_URL
        assert draft["content_text"] == DRAFT_TEXT
        assert GROUP_CONTEXT in draft["context_text"]
        assert draft["review_only"] is True
        assert draft["review_publish_allowed"] is False
        assert draft["review_publish_blocker"]
        assert draft["review_blocker_code"] == "GROUP_IDENTITY_REQUIRED"
        assert draft["review_group_reason"] == "CHANNEL_COMMENTS_ONLY"
        assert draft["review_preview_only"] and draft["review_edit_allowed"]
        assert draft["review_access_status"] == "READY"
        assert draft["review_destination_title"] == group.title
        assert draft["review_sender_label"] == "@fixture_publisher"
        assert draft["review_sender_account_id"] == ACCOUNT_ID
        assert draft["review_access_checked_at"]

        connection_key = str(project_id)
        sender = store.get(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, connection_key)
        store.put(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, connection_key, {
            **sender, "telegram_user_id": ACCOUNT_ID + 1, "username": "different_account",
        })
        [changed] = [row for row in client.get(queue_url).json() if row["review_queue_eligible"]]
        assert changed["review_blocker_code"] == "TELEGRAM_ACCOUNT_CHANGED"
        assert changed["review_group_reason"] is None
        assert not changed["review_preview_only"]
        assert changed["review_sender_label"] is None
        assert changed["review_sender_account_id"] is None
        assert changed["review_access_checked_at"] is None
        assert changed["review_access_status"] is None
        assert changed["review_publish_allowed"] is False
        store.put(CUSTOMER_TELEGRAM_CONNECTION_NAMESPACE, connection_key, sender)

        publish_url = f"/customer/workspace/{project_id}/telegram/actions/{prepared.action.id}/publish"
        response = client.post(publish_url, json={
            "confirm_publish": True, "confirm_approval": True, "expected_target_url": GROUP_URL,
            "expected_content_text": DRAFT_TEXT, "expected_telegram_user_id": ACCOUNT_ID,
        })
        assert response.status_code == 409
        assert response.json()["detail"] == draft["review_publish_blocker"]
        response = client.post(f"/v1/distribution-actions/{prepared.action.id}/approve")
        assert response.status_code == 409
        assert response.json()["detail"] == draft["review_publish_blocker"]
        assert distribution_execution_service.get_action(prepared.action.id).status == "PREPARED"

        # Discovery ordinarily replaces both the play and opportunity ID.
        fresh_group = group.model_copy(update={"id": uuid4()})
        fresh = _save_plan_generation(store, product, fresh_group, identity, slot)
        assert all(plan.id != group_plan.id for plan in fresh.plays)
        again = asyncio.run(sweep.run_once(product_id=product.id))
        assert again.waiting_approval_count == again.executed_count == 0
        assert len(distribution_execution_service.list_experiments(product.id)) == len(old_history) + 1
        composer.assert_awaited_once()
        for action, experiment in old_history:
            assert distribution_execution_service.get_action(action.id) == action
            assert distribution_execution_service.get_experiment(experiment.id) == experiment

        response = client.get(queue_url)
        assert response.status_code == 200
        [retained] = [row for row in response.json() if row["review_queue_eligible"]]
        assert retained["action_id"] == str(prepared.action.id)
        assert retained["content_text"] == DRAFT_TEXT
        assert retained["review_blocker_code"] == "GROUP_IDENTITY_REQUIRED"
        assert retained["review_group_reason"] == "CHANNEL_COMMENTS_ONLY"
        assert retained["review_preview_only"] and not retained["review_publish_allowed"]

        assert store.get("distribution_identity", str(identity.id)) == identity.model_dump(mode="json")
        assert store.get("campaign_slot", str(slot.id)) == slot.model_dump(mode="json")
        assert store.get(CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project_id)) == authorization
        assert telegram.get_receipt(prepared.action.id) is None
        native_access.assert_not_awaited()
        native_send.assert_not_awaited()

        # Fresh discovery may grant the same account an executable plan for the
        # same peer, with new plan/opportunity IDs. Keep the customer's edits.
        assert reconcile_reviewed_sender(store, project_id, product, growth_mandate_service.get(product.id))
        authorized = distribution_control_plane_service.get_identity(identity.id)

        def current_review():
            return next(
                row for row in client.get(queue_url).json() if row["action_id"] == str(prepared.action.id)
            )

        # An updated profile alone does not assign its sender to the saved group plan.
        unassigned = current_review()
        assert unassigned["review_blocker_code"] == "GROUP_IDENTITY_REQUIRED"
        assert unassigned["review_group_reason"] == "PLAN_SENDER_MISSING"
        assert not unassigned["review_preview_only"] and not unassigned["review_publish_allowed"]
        refreshed = _save_plan_generation(store, product, fresh_group, authorized, slot)
        [current] = [p for p in refreshed.plays if p.status == "READY" and p.action_type == "STANDALONE_POST"]
        monkeypatch.setattr(telegram, "readiness_blocker", lambda: None)
        monkeypatch.setattr(telegram, "is_connected", lambda _: True)
        again = asyncio.run(sweep.run_once(product_id=product.id))
        assert not again.executed_count
        composer.assert_awaited_once()

        action_key = str(prepared.action.id)
        basis = store.get("distribution_action_basis", action_key)
        for revision, expected in (("previous", "GROUP_DRAFT_OUTDATED"), (None, "GROUP_PLAN_REQUIRED")):
            store.put("distribution_action_basis", action_key, {**basis, "product_revision_id": revision})
            previous = current_review()
            assert previous["review_blocker_code"] == expected
            assert previous["review_group_reason"] is None and not previous["review_preview_only"]
            assert not previous["review_publish_allowed"]
            assert previous["content_text"] == DRAFT_TEXT
        store.put("distribution_action_basis", action_key, basis)

        # A legacy draft can't be matched to a group using only the public handle.
        original = store.get("distribution_action", action_key)
        legacy = {**original, "operational_metadata": {
            **original["operational_metadata"], "telegram_draft_entity_id": None,
        }}
        store.put("distribution_action", action_key, legacy)
        prior = store.get(AUDIENCE_OPPORTUNITY_NAMESPACE, str(group.id))
        store.delete(AUDIENCE_OPPORTUNITY_NAMESPACE, str(group.id))
        unverified = current_review()
        assert unverified["review_blocker_code"] == "GROUP_TARGET_UNVERIFIED"
        assert not unverified["review_publish_allowed"]
        assert unverified["review_access_status"] is None
        store.put(AUDIENCE_OPPORTUNITY_NAMESPACE, str(group.id), prior)
        store.put("distribution_action", action_key, original)

        saved_refresh = store.get(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product.id))
        store.put(
            AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE,
            str(product.id),
            {
                **saved_refresh,
                "next_attempt_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
            },
        )
        expired = current_review()
        assert not expired["review_publish_allowed"]
        assert expired["review_blocker_code"] == "WAITING_FOR_GROUP_ACCESS"
        assert expired["review_group_reason"] is None and not expired["review_preview_only"]
        assert expired["review_access_status"] == "READY"
        store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product.id), saved_refresh)
        # Reassignment of the public @handle to another peer invalidates the old text's destination.
        changed = fresh_group.model_copy(
            update={"metadata": {**fresh_group.metadata, "telegram_entity_id": 990099}}
        )
        _save_plan_generation(store, product, changed, authorized, slot)
        reassigned = current_review()
        assert not reassigned["review_publish_allowed"]
        assert reassigned["review_blocker_code"] == "GROUP_TARGET_CHANGED"
        assert reassigned["review_access_status"] is None
        assert reassigned["review_access_checked_at"] is None
        restored = _save_plan_generation(store, product, fresh_group, authorized, slot)
        [current] = [p for p in restored.plays if p.status == "READY" and p.action_type == "STANDALONE_POST"]
        review = current_review()
        assert review["review_publish_allowed"], review["review_publish_blocker"]
        assert review["review_blocker_code"] is None
        assert not review["review_preview_only"] and review["review_group_reason"] is None
        assert review["review_sender_account_id"] == ACCOUNT_ID
        # Existing English group, Russian draft, both languages permitted in the same product.
        # The group language still governs this opener. The owner can fix or skip it.
        saved_intake = store.get("product_intake", str(product.id))
        store.put("product_intake", str(product.id), {
            **saved_intake, "product": {**saved_intake["product"], "telegram_search_languages": ["ru", "en"]},
        })
        blocked = current_review()
        assert blocked["review_queue_eligible"] and blocked["review_edit_allowed"]
        assert not blocked["review_publish_allowed"] and not blocked["review_preview_only"]
        assert blocked["review_blocker_code"] == "TELEGRAM_LANGUAGE_MISMATCH"
        # An exact confirmation from a stale browser tab must not bind, approve or send it.
        denied = client.post(publish_url, json={
            "confirm_publish": True, "confirm_approval": True, "expected_target_url": GROUP_URL,
            "expected_content_text": DRAFT_TEXT, "expected_telegram_user_id": ACCOUNT_ID,
        })
        assert denied.status_code == 409
        assert denied.json()["detail"] == blocked["review_publish_blocker"]
        assert distribution_execution_service.get_action(prepared.action.id) == prepared.action
        assert telegram.get_receipt(prepared.action.id) is None
        native_access.assert_not_awaited()
        native_send.assert_not_awaited()
        store.put("product_intake", str(product.id), saved_intake)
        assert current_review()["review_publish_allowed"]
        owner_text = "Вот исправленный владельцем текст для отправки в выбранную группу."
        assert (
            client.patch(
                publish_url.removesuffix("/publish") + "/draft",
                json={
                    "expected_content_text": DRAFT_TEXT,
                    "expected_target_url": GROUP_URL,
                    "edited_text": owner_text,
                },
            ).status_code
            == 200
        )
        confirmed = dict(
            confirm_publish=True,
            confirm_approval=True,
            expected_target_url=GROUP_URL,
            expected_content_text=owner_text,
            expected_telegram_user_id=ACCOUNT_ID,
        )
        assert (
            client.post(publish_url, json={**confirmed, "expected_content_text": DRAFT_TEXT}).status_code
            == 409
        )
        assert client.post(publish_url, json={**confirmed, "confirm_approval": False}).status_code == 409
        assert (
            client.post(
                publish_url, json={**confirmed, "expected_telegram_user_id": ACCOUNT_ID + 1}
            ).status_code
            == 409
        )
        native_access.assert_not_awaited()

        check_group = AsyncMock(
            return_value=TelegramOpportunityPreflightResult(
                status="NO_WRITE_ACCESS",
                handle="fixture_review_group",
                action_target_mode="STANDALONE_POST",
            )
        )
        monkeypatch.setattr(TelegramOpportunityPreflightService, "check_target", check_group)
        assert client.post(publish_url, json=confirmed).status_code == 409
        assert distribution_execution_service.get_action(prepared.action.id).distribution_identity_id is None
        check_group.return_value = TelegramOpportunityPreflightResult(
            status="READY",
            handle="fixture_review_group",
            action_target_mode="STANDALONE_POST",
        )
        publisher = AsyncMock(
            return_value={
                "action_id": prepared.action.id,
                "outcome": "EXECUTED",
                "message": "Synthetic delivery",
                "created_at": datetime.now(UTC),
            }
        )
        original_publish = telegram.publish
        monkeypatch.setattr(telegram, "publish", publisher)
        sent = client.post(publish_url, json=confirmed)
        assert sent.status_code == 200, sent.text
        approved = distribution_execution_service.get_plan(prepared.action.id)
        assert approved.action.content_text == owner_text
        assert approved.action.status == "APPROVED"
        assert approved.action.distribution_identity_id == authorized.id
        assert approved.action.opportunity_id == current.opportunity_id
        assert approved.experiment.distribution_play_id == current.id
        assert approved.experiment.id == prepared.experiment.id
        publisher.assert_awaited_once()
        composer.assert_awaited_once()

        # An approved action can be retried after a send failure. Revoke group
        # eligibility after approval without altering the plan or the saved text.
        distribution_control_plane_service._persist_identity(identity)
        assert not current_review()["review_publish_allowed"]
        assert client.post(publish_url, json=confirmed).status_code == 409
        publisher.assert_awaited_once()


        # Telegram may accept the send before the transport loses the response.
        # An explicit retry returns a conflict and never dispatches a second time.
        distribution_control_plane_service._persist_identity(authorized)
        monkeypatch.setattr(telegram, "publish", original_publish)
        monkeypatch.setattr(telegram._secret_store, "get", lambda _: "synthetic-session")
        ambiguous = AsyncMock(side_effect=TimeoutError("Transport acknowledgement lost"))
        monkeypatch.setattr(telegram._transport, "publish", ambiguous)
        uncertain = client.post(publish_url, json=confirmed)
        assert uncertain.status_code == 200, uncertain.text
        assert uncertain.json()["outcome"] == "IN_PROGRESS"
        assert uncertain.json()["metadata"]["delivery_unconfirmed"]
        retry = client.post(publish_url, json={**confirmed, "retry": True})
        assert retry.status_code == 409 and "reconcile" in retry.text
        ambiguous.assert_awaited_once()
        actual = ambiguous.await_args.kwargs
        assert actual["text"] == owner_text
        assert actual["target"].literal_review_text


def test_reviewed_group_text_reaches_telethon_verbatim(monkeypatch):
    transport = TelethonClientPublishTransport()
    entity = MagicMock(spec=Channel)
    entity.id = 991042
    entity.megagroup = True
    message = SimpleNamespace(id=32, date=datetime.now(UTC), peer_id=None)
    client = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
        get_entity=AsyncMock(return_value=entity), send_message=AsyncMock(return_value=message),
    )
    monkeypatch.setattr(transport, "_client", lambda _: client)
    text = "Keep **these** and [this text](https://example.test/) verbatim."
    target = TelegramPublishTarget("fixture_review_group", None, expected_source_community_id=entity.id,
                                  literal_review_text=True)
    from app.distribution_types import DistributionActionType

    asyncio.run(transport.publish(session="test-only", target=target,
                                  action_type=DistributionActionType.STANDALONE_POST, text=text))
    client.send_message.assert_awaited_once_with(entity, text, parse_mode=None)
