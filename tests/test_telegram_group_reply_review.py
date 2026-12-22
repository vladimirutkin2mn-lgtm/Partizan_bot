"""Exact-message previews for a sender without group publishing permissions."""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import test_telegram_group_review_end_to_end as fixture
from fastapi.testclient import TestClient
from test_telegram_group_draft_scope import CHECK, GROUP, NOW
from test_telegram_group_draft_scope import candidate as candidate  # noqa: F401
from test_telegram_group_review_end_to_end import (
    GROUP_URL,
    _save_plan_generation,
    _saved_group,
    _saved_project,
)
from test_telegram_writer_v18 import Recorder

from app.action_drafting import (
    ActionTargetSelector,
    DistributionContentDraft,
    distribution_action_drafting_service,
)
from app.action_preparation_basis import content_fingerprint
from app.autonomous_controlled_growth import autonomous_controlled_growth_sweep_service
from app.config import get_settings
from app.customer_live_opportunities import CustomerLiveOpportunityService
from app.distribution_control_plane_schemas import (
    CampaignSlotCreateRequest,
    DistributionIdentityCreateRequest,
)
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_execution_service import distribution_execution_service
from app.distribution_types import DistributionActionType
from app.main import app
from app.runtime_store import get_runtime_store
from app.telegram_client_publishing import customer_telegram_client_publish_service
from app.telegram_client_publishing_impl import TelegramPublishResult
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_group_draft_history import TelegramGroupReviewChanged
from app.telegram_group_draft_scope import (
    find_group_draft_scope,
    group_sender_binding,
    publishable_group_review,
)
from app.telegram_group_format import choose_group_format
from app.telegram_opportunity_preflight import (
    TelegramOpportunityPreflightResult,
    TelegramOpportunityPreflightService,
)
from app.telegram_sender_formats import REVIEWED_SCOPE, reviewed_eligibility

QUESTION = "Какой формат встреч вы предпочитаете?"


def _message(group, now):
    return {
        "url": f"{group}/55", "message_id": 55, "text": QUESTION,
        "published_at": (now - timedelta(minutes=5)).isoformat(),
    }


@pytest.fixture
def reply(candidate):  # noqa: F811
    store, product, project, play, rows = candidate
    plan = play.model_copy(update={
        "action_type": DistributionActionType.REPLY, "tactic_id": "telegram_group_reply",
    })
    rows["distribution_play_generation"][1]["plays"] = [plan.model_dump(mode="json")]
    rows["growth_mandate"][1]["allowed_actions"] = ["REPLY"]
    meta = rows["audience_distribution_map"][1]["opportunities"][0]["metadata"]
    meta.update(
        telegram_entity_id=55, action_target_mode="GROUP_REPLY", action_target_url=GROUP + "/55",
        action_target_specific=True, recent_context=[_message(GROUP, NOW)],
        surface_capabilities={"reply": "AVAILABLE"},
    )
    meta["publisher_participation_preflight"].update(action_target_mode="GROUP_REPLY", post_id=55)
    rows["telegram_community_registry"][1]["metadata"] = deepcopy(meta)
    for namespace, (key, payload) in rows.items():
        store.put(namespace, str(key), payload)
    return store, product, project, plan, rows


def test_reply_preview_requires_missing_reply_permission_even_when_standalone_is_allowed(reply):
    store, product, project, play, rows = reply
    key, identity = rows["distribution_identity"]
    for allowed, blocked in ((["COMMENT"], True), (["STANDALONE_POST"], True), (["REPLY"], False)):
        identity["eligibility"] = {"allowed_actions": allowed}
        store.put("distribution_identity", str(key), identity)
        binding = group_sender_binding(store, product, project, 1234, NOW, action_type="REPLY")
        assert bool(binding.format_blocker) == blocked
        scope = find_group_draft_scope(store, product, play, now=NOW)
        assert bool(scope) == blocked
        if scope:
            assert scope.target_url == GROUP + "/55"
        assert find_group_draft_scope(store, product, play, now=NOW, executable=True) is None


def test_pending_refresh_is_read_only_and_cannot_be_used_to_prepare_or_publish(reply):
    store, product, _, play, rows = reply
    name = "autonomous_opportunity_refresh"
    current = {**rows[name][1], "product_id": str(product)}
    store.delete(name, str(product))
    assert find_group_draft_scope(store, product, play, now=NOW) is None
    assert find_group_draft_scope(store, product, play, now=NOW, refresh=current)
    assert find_group_draft_scope(store, product, play, now=NOW, refresh=current, executable=True) is None
    foreign = {**current, "product_id": str(uuid4())}
    assert find_group_draft_scope(store, product, play, now=NOW, refresh=foreign) is None
    assert store.get(name, str(product)) is None


