"""One project conversation history for the worker, the queue and the publisher."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import test_telegram_draft_ranking as ranking
import test_telegram_group_review_end_to_end as project
from test_autonomous_telegram_pending_scope import play, seed_plan
from test_autonomous_telegram_pending_scope import sweep as sweep
from test_telegram_draft_ranking import mixed as mixed
from test_telegram_group_standalone_drafting import _opportunity
from test_workspace_llm_cost_pilot import ReadOnlyRecords

from app import action_drafting as drafting
from app import workspace_llm_cost_pilot as pilot
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_client_publishing import TelegramPublishCadenceError
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_group_cadence import (
    GroupDeliveryHistory,
    group_delivery_status,
    require_group_draft_cadence,
)
from app.telegram_group_draft_history import group_context_marker
from app.telegram_message_cadence import CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE as RECEIPTS


def _receipt(store, action, when, *, account=43, outcome="EXECUTED", peer=1801):
    store.put(RECEIPTS, str(action.id), {
        "action_id": str(action.id), "outcome": outcome,
        "published_at": when.isoformat() if outcome == "EXECUTED" else None,
        "created_at": when.isoformat(),
        "metadata": {
            "action_type": action.action_type.value, "telegram_user_id": account,
            "source_community_id": peer, "remote_message_id": 46,
        },
        "message": "Synthetic delivery",
    })


@pytest.fixture(autouse=True)
def isolate_sender(monkeypatch):
    sender = uuid4().int >> 80
    monkeypatch.setattr(project, "ACCOUNT_ID", sender)
    monkeypatch.setattr(ranking, "ACCOUNT_ID", sender)


def test_manual_group_generation_respects_senders_rolling_interval(mixed):
    m = mixed
    m.plan(m.group)
    other_project = play(uuid4(), action="STANDALONE_POST")
    action = seed_plan(m.store, other_project, status="FINISHED", target_url="https://t.me/elsewhere").action
    now = datetime.now(UTC)
    _receipt(m.store, action, now - timedelta(minutes=5), account=project.ACCOUNT_ID)
    assert not m.sweep().waiting_approval_count
    m.composer.assert_not_awaited()
    _receipt(m.store, action, now - timedelta(minutes=90), account=project.ACCOUNT_ID)
    assert m.sweep().waiting_approval_count == 1
    m.composer.assert_awaited_once()


def test_unvisited_group_wins_before_cap_even_after_rename(sweep):
    env = sweep
    env.plays.clear()
    project_id = str(uuid4())
    env.store.put("customer_acquisition_projects", project_id, {
        "id": project_id, "product_id": str(env.product_id),
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    for name, peer, priority in (("renamed_group", 1801, 99), ("another_group", 1834, 15)):
        candidate = play(env.product_id, action="REPLY", priority=priority)
        env.plays.append(candidate)
        env.opportunities[candidate.opportunity_id] = SimpleNamespace(metadata={
            "action_target_url": f"https://t.me/{name}/99", "action_target_mode": "GROUP_REPLY",
            "telegram_entity_id": peer, "native_research_status": "VERIFIED",
        })
    earlier = seed_plan(
        env.store, play(env.product_id, action="STANDALONE_POST"),
        status="FINISHED", target_url="https://t.me/old_name",
    )
    _receipt(env.store, earlier.action, datetime.now(UTC) - timedelta(days=4))
    items = env.manager.portfolio(env.product_id, exclude_processed_telegram_targets=True, max_items=1).items
    assert [item.play.id for item in items] == [env.plays[1].id]


def _scenario(*, hours=72, outcome="EXECUTED", peer=1801, **change):
    store = MemoryRuntimeStateStore()
    for (ns, key), data in ReadOnlyRecords().records.items():
        store.put(ns, key, data)
    now = datetime.now(UTC)
    product, owner_project = UUID(pilot._PRODUCT_ID), UUID(pilot._PROJECT_ID)
    earlier = seed_plan(
        store, play(product, action="STANDALONE_POST"), status="FINISHED",
        target_url="https://t.me/old_name",
    )
    at = now - timedelta(hours=hours)
    _receipt(store, earlier.action, at, peer=peer, outcome=outcome)
    url = "https://t.me/new_name"
    message = {
        "message_id": 58, "text": "The next meetup is in our new venue",
        "url": f"{url}/58", "published_at": (now - timedelta(minutes=10)).isoformat(), **change,
    }
    meta = {
        "handle": "new_name", "telegram_entity_id": 1801, "surface_kind": "GROUP",
        "native_research_status": "VERIFIED", "community_fit_pass": True,
        "audience_decision": "CONFIRMED", "group_evidence_version": 1, "member_count": 23,
        "source_checked_at": now.isoformat(), "recent_context": [message],
        "action_target_mode": "STANDALONE_POST", "action_target_url": url,
    }
    TelegramCommunityRegistry(store).upsert(
        product_id=product, canonical_key="telegram:1801:community", title="Meetings",
        url=url, kind="GROUP", metadata=meta,
    )
    marker = group_context_marker(SimpleNamespace(metadata=meta, url=url))
    draft = seed_plan(
        store, play(product, action="STANDALONE_POST"), target_url=url, prepared_at=now,
        metadata={**marker, "telegram_target_entity_id": 1801},
    )
    return SimpleNamespace(
        store=store, project=owner_project, product=product, previous=earlier, draft=draft,
        now=now, at=at, meta=meta,
    )


def _delivery(s):
    return group_delivery_status(s.store, s.project, s.product, s.draft.action, now=s.now)


def test_pilot_rechecks_across_senders_and_aliases_on_each_side_of_boundary():
    s = _scenario(hours=71)
    before = _delivery(s)
    assert before.blocked_reason == "GROUP_INTERVAL"
    assert before.last_sent_at == s.at and before.retry_at == s.at + timedelta(hours=72)
    entries = [(p.action, p.experiment, None) for p in (s.previous, s.draft)]
    ui = GroupDeliveryHistory(s.store, s.project, s.product, entries=entries, now=s.now)
    assert ui.status(s.draft.action) == before
    with pytest.raises(TelegramPublishCadenceError, match="GROUP_INTERVAL"):
        require_group_draft_cadence(s.store, s.project, s.product, "STANDALONE_POST", s.meta, account_id=911)
    assert ui.candidate("REPLY", s.meta).blocked_reason is None
    s = _scenario(hours=72)
    assert _delivery(s).blocked_reason is None
    require_group_draft_cadence(s.store, s.project, s.product, "STANDALONE_POST", s.meta, account_id=911)


def test_pilot_interval_does_not_transfer_to_another_project_or_another_peer():
    s = _scenario(hours=8)
    assert _delivery(s).blocked_reason == "GROUP_INTERVAL"
    assert group_delivery_status(
        s.store, s.project, uuid4(), s.draft.action, now=s.now,
    ).last_sent_at is None
    assert group_delivery_status(
        s.store, uuid4(), s.product, s.draft.action, now=s.now,
    ).last_sent_at is None
    s = _scenario(hours=8, peer=515)
    assert _delivery(s).last_sent_at is None


@pytest.mark.parametrize("changes", [
    {"text": "ok"}, {"outgoing": True}, {"text": "Check out our website https://example.test/"},
    {"published_at": (datetime.now(UTC) - timedelta(hours=80)).isoformat()},
    {"message_id": 46, "url": "https://t.me/new_name/46"},
    {"text": "Saved human preview text"},
])
def test_repeat_needs_verified_new_conversation_before_draft_and_again_at_send(changes):
    s = _scenario(**changes)
    assert _delivery(s).blocked_reason == "GROUP_CONTEXT_REQUIRED"
    with pytest.raises(TelegramPublishCadenceError, match="GROUP_CONTEXT_REQUIRED"):
        require_group_draft_cadence(s.store, s.project, s.product, "STANDALONE_POST", s.meta, account_id=698)


def test_new_context_does_not_authorise_a_draft_which_predates_it():
    s = _scenario()
    assert _delivery(s).blocked_reason is None
    s.draft.action.operational_metadata["telegram_group_message_id"] = 17
    assert _delivery(s).blocked_reason == "GROUP_CONTEXT_REQUIRED"
    s.meta["recent_context"] = []
    with pytest.raises(TelegramPublishCadenceError, match="GROUP_CONTEXT_REQUIRED"):
        require_group_draft_cadence(s.store, s.project, s.product, "STANDALONE_POST", s.meta)


def test_unresolved_delivery_still_blocks_another_sender_after_the_interval():
    s = _scenario(hours=200, outcome="IN_PROGRESS")
    assert _delivery(s).blocked_reason == "GROUP_DELIVERY_UNKNOWN"
    assert _delivery(s).last_sent_at is None
    with pytest.raises(TelegramPublishCadenceError, match="GROUP_DELIVERY_UNKNOWN"):
        require_group_draft_cadence(s.store, s.project, s.product, "REPLY", s.meta, account_id=911)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["auto_prepare", "auto_prepare_variants"])
async def test_ready_group_draft_rechecks_before_asking_writer(monkeypatch, method):
    s = _scenario(hours=71)
    opportunity = _opportunity()
    opportunity.metadata.update(s.meta)
    opportunity.url = s.meta["action_target_url"]
    candidate = play(s.product, action="STANDALONE_POST")
    gate = SimpleNamespace(store=s.store, project_id=lambda _: s.project, require_target=AsyncMock())
    writer = SimpleNamespace(compose=AsyncMock())
    service = drafting.DistributionActionDraftingService(publisher_access_gate=gate, composer=writer)
    monkeypatch.setattr(drafting.audience_intelligence_service, "find_opportunity", lambda _: opportunity)
    monkeypatch.setattr(drafting, "distribution_execution_service", SimpleNamespace(
        _store=MemoryRuntimeStateStore(), require_active_slot=lambda *_: None,
    ))
    with pytest.raises(TelegramPublishCadenceError, match="GROUP_INTERVAL"):
        await getattr(service, method)(product=SimpleNamespace(id=s.product), play=candidate)
    writer.compose.assert_not_awaited()


def test_legacy_group_receipt_uses_its_remote_peer_and_project_binding():
    s = _scenario(hours=8)
    key = str(s.previous.action.id)
    receipt = s.store.get(RECEIPTS, key)
    data = receipt["metadata"]
    data["remote_peer_id"] = data.pop("source_community_id")
    s.store.put(RECEIPTS, key, receipt)
    assert _delivery(s).blocked_reason == "GROUP_INTERVAL"
    action = s.store.get("distribution_action", key)
    action["distribution_identity_id"] = identity = str(uuid4())
    s.store.put("distribution_action", key, action)
    s.store.put("distribution_identity", identity, {"profile_config": {"customer_project_id": str(uuid4())}})
    assert _delivery(s).last_sent_at is None


@pytest.mark.parametrize("error,unknown", [
    ("PUBLISH_FAILED", True), ("UNRECOGNIZED_ERROR", True), ("PAID_MESSAGE_REQUIRED", False),
    ("WRITE_FORBIDDEN", False), ("TARGET_NO_LONGER_LATEST", False),
    ("COMMUNITY_NOT_ACCESSIBLE", False), ("LATEST_MESSAGE_CHECK_FAILED", False),
])
def test_failure_releases_cadence_only_when_sending_is_ruled_out(error, unknown):
    s = _scenario(hours=8, outcome="FAILED")
    key = str(s.previous.action.id)
    receipt = s.store.get(RECEIPTS, key)
    receipt["metadata"]["error_code"] = error
    s.store.put(RECEIPTS, key, receipt)
    assert _delivery(s).blocked_reason == ("GROUP_DELIVERY_UNKNOWN" if unknown else None)


@pytest.mark.parametrize("price_status", ["PAID_MESSAGE_REQUIRED", "MESSAGE_PRICE_UNKNOWN", "LEGACY"])
def test_review_only_draft_uses_only_free_group_preflight(mixed, price_status):
    m = mixed
    m.plan(m.group)
    key = f"{m.project}:fixture_review_group"
    access = m.store.get("telegram_publisher_access", key)
    access.pop("group_message_free")
    if price_status != "LEGACY":
        access.update(status="PRECHECK_FAILED", reason=price_status)
    m.store.put("telegram_publisher_access", key, access)
    assert not m.sweep().waiting_approval_count
    m.composer.assert_not_awaited()


def test_pilot_interval_does_not_depend_on_workspace_token(monkeypatch):
    s = _scenario(hours=8)
    monkeypatch.setattr(pilot, "resolve_pilot_owner", lambda _: None)
    assert _delivery(s).blocked_reason == "GROUP_INTERVAL"
