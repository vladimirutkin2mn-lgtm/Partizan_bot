"""Exercise a previously prepared channel comment through discovery and the owner queue."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import test_telegram_group_review_end_to_end as fixture
from fastapi.testclient import TestClient
from test_autonomous_opportunity_refresh_adaptive import _icps
from test_telegram_channel_post_refresh import CHANNEL, Publisher
from test_telegram_native_registry_replenishment import _icp, _snapshot
from test_telegram_sender_formats import legacy_sender

from app import autonomous_opportunity_refresh as refresh
from app.action_drafting import distribution_action_drafting_service
from app.action_preparation_basis import ACTION_BASIS_NAMESPACE
from app.audience_intelligence_service import audience_intelligence_service
from app.community_first_telegram_adapter import CommunityFirstTelegramDiscoveryAdapter
from app.customer_telegram_discovery_diagnostics import CustomerTelegramDiscoveryService
from app.distribution_execution_schemas import DistributionExecutionPrepareRequest
from app.distribution_execution_service import distribution_execution_service as execution
from app.distribution_play_service import DISTRIBUTION_PLAY_NAMESPACE, distribution_play_service
from app.distribution_schemas import AudienceDistributionMapView, DistributionOpportunityView
from app.main import app
from app.runtime_store import get_runtime_store
from app.telegram_client_publishing import TelegramPublishResult
from app.telegram_client_publishing import customer_telegram_client_publish_service as publisher
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService
from app.telegram_publisher_access import TelegramPublisherAccessGate
from app.telegram_research import (
    SurfaceAvailability,
    TelegramKnownCommunityInspection,
    TelegramRecentContext,
    TelegramSurfaceKind,
)

POST = CHANNEL + "/42"
SOURCE = "В четверг мы встречаемся в читальном зале, чтобы обсудить роман недели."
COMMENT = "Я всё ещё думаю о последней главе. Интересно, как вы поняли финал?"


class ChannelReader(Publisher):
    latest = 42
    peer = 400
    text = SOURCE

    def __init__(self):
        super().__init__()
        self.date = datetime.now(UTC) - timedelta(hours=3)

    async def get_me(self):
        return SimpleNamespace(id=fixture.ACCOUNT_ID)

    async def get_entity(self, handle):
        assert handle == "@book_group"
        return SimpleNamespace(id=self.peer, username="book_group", megagroup=False, broadcast=True)

    async def get_messages(self, entity, *, limit):
        [message] = await super().get_messages(entity, limit=limit)
        message.peer_id = SimpleNamespace(channel_id=self.peer)
        message.message = message.text = self.text
        message.date = self.date
        return [message]


def _save_source(store, product, published, *, text=SOURCE, opportunity_id=None):
    now = datetime.now(UTC).isoformat()
    metadata = {
        "handle": "book_group", "telegram_entity_id": 400, "linked_discussion_id": 900,
        "product_revision_id": product.revision_id, "native_research_status": "VERIFIED",
        "community_fit_pass": True, "registry_confirmed": True, "audience_decision": "CONFIRMED",
        "research_audience_status": "DIRECT_CONFIRMED", "access_state": "PUBLIC",
        "source_checked_at": now, "research_last_native_checked_at": now, "surface_kind": "CHANNEL",
        "recent_context": [{"url": POST, "message_id": 42, "text": text,
                            "published_at": published.isoformat()}],
        "actionability": "NEEDS_PREFLIGHT", "action_target_mode": "CHANNEL_COMMENT",
        "action_target_url": POST, "action_target_specific": True,
        "surface_capabilities": {"comment": "AVAILABLE"},
        "community_commercial_rules": {"status": "UNVERIFIED"},
        "semantic_audience_fit": {"verdict": "DIRECT", "confidence": 0.98},
    }
    row = DistributionOpportunityView(
        id=opportunity_id or uuid4(), icp_id=uuid4(), platform="TELEGRAM", kind="CHANNEL",
        title="Synthetic book club",
        canonical_key="telegram:400:community", url=CHANNEL, relevance_score=87, metadata=metadata,
    )
    TelegramCommunityRegistry(store).upsert(
        product_id=product.id, canonical_key=row.canonical_key, title=row.title,
        url=CHANNEL, kind="CHANNEL", metadata=metadata,
    )
    mapping = AudienceDistributionMapView(
        product_id=product.id, product_revision_id=product.revision_id,
        top_icp_count=1, opportunity_count=1, opportunities=[row],
    )
    store.put("audience_distribution_map", str(product.id), mapping.model_dump(mode="json"))
    store.put("audience_distribution_opportunity", str(row.id), row.model_dump(mode="json"))
    return mapping


@pytest.fixture
async def archived(monkeypatch):
    monkeypatch.setattr(fixture, "ACCOUNT_ID", uuid4().int >> 80)
    monkeypatch.setattr(refresh.icp_service, "get", _icps)
    store = get_runtime_store()
    reader = ChannelReader()
    access = AsyncMock(return_value=SimpleNamespace(status="READY", linked_chat_id=900))
    preflight = TelegramOpportunityPreflightService(
        session_provider=lambda _: "test", client_factory=lambda _: reader,
        restriction_memory=TelegramCommunityRestrictionMemory(store), access_checker=access,
    )
    send = AsyncMock(side_effect=AssertionError("Unexpected Telegram send"))
    compose = AsyncMock(side_effect=AssertionError("Unexpected paid generation"))
    monkeypatch.setattr(publisher, "readiness_blocker", lambda: None)
    monkeypatch.setattr(publisher._transport, "publish", send)
    monkeypatch.setattr("app.customer_channel_routes.telegram_opportunity_preflight_service", preflight)
    monkeypatch.setattr(distribution_action_drafting_service._composer, "compose", compose)
    with TestClient(app) as client:
        project, product = fixture._saved_project(store, client)
        pid = str(product.id)
        intake = store.get("product_intake", pid)
        intake["product"]["telegram_search_languages"] = ["ru", "en"]
        store.put("product_intake", pid, intake)
        legacy_sender(store, project, product, fixture.ACCOUNT_ID)
        source = SimpleNamespace(
            discover=AsyncMock(), update_opportunity=audience_intelligence_service.update_opportunity,
        )
        worker = refresh.AutonomousOpportunityRefreshService(
            store=store, audience_service=source, telegram_preflight_service=preflight,
        )

        async def search(*, text=SOURCE, opportunity_id=None):
            if previous := store.get(refresh.REFRESH_NAMESPACE, pid):
                previous["next_attempt_at"] = datetime.now(UTC).isoformat()
                store.put(refresh.REFRESH_NAMESPACE, pid, previous)
            source.discover.return_value = _save_source(
                store, product, reader.date, text=text, opportunity_id=opportunity_id,
            )
            [result] = await worker.run_once(product_id=product.id)
            assert result["status"] == "REFRESHED", result
            for exp in execution.list_experiments(product.id):
                assert publisher.get_receipt(exp.action_id) is None
            return result

        def review():
            result = client.get(f"/customer/workspace/{project}/community-actions")
            assert result.status_code == 200
            [row] = result.json()
            return row

        await search()
        [play] = [p for p in distribution_play_service.get(product.id).plays if p.action_type == "COMMENT"]
        assert play.status == "READY", play.blockers
        original = execution.prepare(product, play, DistributionExecutionPrepareRequest(
            target_url=POST, context_text="Обсуждение книги в четверг.", content_text=COMMENT,
            community_policy_constraints_confirmed=True,
        ), deduplicate_telegram_draft=True)
        assert review()["review_publish_allowed"], review()["review_publish_blocker"]
        store.delete(DISTRIBUTION_PLAY_NAMESPACE, pid)
        history = review()
        assert history["saved_from_previous_plan"] and not history["review_publish_allowed"]
        reader.read.clear()
        access.reset_mock()
        yield SimpleNamespace(
            store=store, project=project, product=product, reader=reader, access=access, original=original,
            source=source, worker=worker, preflight=preflight,
            search=search, review=review, client=client,
            endpoint=f"/customer/workspace/{project}/telegram/actions/{original.action.id}",
        )
        send.assert_not_awaited()
        compose.assert_not_awaited()
        assert len(execution.list_experiments(product.id)) == 1


def _drop_legacy_digest(case):
    key = str(case.original.action.id)
    old = case.store.get("distribution_action", key)
    old["operational_metadata"] = dict(old["operational_metadata"])
    del old["operational_metadata"]["telegram_comment_post_sha256"]
    case.store.put("distribution_action", key, old)


@pytest.mark.parametrize("legacy", [True, False])
async def test_checked_comment_returns_once_and_requires_the_owner_to_review_it(archived, legacy):
    case = archived
    previous = case.original
    key = str(previous.action.id)
    basis = case.store.get(ACTION_BASIS_NAMESPACE, key)
    if legacy:
        _drop_legacy_digest(case)
    record = await case.search()
    [item] = record["telegram_target_selection"]["targets"]
    assert item["comment_review"] == "RESTORED" and item["reason"] == "PENDING"
    assert record["telegram_draftable_target_count"] == 0
    assert case.reader.read == [(400, 1)]
    case.access.assert_awaited_once()
    row = case.review()
    assert row["action_id"] == key and row["content_text"] == COMMENT
    assert row["review_restored"] and not row["saved_from_previous_plan"]
    assert row["review_queue_eligible"] and row["review_edit_allowed"] and row["review_publish_allowed"]
    assert row["review_sender_account_id"] == fixture.ACCOUNT_ID
    restored = execution.get_plan(previous.action.id)
    assert restored.action.status == "PREPARED" and restored.experiment.status == "DRAFT"
    assert restored.action.opportunity_id != previous.action.opportunity_id
    assert restored.action.prepared_at == previous.action.prepared_at
    assert (restored.action.operational_metadata["telegram_comment_post_sha256"]
            == previous.action.operational_metadata["telegram_comment_post_sha256"])
    assert restored.experiment.distribution_play_id != previous.experiment.distribution_play_id
    assert restored.experiment.id == previous.experiment.id
    assert case.store.get(ACTION_BASIS_NAMESPACE, key) == basis
    await case.search()
    assert case.review()["action_id"] == key
    assert case.review()["review_publish_allowed"]
    response = case.client.post(case.endpoint + "/publish", json={
        "confirm_publish": True, "confirm_approval": False, "expected_target_url": POST,
        "expected_content_text": COMMENT, "expected_telegram_user_id": fixture.ACCOUNT_ID,
    })
    assert response.status_code == 409
    assert "Explicit approval" in response.json()["detail"]
    assert execution.get_action(previous.action.id).status == "PREPARED"
    edited = "У меня после финала осталось больше вопросов. Как вы поняли последнюю главу?"
    response = case.client.patch(case.endpoint + "/draft", json={
        "expected_target_url": POST, "expected_content_text": COMMENT, "edited_text": edited,
    })
    assert response.status_code == 200
    assert case.review()["content_text"] == edited


@pytest.mark.parametrize("observation", ["same", "community", "other_post", "revoked", "edited"])
async def test_channel_access_during_adaptive_search_cannot_replace_post_access(
    archived, monkeypatch, observation,
):
    case = archived
    _drop_legacy_digest(case)
    memory = TelegramCommunityRestrictionMemory(case.store)

    async def next_pass(*args, **kwargs):
        assert memory.latest_access(case.project, "book_group")["post_id"] == 42
        if observation == "other_post":
            case.reader.latest = 41
            result = await case.preflight.check_target(
                case.project, CHANNEL + "/41", "CHANNEL_COMMENT", require_latest=True,
            )
            assert result.status == "READY" and result.post_id == 41
            case.reader.latest = 42
        elif observation == "community":
            # Refresh the same community via the real registry between two planning passes.
            snapshot = replace(
                _snapshot("book_group", 400), kind=TelegramSurfaceKind.CHANNEL, linked_discussion_id=900,
                last_activity_at=case.reader.date, action_target_url=POST,
                comment_surface=SurfaceAvailability.AVAILABLE,
                recent_context=(TelegramRecentContext(
                    message_id=42, url=POST, text=SOURCE, published_at=case.reader.date,
                ),),
            )
            checked = TelegramKnownCommunityInspection("book_group", "VERIFIED", snapshot)
            inspect = AsyncMock(return_value=[checked])
            adapter = CommunityFirstTelegramDiscoveryAdapter(
                research_connector=SimpleNamespace(inspect_known=inspect, inspect_latest_known=inspect),
                store=case.store,
                publisher_access_gate=TelegramPublisherAccessGate(case.store, case.preflight),
            )
            product = case.product.model_copy(update={"telegram_search_languages": ["ru", "en"]})
            await adapter.refresh_registered(product, [_icp()])
            inspect.assert_awaited_once()
            assert memory.latest_access(case.project, "book_group")["post_id"] is None
        elif observation != "same":
            result = await case.preflight.check_community(case.project, "book_group")
            assert result.status == "READY"
            assert memory.latest_access(case.project, "book_group")["post_id"] is None
            if observation == "revoked":
                case.access.return_value = SimpleNamespace(status="NO_WRITE_ACCESS", linked_chat_id=900)
            if observation == "edited":
                case.reader.text = "Заменили исходный пост другим объявлением о встрече."
        return _save_source(case.store, case.product, case.reader.date)

    case.source.discover_with_hints = next_pass
    monkeypatch.setattr(case.worker, "_adaptive_discovery_hints", lambda **kwargs: ["one extra pass"])
    result = await case.search()
    [target] = result["telegram_target_selection"]["targets"]
    assert result["adaptive_discovery_rounds"] == 2
    assert len(case.reader.read) == {"same": 1, "other_post": 3}.get(observation, 2)
    assert memory.latest_access(case.project, "book_group")["post_id"] == 42
    if observation == "revoked":
        assert target["access"] == "NO_WRITE_ACCESS"
    else:
        expected = "ARCHIVED_POST_CHANGED" if observation == "edited" else "RESTORED"
        assert target["comment_review"] == expected
    assert case.review()["review_publish_allowed"] is (observation not in {"revoked", "edited"})


async def test_legacy_comment_cannot_use_overwritten_source_as_its_own_proof(archived):
    case = archived
    _drop_legacy_digest(case)
    action = case.original.action
    before = execution.get_plan(action.id)
    case.reader.text = "Теперь обсуждаем другую книгу, встречу перенесли на следующий месяц."
    record = await case.search(text=case.reader.text, opportunity_id=action.opportunity_id)
    assert record["telegram_target_selection"]["targets"][0]["comment_review"] == "ARCHIVED_POST_UNVERIFIED"
    [play] = [p for p in distribution_play_service.get(case.product.id).plays if p.action_type == "COMMENT"]
    assert play.status == "READY" and play.opportunity_id == action.opportunity_id
    assert play.id != before.experiment.distribution_play_id
    assert execution.get_plan(action.id) == before
    assert case.review()["saved_from_previous_plan"]


@pytest.mark.parametrize("later", ["same_run", "next_run", "no_evidence", "different_sender"])
async def test_old_search_only_explains_a_recorded_access_replacement_in_its_own_run(archived, later):
    case = archived
    record = await case.search()
    key = str(case.product.id)
    # Recreate the old search output. A generic channel check occurred after the exact check.
    [row] = record["telegram_target_selection"]["targets"]
    row["comment_review"] = "ARCHIVED_RECHECK"
    access_key = f"{case.project}:book_group"
    access = case.store.get("telegram_publisher_access", access_key)
    if later != "no_evidence":
        access["post_id"] = None
    if later == "different_sender":
        access["publisher_account_key"] = "different"
    if later == "next_run":
        after = datetime.fromisoformat(record["last_success_at"]) + timedelta(hours=1)
        access["checked_at"] = after.isoformat()
    else:
        access["checked_at"] = record["last_success_at"]
    case.store.put("telegram_publisher_access", access_key, access)
    case.store.put(refresh.REFRESH_NAMESPACE, key, record)
    before = execution.get_plan(case.original.action.id)
    view = CustomerTelegramDiscoveryService(case.store).for_project(case.project)
    [target] = view.latest_search.target_selection.targets
    assert target.comment_review == (
        "ARCHIVED_ACCESS_REPLACED" if later == "same_run" else "ARCHIVED_RECHECK"
    )
    assert case.store.get(refresh.REFRESH_NAMESPACE, key) == record
    assert execution.get_plan(case.original.action.id) == before


@pytest.mark.parametrize(("change", "reason"), [
    ("sender", "ARCHIVED_ACCOUNT"), ("plan", "ARCHIVED_NO_PLAN"), ("basis", "ARCHIVED_BASIS"),
    ("revision", "ARCHIVED_REVISION"), ("slot", "ARCHIVED_SLOT"),
])
async def test_report_explains_the_failed_archive_check_without_restoring(archived, change, reason):
    case = archived
    key = str(case.original.action.id)
    action = case.store.get("distribution_action", key)
    if change == "sender":
        action["operational_metadata"]["telegram_draft_account_id"] = str(fixture.ACCOUNT_ID + 1)
    elif change == "plan":
        action["operational_metadata"]["tactic_id"] = "previous_tactic"
    elif change == "slot":
        action["campaign_slot_id"] = str(uuid4())
    elif change == "basis":
        case.store.delete(ACTION_BASIS_NAMESPACE, key)
    elif change == "revision":
        basis = case.store.get(ACTION_BASIS_NAMESPACE, key)
        case.store.put(ACTION_BASIS_NAMESPACE, key, {**basis, "product_revision_id": "old"})
    case.store.put("distribution_action", key, action)
    result = await case.search()
    [target] = result["telegram_target_selection"]["targets"]
    assert target["comment_review"] == reason
    assert case.review()["saved_from_previous_plan"]


async def test_owner_confirms_exact_restored_comment_and_sender(archived, monkeypatch):
    case = archived
    await case.search()
    action = execution.get_action(case.original.action.id)
    assert case.review()["review_restored"]
    with pytest.raises(ValueError):
        execution.approve(action.id)
    sent = AsyncMock(return_value=TelegramPublishResult(
        peer_id=900, source_community_id=400, message_id=105,
        executed_url=POST + "?comment=105", published_at=datetime.now(UTC),
    ))
    monkeypatch.setattr(publisher._secret_store, "get", lambda _: "synthetic-session")
    monkeypatch.setattr(publisher._transport, "publish", sent)
    payload = {
        "confirm_publish": True, "confirm_approval": True, "expected_target_url": POST,
        "expected_content_text": COMMENT,
    }
    url = case.endpoint + "/publish"
    assert case.client.post(url, json=payload).status_code == 409
    payload["expected_telegram_user_id"] = fixture.ACCOUNT_ID
    for override in (
        {"expected_content_text": "changed"}, {"expected_telegram_user_id": fixture.ACCOUNT_ID + 1},
    ):
        assert case.client.post(url, json={**payload, **override}).status_code == 409
    assert execution.get_action(action.id).status == "PREPARED"
    sent.assert_not_awaited()
    response = case.client.post(url, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["outcome"] == "EXECUTED"
    sent.assert_awaited_once()
    actual = sent.await_args.kwargs
    assert actual["text"] == COMMENT and actual["action_type"] == "COMMENT"
    target = actual["target"]
    assert target.literal_review_text and target.expected_sender_id == fixture.ACCOUNT_ID
    assert target.expected_source_community_id == 400 and target.reply_to_message_id == 42
    assert target.expected_comment_post == action.operational_metadata["telegram_comment_post_sha256"]


@pytest.mark.parametrize("change", [{"status": "NO_WRITE_ACCESS"}, {"post_id": 43}])
async def test_changed_access_after_recovery_blocks_a_previously_open_review(archived, change):
    case = archived
    await case.search()
    assert case.review()["review_publish_allowed"]
    key = f"{case.project}:book_group"
    access = case.store.get("telegram_publisher_access", key)
    case.store.put("telegram_publisher_access", key, {**access, **change})
    row = case.review()
    assert not row["review_publish_allowed"] and row["review_blocker_code"] == "TELEGRAM_COMMENT_RECHECK"
    response = case.client.post(case.endpoint + "/publish", json={
        "confirm_publish": True, "confirm_approval": True, "expected_target_url": POST,
        "expected_content_text": COMMENT, "expected_telegram_user_id": fixture.ACCOUNT_ID,
    })
    assert response.status_code == 409
    assert execution.get_action(case.original.action.id).status == "PREPARED"


async def test_concurrent_owner_edit_cannot_leave_a_partially_restored_plan(archived, monkeypatch):
    case = archived
    original = case.original
    key = str(original.action.id)
    replace = case.store.replace_snapshots
    edit = "А кто-нибудь уже прочитал продолжение этого романа?"

    def edit_while_rebinding(changes):
        if any(ns == "distribution_action" and row == key for ns, row, _, _ in changes):
            saved = case.store.get("distribution_action", key)
            case.store.put("distribution_action", key, {**saved, "content_text": edit})
        return replace(changes)

    monkeypatch.setattr(case.store, "replace_snapshots", edit_while_rebinding)
    record = await case.search()
    assert record["telegram_target_selection"]["targets"][0]["comment_review"] == "ARCHIVED_CONFLICT"
    after = execution.get_plan(original.action.id)
    assert after.action == original.action.model_copy(update={"content_text": edit})
    assert after.experiment == original.experiment
    assert not case.review()["review_publish_allowed"]


@pytest.mark.parametrize("change", ["post", "edited", "legacy_edit", "peer", "denied", "approved", "skipped"])
async def test_archive_is_not_a_permission_to_prepare_or_publish(archived, change):
    case = archived
    action = case.original.action
    if change == "post":
        case.reader.latest += 1
    elif change in {"edited", "legacy_edit"}:
        case.reader.text = "Встречу отменили, новую дату сообщим позже."
        if change == "legacy_edit":
            _drop_legacy_digest(case)
    elif change == "peer":
        case.reader.peer += 1
    elif change == "denied":
        case.access.return_value = SimpleNamespace(status="NO_WRITE_ACCESS", linked_chat_id=900)
    elif change == "approved":
        case.store.put("distribution_action", str(action.id), {
            **action.model_dump(mode="json"), "status": "APPROVED",
        })
        exp = case.original.experiment
        case.store.put("distribution_experiment", str(exp.id), {
            **exp.model_dump(mode="json"), "status": "APPROVED",
        })
    elif change == "skipped":
        execution.update_customer_telegram_draft(
            action.id, expected_target_url=POST, expected_content_text=COMMENT, edited_text=None,
        )
    before = execution.get_plan(action.id)
    record = await case.search(text=case.reader.text if change == "legacy_edit" else SOURCE)
    if change in {"edited", "legacy_edit"}:
        assert record["telegram_target_selection"]["targets"][0]["comment_review"] == "ARCHIVED_POST_CHANGED"
    assert execution.get_plan(action.id) == before
    row = case.review()
    assert not row["review_queue_eligible"] and not row["review_publish_allowed"]