def test_changed_reply_context_invalidates_scope_on_same_message_id(reply):
    store, product, _, play, rows = reply
    original = find_group_draft_scope(store, product, play, now=NOW)
    for name in ("telegram_community_registry", "audience_distribution_map"):
        key, row = rows[name]
        current = row if name == "telegram_community_registry" else row["opportunities"][0]
        current["metadata"]["recent_context"][0]["text"] = "Which topic would you like to discuss?"
        store.put(name, str(key), row)
    edited = find_group_draft_scope(store, product, play, now=NOW)
    assert original.target_url == edited.target_url
    assert original != edited


def test_standalone_draft_cannot_move_to_a_different_peer_at_the_same_handle(candidate):  # noqa: F811
    store, product, _, play, rows = candidate
    registry = rows["telegram_community_registry"][1]
    mapping = rows["audience_distribution_map"][1]
    mapping["opportunities"][0]["metadata"]["telegram_entity_id"] = 9001
    registry["metadata"]["telegram_entity_id"] = 9002
    store.put("telegram_community_registry", "registry-row", registry)
    store.put("audience_distribution_map", str(product), mapping)
    assert find_group_draft_scope(store, product, play, now=NOW) is None


@pytest.mark.parametrize("change", [
    "standalone", "general_access", "wrong_id", "not_ready", "expired", "different_chat",
    "different_message", "not_latest", "newer_registry", "edited_message", "different_peer",
    "no_context", "reply_disabled", "standalone_only", "automatic", "old_question",
    "published_after_check", "dismissed_chat", "dismissed_message",
])
def test_reply_requires_exact_target_permission_and_latest_message(reply, change):
    store, product, project, play, rows = reply
    assert find_group_draft_scope(store, product, play, now=NOW)
    meta = rows["audience_distribution_map"][1]["opportunities"][0]["metadata"]
    saved = rows["telegram_community_registry"][1]["metadata"]
    check = meta["publisher_participation_preflight"]
    if change == "standalone":
        check["action_target_mode"] = "STANDALONE_POST"
    elif change == "general_access":
        del check["post_id"]
    elif change == "wrong_id":
        check["post_id"] = 56
    elif change == "not_ready":
        check["status"] = "JOIN_REQUIRED"
    elif change == "expired":
        check["checked_at"] = (CHECK - timedelta(days=1)).isoformat()
    elif change == "different_chat":
        meta["action_target_url"] = "https://t.me/different_group/55"
    elif change == "different_message":
        meta["action_target_url"] = GROUP + "/54"
    elif change in {"not_latest", "newer_registry"}:
        (meta if change == "not_latest" else saved)["recent_context"].append({
            **_message(GROUP, NOW), "message_id": 56, "url": GROUP + "/56",
        })
    elif change == "edited_message":
        saved["recent_context"][0]["text"] = "A different question?"
    elif change in {"old_question", "published_after_check"}:
        stamp = NOW - timedelta(days=1) if change == "old_question" else CHECK + timedelta(seconds=1)
        for row in (saved, meta):
            row["recent_context"][0]["published_at"] = stamp.isoformat()
    elif change in {"dismissed_chat", "dismissed_message"}:
        url = GROUP if change == "dismissed_chat" else f"{GROUP}/55"
        key = CustomerLiveOpportunityService.canonical_opportunity_id("TELEGRAM", url)
        store.put("customer_live_opportunities", f"{project}:{key}", {
            "project_id": str(project), "status": "DISMISSED",
        })
    elif change == "different_peer":
        saved["telegram_entity_id"] = 77
    elif change == "no_context":
        meta["recent_context"].clear()
    elif change == "reply_disabled":
        meta["surface_capabilities"]["reply"] = "UNAVAILABLE"
    elif change == "standalone_only":
        rows["growth_mandate"][1]["allowed_actions"] = ["STANDALONE_POST"]
    elif change == "automatic":
        rows["customer_acquisition_projects"][1]["telegram_review_policy"] = "AUTOMATIC"
    for namespace, (key, payload) in rows.items():
        store.put(namespace, str(key), payload)
    assert find_group_draft_scope(store, product, play, now=NOW) is None


