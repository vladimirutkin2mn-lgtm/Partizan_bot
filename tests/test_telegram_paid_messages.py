"""Offline account-scoped checks for group messages that cost Telegram Stars."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from telethon.errors import RPCError, UserNotParticipantError
from telethon.tl.functions.channels import GetFullChannelRequest, GetParticipantRequest
from telethon.tl.types import Channel, ChatPhotoEmpty

from app.customer_telegram_communities import CustomerTelegramCommunityService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService
from app.telegram_target_selection import TelegramTargetSelection, selection_row

HANDLE = "example_group"
TARGET = f"https://t.me/{HANDLE}"
PEER = 2345


class GroupClient:
    def __init__(self):
        self.entity = Channel(
            id=PEER, title="Group", username=HANDLE, photo=ChatPhotoEmpty(), date=None,
            megagroup=True, send_paid_messages_stars=200,
        )
        self.account = 777
        self.member = True
        self.full = SimpleNamespace(id=PEER, send_paid_messages_stars=200)
        self.get_me = AsyncMock(side_effect=lambda: SimpleNamespace(id=self.account))
        self.get_entity = AsyncMock(return_value=self.entity)
        self.get_messages = AsyncMock(return_value=SimpleNamespace(id=7))
        self.connect = AsyncMock()
        self.disconnect = AsyncMock()
        self.is_user_authorized = AsyncMock(return_value=True)
        self.requests = []

    async def __call__(self, request):
        self.requests.append(type(request))
        if isinstance(request, GetParticipantRequest):
            if not self.member:
                raise UserNotParticipantError(request)
            return SimpleNamespace(participant=SimpleNamespace())
        if isinstance(request, GetFullChannelRequest):
            assert request.channel is self.entity
            if isinstance(self.full, Exception):
                raise self.full
            return SimpleNamespace(full_chat=self.full)
        raise AssertionError("Unexpected RPC")


def connection(store, project, account):
    store.put("customer_telegram_connection", str(project), {"status": "ACTIVE", "telegram_user_id": account})


@pytest.fixture
def scope():
    project, store, client = uuid4(), MemoryRuntimeStateStore(), GroupClient()
    connection(store, project, client.account)
    memory = TelegramCommunityRestrictionMemory(store)
    preflight = TelegramOpportunityPreflightService(
        session_provider=lambda _: "test-only", client_factory=lambda _: client, restriction_memory=memory,
    )
    return project, store, client, memory, preflight


@pytest.mark.parametrize("member", [True, False])
@pytest.mark.parametrize("mode", ["STANDALONE_POST", "GROUP_REPLY", None])
async def test_paid_group_blocks_drafts_and_join_but_is_not_a_ban(scope, member, mode):
    project, _, client, memory, service = scope
    client.member = member
    url = f"{TARGET}/7" if mode == "GROUP_REPLY" else TARGET
    result = await service.check_target(project, url, mode) if mode else await service.check_community(
        project, HANDLE,
    )
    assert result.status == "PRECHECK_FAILED" and not result.recoverable
    assert result.reason == "PAID_MESSAGE_REQUIRED" and result.required_stars == 200
    assert memory.get(project, HANDLE) is None
    record = memory.latest_access(project, HANDLE)
    assert record["reason"] == result.reason and record["required_stars"] == 200
    assert record["peer_id"] == PEER and "peer_id" not in result.public_dict()
    assert client.requests.count(GetFullChannelRequest) == 1
    assert set(client.requests) <= {GetFullChannelRequest, GetParticipantRequest}
    if mode:
        row = selection_row(mode, url, result)
        assert row.access_failure == "PAID_MESSAGE_REQUIRED" and row.required_stars == 200
        payload = {"total": 1, "partial": False, "targets": [row.model_dump()]}
        assert TelegramTargetSelection.from_saved(payload, 0)


@pytest.mark.parametrize("full", [
    None, SimpleNamespace(id=PEER), SimpleNamespace(id=PEER + 1, send_paid_messages_stars=0),
    SimpleNamespace(id=PEER, send_paid_messages_stars=False), TimeoutError("private diagnostic"),
])
async def test_uncertain_price_never_allows_joins_or_text_generation(scope, full):
    project, _, client, memory, service = scope
    client.full, client.member = full, False
    result = await service.check_community(project, HANDLE)
    assert result.status == "PRECHECK_FAILED" and result.reason == "MESSAGE_PRICE_UNKNOWN"
    assert result.required_stars is None and not result.recoverable
    assert "private" not in str(memory.latest_access(project, HANDLE))
    assert memory.get(project, HANDLE) is None


async def test_free_no_extra_query_exemption_and_change_of_account(scope):
    project, store, client, memory, service = scope
    client.entity.send_paid_messages_stars = None
    assert (await service.check_community(project, HANDLE)).execution_ready
    assert client.requests == [GetParticipantRequest]
    client.entity.send_paid_messages_stars = 300
    assert (await service.check_community(project, HANDLE)).required_stars == 200
    connection(store, project, 778)
    assert memory.latest_access(project, HANDLE) is None
    client.account, client.full.send_paid_messages_stars = 778, 0
    assert (await service.check_community(project, HANDLE)).execution_ready
    assert memory.latest_access(project, HANDLE).get("required_stars") is None
    client.full.send_paid_messages_stars = 321
    assert (await service.check_community(project, HANDLE)).required_stars == 321


async def test_unavailable_group_stops_before_generation_and_retains_audience(scope, monkeypatch):
    from app.action_drafting import DistributionActionDraftingService
    from app.telegram_community_registry import TelegramCommunityRegistry
    from app.telegram_publisher_access import TelegramPublisherAccessError, TelegramPublisherAccessGate

    project, store, _, _, preflight = scope
    product = uuid4()
    store.put("customer_acquisition_projects", str(project), {
        "id": str(project), "product_id": str(product),
        "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
    })
    now = datetime.now(UTC)
    metadata = {
        "handle": HANDLE, "telegram_entity_id": PEER, "surface_kind": "GROUP",
        "native_research_status": "VERIFIED", "community_fit_pass": True,
        "group_evidence_version": 1, "member_count": 23, "source_checked_at": now.isoformat(),
        "action_target_mode": "STANDALONE_POST", "action_target_url": TARGET,
        "action_target_specific": False, "surface_capabilities": {"standalone_post": "AVAILABLE"},
        "recent_context": [{
            "message_id": 34, "published_at": now.isoformat(), "text": "What is the plan for the meeting?",
        }],
    }
    TelegramCommunityRegistry(store).upsert(
        product_id=product, canonical_key=f"telegram:{PEER}:community", title="Group",
        url=TARGET, kind="GROUP", metadata=metadata,
    )
    gate = TelegramPublisherAccessGate(store, preflight)
    composer = SimpleNamespace(compose=AsyncMock())
    drafting = DistributionActionDraftingService(composer=composer, publisher_access_gate=gate)
    monkeypatch.setattr(
        "app.action_drafting.audience_intelligence_service.find_opportunity",
        lambda _: SimpleNamespace(url=TARGET, metadata=metadata),
    )
    play = SimpleNamespace(
        status="READY", platform="TELEGRAM", action_type="STANDALONE_POST", opportunity_id=uuid4(),
    )
    with pytest.raises(TelegramPublisherAccessError, match="PAID_MESSAGE_REQUIRED"):
        await drafting._draft_single(product=SimpleNamespace(id=product), play=play, project_id=project)
    composer.compose.assert_not_awaited()
    cards = CustomerTelegramCommunityService(store)
    [card] = cards.for_project(project)
    assert card.write_access_failure == "PAID_MESSAGE_REQUIRED" and card.required_stars == 200
    assert card.write_access_state == "RECHECK_REQUIRED" and card.standalone_target_url is None
    assert card.audience_decision == "CONFIRMED"
    assert "peer_id" not in card.model_dump_json()
    [later] = cards.for_project(project, now=now + timedelta(hours=7))
    assert later.required_stars is None and later.write_access_failure is None
    assert later.write_access_state != "READY"
    connection(store, project, 778)
    [other] = cards.for_project(project)
    assert other.required_stars is None and other.write_access_failure is None


async def test_price_from_provider_is_not_a_ban_and_replay_cannot_replace_newer_access(scope):
    project, _, client, memory, service = scope
    receipt = SimpleNamespace(
        created_at=datetime.now(UTC), outcome="FAILED",
        metadata={
            "error_code": "PAID_MESSAGE_REQUIRED", "target_username": HANDLE, "telegram_user_id": 777,
            "source_community_id": PEER, "required_stars": 190,
        },
    )
    memory.observe_publish_receipt(project, receipt)
    assert memory.latest_access(project, HANDLE)["required_stars"] == 190
    assert memory.get(project, HANDLE) is None
    client.entity.send_paid_messages_stars = None
    assert (await service.check_community(project, HANDLE)).execution_ready
    memory.observe_publish_receipt(project, receipt)
    assert memory.latest_access(project, HANDLE)["status"] == "READY"


@pytest.mark.parametrize(("code", "stars"), [
    ("ALLOW_PAYMENT_REQUIRED_200", 200), ("ALLOW_PAYMENT_REQUIRED", 0), ("SLOWMODE_WAIT_200", None),
    ("ALLOW_PAYMENT_REQUIRED_10 private diagnostic", None), ("ALLOW_PAYMENT_REQUIRED_-1", None),
])
def test_provider_refusal_is_recognized_from_rpc_code_only(code, stars):
    from app.telegram_paid_messages import paid_message_error_price

    assert paid_message_error_price(RPCError(None, code, 403)) == stars
    assert paid_message_error_price(TimeoutError(code)) is None


async def test_linked_paid_discussion_is_not_a_free_fallback(scope):
    from app.telegram_comment_access import ensure_comment_access

    _, _, client, _, _ = scope
    channel = SimpleNamespace(id=123)
    discussion = SimpleNamespace(linked_chat_id=PEER)
    provider = AsyncMock(side_effect=[
        SimpleNamespace(full_chat=discussion, chats=[client.entity]), SimpleNamespace(full_chat=client.full),
    ])
    access = await ensure_comment_access(provider, channel, allow_join=True)
    assert access.status == "PRECHECK_FAILED" and access.error_type == "PAID_MESSAGE_REQUIRED"
    assert access.required_stars == 200
    assert provider.await_count == 2
    assert all(isinstance(call.args[0], GetFullChannelRequest) for call in provider.await_args_list)
