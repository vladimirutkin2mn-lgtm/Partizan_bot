"""A group may move once between native research and publisher preflight."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_telegram_draft_ranking import QUESTION
from test_telegram_draft_ranking import mixed as mixed
from test_telegram_group_review_end_to_end import ACCOUNT_ID, GROUP_URL

from app.audience_intelligence_service import audience_intelligence_service
from app.autonomous_opportunity_refresh import AutonomousOpportunityRefreshService
from app.icp_service import icp_service
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService

NEW_QUESTION = "Какая книга больше всего понравилась на встрече?"
NEW_STATEMENT = "В новом клубе стало тише, можно познакомиться и спокойно поговорить."


class _Preflight(TelegramOpportunityPreflightService):
    # Use the actual preflight on the manual refresh, while the sweep fixture stays offline.
    check_target = TelegramOpportunityPreflightService.check_target


def _refresh(
    m, monkeypatch, *, text=NEW_QUESTION, first=None, second=None, denied=False, adaptive=False,
    concurrent=False, members=None,
):
    now = datetime.now(UTC)
    old = {
        "url": f"{GROUP_URL}/42", "message_id": 42, "text": QUESTION,
        "published_at": (now - timedelta(minutes=3)).isoformat(),
    }
    meta = {**m.group.metadata, "recent_context": [old], "source_checked_at": now.isoformat()}
    group = m.group.model_copy(update={"id": uuid4(), "metadata": meta})
    m.plan(group)
    registry = TelegramCommunityRegistry(m.store)
    registry.upsert(
        product_id=m.product.id, canonical_key=group.canonical_key, title=group.title,
        url=GROUP_URL, kind="GROUP", metadata=meta,
    )
    peer = meta["telegram_entity_id"]
    new = SimpleNamespace(
        id=43, peer_id=SimpleNamespace(channel_id=peer), out=False,
        date=now - timedelta(minutes=1), message=text,
    )
    vars(new).update(first or {})
    last = SimpleNamespace(**{**vars(new), **(second or {})})
    entity = SimpleNamespace(id=peer, megagroup=True, participants_count=members)
    client = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True),
        get_entity=AsyncMock(return_value=entity),
        get_messages=AsyncMock(side_effect=[[new], [last]]),
        get_me=AsyncMock(return_value=SimpleNamespace(id=ACCOUNT_ID)),
    )
    preflight = _Preflight(
        session_provider=lambda _: "fixture", client_factory=lambda _: client,
        restriction_memory=TelegramCommunityRestrictionMemory(m.store),
    )

    async def write_status(*_):
        if concurrent:
            current = {**old, "message_id": 45, "url": f"{GROUP_URL}/45"}
            registry.upsert(
                product_id=m.product.id, canonical_key=group.canonical_key, title=group.title,
                url=GROUP_URL, kind="GROUP",
                metadata={
                    **meta, "recent_context": [current], "source_checked_at": datetime.now(UTC).isoformat(),
                },
            )
        return ("NO_WRITE_ACCESS", "WRITE_ACCESS_RIGHTS_BLOCKED") if denied else ("READY", None)

    preflight._group_write_status = write_status
    monkeypatch.setattr(icp_service, "get", lambda product: SimpleNamespace(icps=[]))
    audience = SimpleNamespace(
        discover=AsyncMock(return_value=audience_intelligence_service.get(m.product.id)),
        update_opportunity=audience_intelligence_service.update_opportunity,
    )
    worker = AutonomousOpportunityRefreshService(
        store=m.store, telegram_preflight_service=preflight, audience_service=audience,
    )
    if adaptive:
        async def rediscover(*_, **__):
            current = audience_intelligence_service.get(m.product.id)
            merged = audience_intelligence_service._merge_opportunities(current.opportunities, [group])
            return current.model_copy(update={"opportunities": merged})
        audience.discover_with_hints = rediscover
        monkeypatch.setattr(worker, "_adaptive_discovery_hints", lambda **_: ["one hint"])
    m.store.delete("autonomous_opportunity_refresh", str(m.product.id))
    [result] = asyncio.run(worker.run_once(product_id=m.product.id, force=True))
    assert result["status"] == "REFRESHED", result
    assert result["adaptive_discovery_rounds"] == (2 if adaptive else 1)
    assert text not in str(result)
    [row] = result["telegram_target_selection"]["targets"]
    [saved] = registry.list_for_product(m.product.id)
    checked = registry.hydrate_metadata(saved)
    assert checked["action_target_mode"] == "STANDALONE_POST"
    expected = 45 if concurrent else 43 if row["access"] == "READY" else 42
    assert checked["recent_context"][0]["message_id"] == expected
    if expected == 43 and members is None:
        assert checked["group_size_checked_at"] == now.isoformat()
    m.composer.assert_not_awaited()
    return row, client.get_messages.await_count


@pytest.mark.parametrize("adaptive", [False, True])
@pytest.mark.parametrize("text,mode,reason,url", [
    (NEW_QUESTION, "GROUP_REPLY", "REPLY_QUESTION", f"{GROUP_URL}/43"),
    (NEW_STATEMENT, "STANDALONE_POST", "NO_CUE", GROUP_URL),
])
def test_refresh_uses_one_exact_new_target(mixed, monkeypatch, text, mode, reason, url, adaptive):
    row, reads = _refresh(mixed, monkeypatch, text=text, adaptive=adaptive)
    assert reads == 2, row
    assert row["mode"] == mode and row["format_reason"] == reason, row
    assert row["latest_message_id"] == 43 and row["reason"] == "GROUP_DRAFT_AVAILABLE", row
    assert mixed.sweep().waiting_approval_count == 1
    [draft] = mixed.queue()
    assert draft["target_url"] == url
    mixed.sweep()
    assert len(mixed.queue()) == mixed.composer.await_count == 1


@pytest.mark.parametrize("text", [NEW_QUESTION, NEW_STATEMENT], ids=["reply", "standalone"])
@pytest.mark.parametrize("options,reason", [
    ({"second": {"id": 44}}, "TARGET_NO_LONGER_LATEST"),
    ({"second": {"message": "Где будет клуб на следующей неделе?"}}, "TARGET_MESSAGE_CHANGED"),
    ({"second": {"out": True}}, "TARGET_MESSAGE_CHANGED"),
    ({"concurrent": True}, "TARGET_MESSAGE_CHANGED"),
    ({"denied": True}, "NO_WRITE_ACCESS"),
])
def test_new_target_gets_no_second_retry_or_bypass(mixed, monkeypatch, text, options, reason):
    row, reads = _refresh(mixed, monkeypatch, text=text, adaptive=True, **options)
    assert reads == 2 and row.get("access_failure", row["access"]) == reason, row
    assert not mixed.sweep().waiting_approval_count
    assert not mixed.queue()
    mixed.composer.assert_not_awaited()


def test_group_now_too_small_cannot_move(mixed, monkeypatch):
    row, reads = _refresh(mixed, monkeypatch, members=5)
    assert reads == 1 and row["access"] == "PRECHECK_FAILED"
    assert not mixed.sweep().waiting_approval_count
    mixed.composer.assert_not_awaited()


@pytest.mark.parametrize("first", [
    {"out": True}, {"out": None}, {"peer_id": None}, {"media": object()},
    {"message": "Привіт, як ви сьогодні проводите вечір?"},
    {"message": "Как вам эта ссылка https://t.me/example/123 ?"},
    {"date": datetime.now(UTC) - timedelta(days=2)},
])
def test_no_move_for_unverified_or_unsupported_messages(mixed, monkeypatch, first):
    intake = mixed.store.get("product_intake", str(mixed.product.id))
    mixed.store.put("product_intake", str(mixed.product.id), {
        **intake, "product": {**intake["product"], "telegram_search_languages": ["ru", "en"]},
    })
    row, reads = _refresh(mixed, monkeypatch, first=first, adaptive=True)
    assert reads == 1 and row["access"] == "PRECHECK_FAILED", row
    assert not mixed.sweep().waiting_approval_count
    mixed.composer.assert_not_awaited()