@pytest.fixture
def saved_reply(monkeypatch):
    store = get_runtime_store()
    monkeypatch.setattr(fixture, "ACCOUNT_ID", uuid4().int >> 80)
    provider = Recorder()
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", False)
    monkeypatch.setattr(distribution_action_drafting_service._composer, "_provider", provider)
    network = AsyncMock(side_effect=AssertionError("Preview must not contact Telegram"))
    monkeypatch.setattr(customer_telegram_client_publish_service._transport, "publish", network)
    monkeypatch.setattr(TelegramOpportunityPreflightService, "check_community", network)
    monkeypatch.setattr(TelegramOpportunityPreflightService, "check_target", network)
    with TestClient(app) as client:
        project, product = _saved_project(store, client)
        identity = distribution_control_plane_service.create_identity(DistributionIdentityCreateRequest(
            platform="TELEGRAM", theme="Synthetic Telegram account", language="ru",
            public_positioning="Comments in relevant communities",
            profile_config={"customer_project_id": str(project), "publisher_mode": "CLIENT_OWNED",
                            "telegram_user_id": fixture.ACCOUNT_ID},
            allowed_opportunity_kinds=["CHANNEL"], allowed_actions=["COMMENT"],
        ))
        slot = distribution_control_plane_service.create_campaign_slot(product.id, CampaignSlotCreateRequest(
            distribution_identity_id=identity.id, status="ACTIVE",
            metadata={"customer_project_id": str(project)},
        ))
        group = _saved_group(store, project, product)
        now = datetime.now(UTC)
        preflight = group.metadata["publisher_participation_preflight"]
        group.metadata.update(source_checked_at=now.isoformat(), recent_context=[
            _message(GROUP_URL, now),
            {"url": GROUP_URL + "/51", "message_id": 51, "text": "Unrelated earlier text"},
        ])
        TelegramCommunityRegistry(store).upsert(
            product_id=product.id, canonical_key=group.canonical_key, title=group.title, url=GROUP_URL,
            kind="GROUP", metadata=group.metadata,
        )
        chosen = choose_group_format(group.metadata, GROUP_URL, now=now)
        assert chosen["action_target_mode"] == "GROUP_REPLY"
        chosen["publisher_participation_preflight"] = {
            **preflight, "action_target_mode": "GROUP_REPLY", "post_id": 55,
        }
        group = group.model_copy(update={"metadata": chosen})
        generation = _save_plan_generation(store, product, group, identity, slot)
        [play] = [item for item in generation.plays if item.action_type == "REPLY"]
        assert play.status == "BLOCKED" and find_group_draft_scope(store, product.id, play)
        sweep = autonomous_controlled_growth_sweep_service
        result = asyncio.run(sweep.run_once(product_id=product.id))
        assert result.waiting_approval_count == 1 and result.executed_count == 0, result.decisions
        [decision] = result.decisions
        action = distribution_execution_service.get_action(decision.action_id)
        yield SimpleNamespace(
            client=client, store=store, project=project, product=product, identity=identity, slot=slot,
            group=group, action=action, sweep=sweep, provider=provider, network=network,
        )


def test_reply_preview_runs_through_writer_and_review_without_granting_submission(saved_reply):
    case = saved_reply
    action, project, product, client = case.action, case.project, case.product, case.client
    group, store, identity, slot = case.group, case.store, case.identity, case.slot
    provider, sweep = case.provider, case.sweep
    assert action.action_type == "REPLY" and str(action.target_url) == GROUP_URL + "/55"
    assert action.operational_metadata["telegram_group_review_only"] is True
    assert action.distribution_identity_id is action.campaign_slot_id is None
    assert publishable_group_review(store, product.id, project, action) is None
    queue = client.get(f"/customer/workspace/{project}/community-actions")
    [row] = [item for item in queue.json() if item["review_queue_eligible"]]
    assert row["review_blocker_code"] == "GROUP_IDENTITY_REQUIRED"
    assert row["review_group_reason"] == "CHANNEL_COMMENTS_ONLY"
    assert row["review_preview_only"] and row["review_edit_allowed"]
    assert not row["review_publish_allowed"]
    assert client.post(f"/v1/distribution-actions/{action.id}/approve").status_code == 409
    rejected = client.post(f"/customer/workspace/{project}/telegram/actions/{action.id}/publish", json={
        "confirm_publish": True, "confirm_approval": True, "expected_target_url": str(action.target_url),
        "expected_content_text": action.content_text, "expected_telegram_user_id": fixture.ACCOUNT_ID,
    })
    assert rejected.status_code == 409
    _save_plan_generation(store, product, group.model_copy(update={"id": uuid4()}), identity, slot)
    again = asyncio.run(sweep.run_once(product_id=product.id))
    assert again.waiting_approval_count == again.executed_count == 0
    assert len(distribution_execution_service.list_experiments(product.id)) == 1
    [(system, user)] = provider.calls
    assert "GROUP_REPLY" in system.content
    assert "Unrelated earlier text" not in user.content
    prompt = json.loads(user.content)
    assert prompt["selected_native_target"]["url"] == GROUP_URL + "/55"
    assert prompt["selected_native_target"]["text"] == QUESTION
    assert prompt["target_mode"] == "GROUP_REPLY"
    assert store.get("distribution_identity", str(identity.id)) == identity.model_dump(mode="json")
    case.network.assert_not_awaited()


