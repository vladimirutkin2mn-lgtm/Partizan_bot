"""Scheduled v18.6 draft in an isolated memory store with a recording fake provider."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from test_autonomous_telegram_pending_scope import play as make_play
from test_telegram_writer_v18 import Recorder
from test_workspace_pool_limits import seed_limits
from test_workspace_pool_targets import seed_targets

import app.autonomous_growth as growth
import app.workspace_pool_drafts as drafts
from app.autonomy_service import GrowthMandateService
from app.community_targets import AccountIdentity
from app.config import get_settings
from app.distribution_play_schemas import DistributionPlayGenerationResponse
from app.distribution_schemas import AudienceDistributionMapView, DistributionOpportunityView
from app.product_revisions import product_revision
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_processed_targets import (
    POOL_DRAFTS,
    processed_telegram_target_keys,
    processed_telegram_targets_by_identity,
    telegram_draft_id,
    telegram_target_key,
)
from app.telegram_writer_v18 import PROMPT_VERSION
from app.voice_draft_cache import VoiceDraftCache
from app.workspace_llm_attribution import scheduled_workspace_llm_work
from app.workspace_llm_cost_pilot import _PRODUCT_ID, _PROJECT_ID
from app.workspace_pool_candidates import SenderCandidate
from app.workspace_pool_targets import collect_pool_targets


def seed_pool_plays(store, product_id: UUID, rows, identity_id):
    """Mirror a current, identity-backed portfolio for the observed posts from seed_targets."""
    revision = product_revision(store.get("product_intake", str(product_id))["product"])
    plays, opportunities = [], []
    for row in rows:
        metadata = row["native_snapshot"]
        handle = metadata["handle"]
        play = make_play(product_id).model_copy(update={
            "selected_identity_id": UUID(str(identity_id)), "tactic_id": "telegram_channel_comment",
            "identity_required": True, "opportunity_title": handle, "product_revision_id": revision,
        })
        plays.append(play)
        opportunities.append(DistributionOpportunityView(
            id=play.opportunity_id, icp_id=play.icp_id, platform="TELEGRAM", kind="CHANNEL",
            title=handle, canonical_key=handle, url=f"https://t.me/{handle}",
            metadata={**metadata, "community_fit_pass": True},
        ))
    mapping = AudienceDistributionMapView(
        product_id=product_id, product_revision_id=revision, top_icp_count=len(plays),
        opportunity_count=len(opportunities), opportunities=opportunities,
    )
    portfolio = DistributionPlayGenerationResponse(
        product_id=product_id, product_revision_id=revision, play_count=len(plays),
        plays=plays, ready_count=len(plays), blocked_count=0,
    )
    store.put("audience_distribution_map", str(product_id), mapping.model_dump(mode="json"))
    store.put("distribution_play_generation", str(product_id), portfolio.model_dump(mode="json"))
    return tuple(plays)


@pytest.fixture
def case(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(settings, "persisted_voice_writer_enabled", False)
    store, owner, now = MemoryRuntimeStateStore(), uuid4(), datetime.now(UTC)
    project_id, product_id = UUID(_PROJECT_ID), UUID(_PRODUCT_ID)
    store.put("customer_acquisition_projects", _PROJECT_ID, {"customer_account_id": str(owner)})
    seed_limits(store, project_id, product_id, now=now)
    data = {"id": _PRODUCT_ID, "name": "Demo product", "status": "CONFIRMED"}
    store.put("product_intake", _PRODUCT_ID, {"product": data})
    product = SimpleNamespace(id=product_id, status="CONFIRMED", model_dump=lambda mode: data)
    rows = seed_targets(store, project_id, now=now, count=1)
    play, = seed_pool_plays(store, product_id, rows, uuid4())
    snapshot = collect_pool_targets(store, project_id=project_id, publisher_ids=(101, 102), now=now)
    target, = snapshot.targets
    sender = SenderCandidate(str(uuid4()), AccountIdentity(102), "author_2", 10, 11, now+timedelta(hours=1))
    grant = {"id": str(uuid4()), "enabled": True}
    store.put("pilot_grant", _PROJECT_ID, grant)
    assignment = SimpleNamespace(
        id=grant["id"], owner_id=owner, project_id=project_id, candidate=sender, target=target,
        valid_until=target.valid_until, guards=(*snapshot.guards, ("pilot_grant", _PROJECT_ID, grant, grant)),
    )
    provider = Recorder()
    monkeypatch.setattr(drafts, "get_llm_provider", lambda **_: provider)
    mandates = GrowthMandateService(store)
    return SimpleNamespace(
        store=store, product=product, provider=provider, assignment=assignment, play=play, mandates=mandates,
        mandate=mandates.get(product_id), target=target, project=project_id, owner=owner,
    )


async def prepare(c):
    return await drafts._prepare(c.store, c.product, c.play, c.mandate, c.assignment)


async def test_one_author_one_turn_no_execution_even_after_refresh(case):
    c = case
    assert drafts.matches_play(c.play, c.target, store=c.store)
    first_identity = c.play.selected_identity_id
    results = await asyncio.gather(prepare(c), prepare(c))
    assert sorted(results) == ["BLOCKED", "READY"]
    c.assignment.valid_until = datetime.now(UTC) - timedelta(minutes=1)
    assert await prepare(c) == "BLOCKED"
    [messages] = c.provider.calls
    assert PROMPT_VERSION in messages[0].content
    assert json.loads(messages[1].content)["selected_native_target"]["text"] == c.target.excerpt
    assert str(first_identity) not in messages[1].content
    assert c.play.selected_identity_id == first_identity
    assert not any(c.store.list_namespace(ns) for ns in (
        "distribution_experiment", "distribution_action", "customer_telegram_publish_receipt",
        "campaign_slot", "distribution_identity",
    ))
    [draft] = drafts.read_pool_drafts(c.store, c.assignment)
    assert draft["author"] == "author_2" and draft["community"] == "fiction_0"
    assert draft["text"] == "I'd love to see the next entry."
    assert set(draft) == {"author", "community", "text", "created_at"}
    kwargs = dict(project_id=c.project, product_id=c.product.id)
    assert drafts.read_pool_history(c.store, owner_id=c.owner, **kwargs) == [draft]
    assert not drafts.read_pool_history(c.store, owner_id=uuid4(), **kwargs)
    c.assignment.id = str(uuid4())
    assert not drafts.read_pool_drafts(c.store, c.assignment)
    key = telegram_target_key("COMMENT", c.target.url, c.target.peer_id)
    assert key in processed_telegram_target_keys(c.store, c.product.id, identity_id=uuid4())
    assert key in processed_telegram_targets_by_identity(c.store, c.product.id)["*"]
    with pytest.raises(ValueError, match="already"):
        telegram_draft_id(c.store, c.product.id, first_identity, "COMMENT", c.target.url)
    assert not collect_pool_targets(
        c.store, project_id=c.project, publisher_ids=(101, 102), now=datetime.now(UTC),
    ).targets
    project = c.store.get("customer_acquisition_projects", _PROJECT_ID)
    project["customer_account_id"] = str(uuid4())
    c.store.put("customer_acquisition_projects", _PROJECT_ID, project)
    assert not drafts.read_pool_history(c.store, owner_id=c.owner, **kwargs)


@pytest.mark.parametrize("change", [
    "other_author", "expired", "expired_session", "no_writer", "paused", "revoked", "moved_discussion",
    "post_changed", "different_peer", "used", "different_post", "wrong_audience", "message_id",
])
async def test_refuse_before_generation(case, change, monkeypatch):
    c = case
    if change == "other_author":
        c.assignment.target = replace(c.target, eligible_ids=(101,))
    elif change == "expired":
        c.assignment.valid_until = datetime.now(UTC)
    elif change == "expired_session":
        c.assignment.candidate = replace(c.assignment.candidate, valid_until=datetime.now(UTC))
    elif change == "no_writer":
        monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", False)
    elif change == "paused":
        c.mandates.set_status(c.product.id, growth.GrowthMandateStatus.PAUSED)
    elif change == "revoked":
        c.store.delete("pilot_grant", _PROJECT_ID)
    elif change == "used":
        c.store.put("distribution_experiment", "e", {"product_id": _PRODUCT_ID, "action_id": "a"})
        c.store.put("distribution_action", "a", {
            "platform": "TELEGRAM", "target_url": c.target.url, "action_type": "COMMENT",
            "status": "PREPARED",
        })
    else:
        raw = c.store.get("audience_distribution_map", _PRODUCT_ID)
        metadata = raw["opportunities"][0]["metadata"]
        if change == "moved_discussion":
            metadata["linked_discussion_id"] += 1
        if change == "post_changed":
            metadata["recent_context"][0]["text"] = "Updated while preparing a comment"
        if change == "message_id":
            metadata["recent_context"][0]["message_id"] += 1
        if change == "different_peer":
            metadata["telegram_entity_id"] += 1
        if change == "different_post":
            metadata["action_target_url"] = "https://t.me/fiction_0/1"
        if change == "wrong_audience":
            metadata["community_fit_pass"] = False
        c.store.put("audience_distribution_map", _PRODUCT_ID, raw)
        assert not drafts.matches_play(c.play, c.target, store=c.store)
    try:
        result = await prepare(c)
    except ValueError:
        result = "BLOCKED"
    assert result == "BLOCKED"
    assert not c.store.list_namespace(POOL_DRAFTS)
    assert not c.provider.calls


@pytest.mark.parametrize("outcome", ["provider", "revoked_midflight"])
async def test_quarantine_in_flight_and_never_retry(case, outcome, monkeypatch):
    c = case
    parse = c.provider.parse

    async def uncertain(**kwargs):
        generated = await parse(**kwargs)
        if outcome == "provider":
            raise TimeoutError("private")
        c.store.delete("pilot_grant", _PROJECT_ID)
        return generated

    monkeypatch.setattr(c.provider, "parse", uncertain)
    assert await prepare(c) == "UNKNOWN"
    assert await prepare(c) == "BLOCKED"
    assert len(c.provider.calls) == 1
    assert not drafts.read_pool_drafts(c.store, c.assignment)
    [row] = c.store.list_namespace(POOL_DRAFTS)
    assert row["status"] == "UNKNOWN" and "private" not in str(row) and "text" not in row


@pytest.mark.parametrize("outcome", ["ready_but_no_action", "timeout"])
async def test_no_duplicate_even_without_a_saved_legacy_action(case, outcome):
    c = case
    _, opportunity, target = drafts._selected(c.store, c.play, c.target)
    provider = Recorder()
    if outcome == "timeout":
        provider.parse = AsyncMock(side_effect=TimeoutError)
    composer = drafts.DistributionActionComposer(
        provider=provider, memory_service=drafts.ProjectMarketingMemoryService(c.store),
        voice_cache=VoiceDraftCache(c.store),
    )

    async def legacy():
        return await composer.compose(
            product=c.product, play=c.play, opportunity=opportunity, target=target, policy=None,
        )

    if outcome == "timeout":
        with pytest.raises(TimeoutError):
            await legacy()
    else:
        await legacy()
    assert await prepare(c) == "BLOCKED"
    assert not c.provider.calls and not c.store.list_namespace(POOL_DRAFTS)


async def test_worker_replaces_one_eligible_turn_without_touching_other_plays(case, monkeypatch):
    c = case
    from app import workspace_pool_allocation as allocation

    priority = frozenset({str(c.play.id)})
    monkeypatch.setattr(allocation, "priority_ids", lambda *args: priority)
    monkeypatch.setattr(allocation, "draft_assignment", lambda *args, play, **kw:
                        c.assignment if play.id == c.play.id else None)
    original = SimpleNamespace(play=make_play(c.product.id))
    selected = SimpleNamespace(play=c.play)
    unrelated = SimpleNamespace(play=make_play(c.product.id, action="STANDALONE_POST"))
    items = [original, unrelated, selected]
    monkeypatch.setattr(growth.product_intake_service, "get_product", lambda _: c.product)
    monkeypatch.setattr(growth.distribution_execution_service, "list_experiments", lambda _: [])
    monkeypatch.setattr(growth.distribution_growth_manager_service, "portfolio", lambda *a, **kw:
                        SimpleNamespace(items=items))
    legacy, publish = AsyncMock(side_effect=AssertionError), AsyncMock(side_effect=AssertionError)
    worker = growth.AutonomousGrowthSweepService(
        store=c.store, mandate_service=c.mandates, drafting_service=SimpleNamespace(auto_prepare=legacy),
        telegram_execution_service=SimpleNamespace(execute=publish),
    )
    assert await drafts.route_pool_draft(
        c.store, product=c.product, play=c.play, mandate=c.mandate,
    ) is None
    assert drafts.prioritize_pool_comments(c.store, c.product.id, items) == items
    assert not c.provider.calls
    with scheduled_workspace_llm_work(True):
        order = drafts.prioritize_pool_comments(c.store, c.product.id, items)
        assert order == [selected, unrelated, original]
        result = await worker.run_once(product_id=c.product.id)
    assert items == [original, unrelated, selected]
    assert result.executed_count == result.waiting_approval_count == 0
    assert result.decisions[0].outcome == "SKIPPED" and not result.decisions[0].action_id
    assert not legacy.called and not publish.called
    assert len(c.provider.calls) == 1 and drafts.read_pool_drafts(c.store, c.assignment)
