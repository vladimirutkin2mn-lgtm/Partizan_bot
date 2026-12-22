"""Reviewed group messages get one last check in the sender's session."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import test_telegram_group_review_end_to_end as fixture
from fastapi.testclient import TestClient
from telethon.tl import types

from app.action_preparation_basis import content_fingerprint
from app.distribution_control_plane_schemas import (
    CampaignSlotCreateRequest,
    DistributionIdentityCreateRequest,
)
from app.distribution_control_plane_service import distribution_control_plane_service as assignments
from app.distribution_execution_schemas import DistributionExecutionPrepareRequest
from app.distribution_execution_service import distribution_execution_service as execution
from app.main import app
from app.runtime_store import get_runtime_store
from app.telegram_client_publishing import customer_telegram_client_publish_service as publisher
from app.telegram_client_publishing_impl import TelethonClientPublishTransport
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_group_format import choose_group_format
from app.telegram_sender_formats import REVIEWED_SCOPE, reviewed_eligibility

QUESTION = "Какой формат встреч вы предпочитаете?"
ANSWER = "Мне нравится **небольшая** группа."
TARGET = fixture.GROUP_URL + "/55"


def _prepare(store, project, product, *, standalone=False):
    identity = assignments.create_identity(DistributionIdentityCreateRequest(
        platform="TELEGRAM", theme="Synthetic Telegram account", language="ru",
        public_positioning="Participation in relevant communities",
        profile_config={
            "customer_project_id": str(project), "publisher_mode": "CLIENT_OWNED",
            "telegram_user_id": fixture.ACCOUNT_ID, "rollout_scope": REVIEWED_SCOPE,
        },
        **reviewed_eligibility(),
    ))
    slot = assignments.create_campaign_slot(product.id, CampaignSlotCreateRequest(
        distribution_identity_id=identity.id, status="ACTIVE", metadata={"customer_project_id": str(project)},
    ))
    group = fixture._saved_group(store, project, product)
    if standalone:
        generation = fixture._save_plan_generation(store, product, group, identity, slot)
        [play] = [p for p in generation.plays if p.action_type == "STANDALONE_POST" and p.status == "READY"]
        return execution.prepare(product, play, DistributionExecutionPrepareRequest(
            target_url=fixture.GROUP_URL, content_text=ANSWER, destination_url="https://example.test/companion",
        )).action
    now = datetime.now(UTC)
    group.metadata["recent_context"] = [{
        "message_id": 55, "text": QUESTION, "url": TARGET,
        "published_at": (now - timedelta(minutes=5)).isoformat(),
    }]
    TelegramCommunityRegistry(store).upsert(
        product_id=product.id, canonical_key=group.canonical_key, title=group.title,
        url=fixture.GROUP_URL, kind="GROUP", metadata=group.metadata,
    )
    chosen = choose_group_format(group.metadata, fixture.GROUP_URL, now=now)
    chosen["publisher_participation_preflight"] = {
        **group.metadata["publisher_participation_preflight"], "action_target_mode": "GROUP_REPLY",
        "post_id": 55,
    }
    generation = fixture._save_plan_generation(
        store, product, group.model_copy(update={"metadata": chosen}), identity, slot,
    )
    [play] = [p for p in generation.plays if p.action_type == "REPLY" and p.status == "READY"]
    return execution.prepare(product, play, DistributionExecutionPrepareRequest(
        target_url=TARGET, context_text=QUESTION, content_text=ANSWER,
        destination_url="https://example.test/companion",
    )).action


@pytest.mark.parametrize(("standalone", "change", "error"), [
    (False, None, None), (False, "edited", "TARGET_MESSAGE_CHANGED"),
    (True, None, None), (True, "sender", "PUBLISHER_ACCOUNT_CHANGED"),
    (True, "peer", "COMMUNITY_TARGET_CHANGED"),
])
def test_new_group_message_requires_owner_and_the_same_target_at_send(monkeypatch, standalone, change, error):
    store = get_runtime_store()
    monkeypatch.setattr(fixture, "ACCOUNT_ID", uuid4().int >> 80)
    with TestClient(app) as client:
        project, product = fixture._saved_project(store, client)
        action = _prepare(store, project, product, standalone=standalone)
        assert action.status == "PREPARED"
        if not standalone:
            assert action.operational_metadata["telegram_reply_text_sha256"] == content_fingerprint(QUESTION)
        peer = action.operational_metadata["telegram_target_entity_id"]
        group = types.Channel(
            id=peer + (change == "peer"), title="Synthetic chat", photo=types.ChatPhotoEmpty(),
            date=datetime.now(UTC), megagroup=True,
        )
        message = SimpleNamespace(
            id=55, peer_id=types.PeerChannel(peer), out=False, date=datetime.now(UTC),
            message=QUESTION.upper() if change == "edited" else QUESTION,
        )
        notice = SimpleNamespace(id=56, peer_id=message.peer_id, action=object())
        telegram = SimpleNamespace(
            connect=AsyncMock(), disconnect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
            get_entity=AsyncMock(return_value=group),
            get_me=AsyncMock(return_value=SimpleNamespace(id=fixture.ACCOUNT_ID + (change == "sender"))),
            get_messages=AsyncMock(side_effect=[[notice], [message]]),
            send_message=AsyncMock(return_value=SimpleNamespace(
                id=57, date=datetime.now(UTC), peer_id=message.peer_id,
            )),
        )
        transport = TelethonClientPublishTransport()
        monkeypatch.setattr(transport, "_client", lambda _: telegram)
        monkeypatch.setattr(publisher, "_transport", transport)
        monkeypatch.setattr(publisher, "readiness_blocker", lambda: None)
        monkeypatch.setattr(publisher._secret_store, "get", lambda _: "test-only")
        url = f"/customer/workspace/{project}/telegram/actions/{action.id}/publish"
        confirmed = {
            "confirm_publish": True, "confirm_approval": True, "expected_target_url": str(action.target_url),
            "expected_content_text": ANSWER, "expected_telegram_user_id": fixture.ACCOUNT_ID,
        }
        assert client.post(url, json={**confirmed, "confirm_approval": False}).status_code == 409
        assert execution.get_action(action.id).status == "PREPARED"
        telegram.connect.assert_not_awaited()
        response = client.post(url, json=confirmed)
        assert response.status_code == 200, response.text
        if standalone:
            telegram.get_messages.assert_not_awaited()
        if error:
            assert response.json()["outcome"] == "FAILED"
            assert response.json()["metadata"]["error_code"] == error
            telegram.send_message.assert_not_awaited()
        else:
            assert response.json()["outcome"] == "EXECUTED"
            thread = {} if standalone else {"reply_to": 55}
            telegram.send_message.assert_awaited_once_with(group, ANSWER, parse_mode=None, **thread)
        telegram.disconnect.assert_awaited_once()


@pytest.mark.parametrize("change", ["revoked", "missing_original", "wrong_sender", "edited_context"])
def test_approval_does_not_override_missing_reply_evidence_or_revoked_rights(monkeypatch, change):
    store = get_runtime_store()
    monkeypatch.setattr(fixture, "ACCOUNT_ID", uuid4().int >> 80)
    with TestClient(app) as client:
        project, product = fixture._saved_project(store, client)
        action = _prepare(store, project, product)
        execution.approve(action.id, expected_target_url=TARGET, expected_content_text=ANSWER)
        saved = store.get("distribution_action", str(action.id))
        if change == "revoked":
            sender = str(action.distribution_identity_id)
            identity = store.get("distribution_identity", sender)
            identity["eligibility"]["allowed_actions"] = ["COMMENT", "STANDALONE_POST"]
            store.put("distribution_identity", sender, identity)
        elif change == "missing_original":
            saved["operational_metadata"].pop("telegram_reply_text_sha256")
        elif change == "wrong_sender":
            saved["operational_metadata"]["telegram_draft_account_id"] = str(fixture.ACCOUNT_ID + 1)
        else:
            saved["content_payload"]["context_text"] = QUESTION.upper()
        store.put("distribution_action", str(action.id), saved)
        monkeypatch.setattr(publisher, "readiness_blocker", lambda: None)
        monkeypatch.setattr(publisher._secret_store, "get", lambda _: "test-only")
        remote = AsyncMock()
        monkeypatch.setattr(publisher._transport, "publish", remote)
        result = client.post(f"/customer/workspace/{project}/telegram/actions/{action.id}/publish", json={
            "confirm_publish": True, "expected_target_url": TARGET, "expected_content_text": ANSWER,
            "expected_telegram_user_id": fixture.ACCOUNT_ID,
        })
        assert result.status_code == 409, result.text
        assert publisher.get_receipt(action.id) is None
        remote.assert_not_awaited()