@pytest.fixture
def ready_reply(saved_reply, monkeypatch):
    case = saved_reply
    granted = case.identity.model_copy(update={
        "profile_config": {**case.identity.profile_config, "rollout_scope": REVIEWED_SCOPE},
        "eligibility": reviewed_eligibility(),
    })
    distribution_control_plane_service._persist_identity(granted)
    assert publishable_group_review(case.store, case.product.id, case.project, case.action) is None
    fresh = _save_plan_generation(
        case.store, case.product, case.group.model_copy(update={"id": uuid4()}), granted, case.slot,
    )
    [case.play] = [p for p in fresh.plays if p.status == "READY" and p.action_type == "REPLY"]
    telegram = customer_telegram_client_publish_service
    monkeypatch.setattr(telegram, "readiness_blocker", lambda: None)
    monkeypatch.setattr(telegram, "is_connected", lambda _: True)
    monkeypatch.setattr(telegram._secret_store, "get", lambda _: "synthetic-session")
    case.check = AsyncMock(return_value=TelegramOpportunityPreflightResult(
        status="READY", handle="fixture_review_group", action_target_mode="GROUP_REPLY", post_id=55,
    ))
    monkeypatch.setattr(TelegramOpportunityPreflightService, "check_target", case.check)
    case.send = AsyncMock(return_value=TelegramPublishResult(
        peer_id=991042, message_id=56, published_at=datetime.now(UTC), executed_url=GROUP_URL + "/56",
    ))
    monkeypatch.setattr(telegram._transport, "publish", case.send)
    case.confirmed = {
        "confirm_publish": True, "confirm_approval": True,
        "expected_target_url": str(case.action.target_url), "expected_telegram_user_id": fixture.ACCOUNT_ID,
        "expected_content_text": case.action.content_text,
    }
    path = f"/customer/workspace/{case.project}"
    case.queue = lambda: case.client.get(f"{path}/community-actions").json()[0]
    case.publish = lambda **kw: case.client.post(
        f"{path}/telegram/actions/{case.action.id}/publish", json={**case.confirmed, **kw},
    )
    return case


@pytest.mark.parametrize("legacy", [False, True])
def test_reply_rebinds_only_on_exact_confirmation_with_fresh_native_check(ready_reply, legacy):
    c = ready_reply
    if legacy:
        raw = c.store.get("distribution_action", str(c.action.id))
        for field in ("telegram_reply_context_hash", "telegram_reply_text_sha256"):
            raw["operational_metadata"].pop(field)
        c.store.put("distribution_action", str(c.action.id), raw)
    row = c.queue()
    assert row["review_publish_allowed"] and not row["review_preview_only"]
    assert row["context_text"] == QUESTION
    assert row["target_url"] == GROUP_URL + "/55"
    assert row["review_sender_account_id"] == fixture.ACCOUNT_ID
    again = asyncio.run(c.sweep.run_once(product_id=c.product.id))
    assert again.waiting_approval_count == again.executed_count == 0
    assert len(c.provider.calls) == 1
    assert len(distribution_execution_service.list_experiments(c.product.id)) == 1
    assert c.publish(confirm_approval=False).status_code == 409
    assert c.publish(expected_telegram_user_id=None).status_code == 409
    assert c.publish(expected_telegram_user_id=12345).status_code == 409
    assert c.publish(expected_content_text="Different text").status_code == 409
    assert c.publish(expected_target_url=GROUP_URL + "/56").status_code == 409
    assert c.client.post(f"/v1/distribution-actions/{c.action.id}/approve").status_code == 409
    with pytest.raises(ValueError):
        distribution_execution_service.bind_group_review_for_publish(
            c.project, c.action.id, expected_target_url=str(c.action.target_url),
            expected_content_text=c.action.content_text, expected_account_id=fixture.ACCOUNT_ID,
        )
    c.check.assert_not_awaited()
    c.send.assert_not_awaited()
    published = c.publish()
    assert published.status_code == 200, published.text
    assert published.json()["outcome"] == "EXECUTED"
    c.check.assert_awaited_once_with(
        c.project, GROUP_URL + "/55", "GROUP_REPLY", require_latest=True,
        expected_group_message=(991042, QUESTION),
    )
    c.send.assert_awaited_once()
    sent = c.send.await_args.kwargs
    assert sent["action_type"] == "REPLY" and sent["text"] == c.action.content_text
    assert sent["target"].reply_to_message_id == 55
    assert sent["target"].expected_sender_id == fixture.ACCOUNT_ID
    assert sent["target"].expected_reply_text_sha256 == content_fingerprint(QUESTION)
    plan = distribution_execution_service.get_plan(c.action.id)
    assert plan.action.distribution_identity_id == c.identity.id
    assert plan.action.campaign_slot_id == c.slot.id
    assert plan.experiment.id == c.action.experiment_id and plan.experiment.distribution_play_id == c.play.id
    assert not plan.action.operational_metadata.get("telegram_group_review_only")


