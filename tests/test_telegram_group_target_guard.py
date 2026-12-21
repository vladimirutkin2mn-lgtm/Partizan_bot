"""Ready plays cannot use an earlier positive snapshot to bypass the current registry."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_telegram_publisher_access_early import setup_publisher

from app.action_drafting import DistributionActionDraftingService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_group_target_guard import group_target_allowed
from app.telegram_publisher_access import TelegramPublisherAccessError, TelegramPublisherAccessGate

GROUP = "https://t.me/example_group"


def _publisher(**changes):
    store = MemoryRuntimeStateStore()
    product, project = setup_publisher(store)
    now = datetime.now(UTC).isoformat()
    metadata = {
        "handle": "example_group", "telegram_entity_id": 123, "surface_kind": "GROUP",
        "native_research_status": "VERIFIED", "community_fit_pass": True,
        "group_evidence_version": 1, "member_count": 23, "source_checked_at": now,
        "recent_context": [{
            "message_id": 34, "published_at": now, "text": "Can we use this title for the next meeting?",
        }],
    }
    TelegramCommunityRegistry(store).upsert(
        product_id=product, canonical_key="telegram:123:community", title="Meetings",
        url=GROUP, kind="GROUP", metadata={**metadata, **changes},
    )
    return store, product, project, metadata


def test_group_guard_binds_product_handle_peer_and_current_language_selection():
    store, product, _, _ = _publisher()
    assert group_target_allowed(store, product, "Example_Group", 123)
    assert not group_target_allowed(store, uuid4(), "example_group", 123)
    assert not group_target_allowed(store, product, "another_group", 123)
    for peer in (None, -123, "123", 321, True):
        assert not group_target_allowed(store, product, "example_group", peer)
    store.put("product_intake", str(product), {"product": {"telegram_search_languages": ["ru"]}})
    assert not group_target_allowed(store, product, "example_group", 123)


@pytest.mark.asyncio
@pytest.mark.parametrize("action_type", ["STANDALONE_POST", "REPLY"])
@pytest.mark.parametrize("method", ["_draft_single", "auto_prepare_variants"])
@pytest.mark.parametrize("change", [
    {"member_count": 5}, {"group_evidence_version": None},
    {"audience_decision": "REJECTED"}, {"recent_context": []},
])
async def test_unfit_group_stops_ready_play_before_preflight_or_generation(
    monkeypatch, action_type, method, change,
):
    store, product, project, old_metadata = _publisher(**change)
    preflight = AsyncMock()
    gate = TelegramPublisherAccessGate(store, preflight)
    service = DistributionActionDraftingService(publisher_access_gate=gate)
    target = GROUP + ("/34" if action_type == "REPLY" else "")
    opportunity = SimpleNamespace(url=GROUP, metadata={**old_metadata, "action_target_url": target})
    monkeypatch.setattr(
        "app.action_drafting.audience_intelligence_service.find_opportunity", lambda _: opportunity,
    )
    play = SimpleNamespace(
        status="READY", platform="TELEGRAM", action_type=action_type, opportunity_id=uuid4(),
    )
    with pytest.raises(TelegramPublisherAccessError, match="suitability"):
        await getattr(service, method)(product=SimpleNamespace(id=product), play=play, project_id=project)
    assert not preflight.mock_calls


@pytest.mark.asyncio
async def test_suitable_group_still_requires_current_write_permission():
    store, product, project, metadata = _publisher()
    preflight = AsyncMock()
    preflight.check_community.return_value = SimpleNamespace(status="NO_WRITE_ACCESS", reason="denied")
    gate = TelegramPublisherAccessGate(store, preflight)
    play = SimpleNamespace(platform="TELEGRAM", action_type="STANDALONE_POST")
    with pytest.raises(TelegramPublisherAccessError, match="NO_WRITE_ACCESS"):
        await gate.require_target(product, play, SimpleNamespace(url=GROUP, metadata=metadata))
    preflight.check_community.assert_awaited_once_with(project, "example_group")
    preflight.check_target.assert_not_awaited()
