"""A new search ID must not reopen the same potentially billed group preview."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_telegram_writer_v18 import Recorder, case
from test_voice_profiles import initial, product_data, setup

from app.action_drafting import DistributionActionComposer, DistributionActionDraftingService
from app.config import get_settings
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_group_draft_scope import TelegramGroupDraftScope
from app.voice_draft_cache import VoiceDraftCache

EXCERPT = "Our weekend discussion has moved to an earlier time."


@pytest.fixture
def review(monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", True)
    monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", False)
    store = MemoryRuntimeStateStore()
    project_id, product_id = setup(store)
    product = SimpleNamespace(id=product_id, model_dump=lambda mode: product_data())
    play, opportunity, _ = case(DistributionActionType.STANDALONE_POST, EXCERPT)
    play.platform = DistributionPlatform.TELEGRAM
    play.community_policy_required = False
    scope = TelegramGroupDraftScope(
        project_id=project_id, identity_id=uuid4(), campaign_slot_id=uuid4(), telegram_user_id=56789,
        target_url=opportunity.url, mandate_id=uuid4(), mandate_version=1, peer_id=124567,
    )

    async def generate(provider, binding=scope, *, text=EXCERPT, profiles=None):
        # A new opportunity and a fresh process, backed by the same durable request records.
        opportunity.id = uuid4()
        opportunity.metadata["recent_context"][-1]["text"] = text
        play.selected_identity_id = None if binding else scope.identity_id
        composer = DistributionActionComposer(
            provider=provider, voice_cache=VoiceDraftCache(store), voice_profiles=profiles,
        )
        _, draft = await DistributionActionDraftingService(composer=composer)._compose_single(
            product, play, opportunity, project_id, None, review_scope=binding,
        )
        return draft

    return generate, scope, store, product_id


@pytest.mark.parametrize("persisted", [False, True])
async def test_rediscovery_respects_timeouts_new_context_and_sender(review, monkeypatch, persisted):
    generate, scope, store, product_id = review
    profiles = None
    if persisted:
        monkeypatch.setattr(get_settings(), "persisted_voice_writer_enabled", True)
        profiles, *_ = await initial(store, scope.project_id, product_id)
    failed = SimpleNamespace(parse=AsyncMock(side_effect=TimeoutError("Request may have been billed")))
    with pytest.raises(TimeoutError):
        await generate(failed, profiles=profiles)
    with pytest.raises(RuntimeError, match="ALREADY_RESERVED"):
        await generate(failed, profiles=profiles)
    failed.parse.assert_awaited_once()

    fresh = "The new group discussion is about spring activities."
    writer = Recorder()
    result = await generate(writer, text=fresh, profiles=profiles)
    assert await generate(writer, text=fresh, profiles=profiles) == result
    assert len(writer.calls) == 1
    await generate(writer, replace(scope, telegram_user_id=56790), text=fresh, profiles=profiles)
    await generate(writer, replace(scope, peer_id=124568), text=fresh, profiles=profiles)
    assert len(writer.calls) == 3
    # Sender and peer are cache boundaries only. The writer receives no extra identifiers.
    assert writer.calls[0] == writer.calls[1] == writer.calls[2]


async def test_executable_group_posts_keep_their_own_per_opportunity_requests(review):
    generate, _, _, _ = review
    writer = Recorder()
    await generate(writer)
    await generate(writer)
    assert len(writer.calls) == 1
    await generate(writer, None)
    await generate(writer, None)
    assert len(writer.calls) == 3
    assert writer.calls[0] == writer.calls[1] == writer.calls[2]


async def test_legacy_writer_keeps_its_previous_request_identity(review, monkeypatch):
    monkeypatch.setattr(get_settings(), "telegram_writer_v18_enabled", False)
    generate, _, _, _ = review
    writer = Recorder()
    await generate(writer)
    await generate(writer)
    assert len(writer.calls) == 2