@pytest.mark.parametrize("change", ["peer", "text"])
def test_fresh_reply_keeps_the_exact_source_selected_before_composing(ready_reply, monkeypatch, change):
    c = ready_reply
    target = ActionTargetSelector().select(c.play, c.group)
    modified = c.group.model_copy(deep=True, update={"id": c.play.opportunity_id})
    if change == "peer":
        modified.metadata["telegram_entity_id"] += 1
    else:
        modified.metadata["recent_context"][0]["text"] = QUESTION.upper()
    monkeypatch.setattr(
        "app.distribution_execution_service.audience_intelligence_service.find_opportunity",
        lambda _: modified,
    )
    draft = DistributionContentDraft(
        context_text="Writer's paraphrase", content_text="An on-topic response", rationale="On topic",
    )
    with pytest.raises(TelegramGroupReviewChanged, match="original Telegram group message changed"):
        distribution_action_drafting_service._save_single(c.product, c.play, target, draft)
    assert len(distribution_execution_service.list_experiments(c.product.id)) == 1


@pytest.mark.parametrize("change", [
    "edited", "unverified", "archived", "dismissed", "expired", "denied", "wrong_post", "race",
])
def test_reply_preserves_unbound_preview_if_original_target_cannot_be_confirmed(ready_reply, change):
    c = ready_reply
    if change in {"unverified", "archived"}:
        raw = c.store.get("distribution_action", str(c.action.id))
        if change == "unverified":
            raw["operational_metadata"].pop("telegram_reply_context_hash")
            c.store.delete("audience_distribution_opportunity", str(c.action.opportunity_id))
        else:
            raw["operational_metadata"]["telegram_group_review_archived"] = True
        c.store.put("distribution_action", str(c.action.id), raw)
    elif change in {"dismissed", "expired"}:
        key = CustomerLiveOpportunityService.canonical_opportunity_id("TELEGRAM", GROUP_URL + "/55")
        expires = datetime.now(UTC) + timedelta(days=1 if change == "dismissed" else -1)
        c.store.put("customer_live_opportunities", f"{c.project}:{key}", {
            "project_id": str(c.project), "status": "DISMISSED" if change == "dismissed" else "ACTIVE",
            "expires_at": expires.isoformat(),
        })
    elif change == "edited":
        # Same ID, publication date and even the same old case-insensitive fingerprint.
        group = c.group.model_copy(deep=True)
        group.metadata["source_checked_at"] = datetime.now(UTC).isoformat()
        group.metadata["recent_context"][0]["text"] = QUESTION.upper()
        TelegramCommunityRegistry(c.store).upsert(
            product_id=c.product.id, canonical_key=group.canonical_key, title=group.title, url=GROUP_URL,
            kind="GROUP", metadata=group.metadata,
        )
        mapping = c.store.get("audience_distribution_map", str(c.product.id))
        mapping["opportunities"][0]["metadata"] = group.metadata
        c.store.put("audience_distribution_map", str(c.product.id), mapping)
        assert c.queue()["review_blocker_code"] == "GROUP_TARGET_CHANGED"
    elif change == "race":
        async def recheck(*args, **kwargs):
            distribution_control_plane_service._persist_identity(c.identity)
            return c.check.return_value

        c.check.side_effect = recheck
    else:
        c.check.return_value = TelegramOpportunityPreflightResult(
            status="READY" if change == "wrong_post" else "PRECHECK_FAILED",
            handle="fixture_review_group", action_target_mode="GROUP_REPLY",
            post_id=56 if change == "wrong_post" else 55,
        )
    assert c.publish().status_code == 409
    assert c.check.await_count == int(change in {"wrong_post", "denied", "race"})
    c.send.assert_not_awaited()
    current = distribution_execution_service.get_action(c.action.id)
    assert current.status == "PREPARED" and current.operational_metadata["telegram_group_review_only"]
    assert current.distribution_identity_id is current.campaign_slot_id is None
