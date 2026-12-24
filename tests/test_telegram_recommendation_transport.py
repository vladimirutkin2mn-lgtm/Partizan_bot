"""Telegram channel recommendations, exercised offline with native Telethon objects."""

from types import SimpleNamespace

import pytest
import telethon
from telethon.errors import FloodPremiumWaitError, FloodWaitError, UsernameNotOccupiedError
from telethon.tl.functions.channels import GetChannelRecommendationsRequest
from telethon.tl.functions.contacts import ResolveUsernameRequest
from telethon.tl.types import Channel, ChatPhotoEmpty, InputChannel, PeerChannel, PeerUser, Username
from telethon.tl.types.contacts import ResolvedPeer
from telethon.tl.types.messages import Chats

from app.telegram_research import (
    TelegramFloodWaitError,
    TelegramResearchConnector,
    TelegramResearchUnavailableError,
    TelethonTelegramResearchTransport,
)


def channel(key=12, name="seed_books", **flags):
    return Channel(
        id=key, title="Books", photo=ChatPhotoEmpty(), date=None, username=name,
        broadcast=flags.pop("broadcast", True), access_hash=flags.pop("access_hash", -98459), **flags,
    )


@pytest.fixture
def native(monkeypatch):
    state = SimpleNamespace(
        resolved=ResolvedPeer(PeerChannel(12), [channel()], []),
        response=Chats([]), authorized=True, calls=[], options=[], disconnected=False,
    )

    class Client:
        def __init__(self, session, api_id, api_hash, **options):
            state.options.append(options)

        async def connect(self):
            pass

        async def disconnect(self):
            state.disconnected = True

        async def is_user_authorized(self):
            return state.authorized

        async def __call__(self, request):
            state.calls.append(request)
            if isinstance(request, ResolveUsernameRequest):
                result = state.resolved
            else:
                assert isinstance(request, GetChannelRecommendationsRequest)
                result = state.response
            if isinstance(result, Exception):
                raise result
            return result

    monkeypatch.setattr(telethon, "TelegramClient", Client)
    monkeypatch.setattr(telethon.sessions, "StringSession", lambda _: None)
    state.transport = TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")
    state.connector = TelegramResearchConnector(state.transport)
    return state


async def recommend(native, seed=12, handle="seed_books"):
    return await native.connector.recommend_public_channels(seed_entity_id=seed, seed_handle=handle)


async def test_only_public_broadcast_aliases_from_one_seeded_request(native):
    native.resolved.chats = [
        channel(777, "unrelated"),
        channel(name="current_name", usernames=[Username("Seed_Books", active=True)]),
    ]
    native.response = Chats([
        channel(12, "self_link"), channel(14, "current_name"),
        channel(10, "group_chat", megagroup=True), channel(15, "direct_messages", monoforum=True),
        channel(11, "books_hub", broadcast=False), channel(17, "mybooks_bot"),
        channel(13, "BOOKS_News", usernames=[Username("archived", active=False), Username("bad/link", True)]),
        channel(18, None), channel(19, "joinchat"), channel(-1, "negative"), channel(0, "unknown"),
        channel(23, None, usernames=[Username("club_books", active=True)]),
        channel(13, "new_books"), SimpleNamespace(id=32, broadcast=True, username="books_extra"),
    ])
    assert native.connector.supports_channel_recommendations
    assert await recommend(native, handle="@Seed_Books") == [
        (13, ("books_news", "new_books")), (23, ("club_books",)),
    ]
    first, second = native.calls
    assert isinstance(first, ResolveUsernameRequest) and first.username == "seed_books"
    assert isinstance(second, GetChannelRecommendationsRequest)
    assert second.channel == InputChannel(12, -98459)
    assert native.disconnected
    options, = native.options
    assert options["request_retries"] == options["connection_retries"] == 0
    assert options["flood_sleep_threshold"] == 0
    assert not options["auto_reconnect"] and not options["receive_updates"]


@pytest.mark.parametrize("peer,seed", [
    (PeerUser(12), channel()), (PeerChannel(13), channel()), (PeerChannel(12), channel(13)),
    (PeerChannel(12), channel(name="renamed")), (PeerChannel(12), channel(broadcast=False)),
    (PeerChannel(12), channel(megagroup=True)), (PeerChannel(12), channel(monoforum=True)),
    (PeerChannel(12), channel(min=True)), (PeerChannel(12), channel(access_hash=None)),
    (PeerChannel(12), channel(access_hash=0)), (PeerChannel(12), channel(name=None)),
])
async def test_unverified_seed_never_triggers_global_or_unrelated_suggestions(native, peer, seed):
    native.resolved = ResolvedPeer(peer, [seed], [])
    assert await recommend(native) is None
    assert len(native.calls) == 1 and isinstance(native.calls[0], ResolveUsernameRequest)
    assert native.disconnected


async def test_missing_username_is_distinct_from_no_suggestions(native):
    valid = native.resolved
    native.resolved = UsernameNotOccupiedError(None)
    assert await recommend(native) is None
    native.resolved = valid
    assert await recommend(native) == []
    assert [type(req) for req in native.calls] == [
        ResolveUsernameRequest, ResolveUsernameRequest, GetChannelRecommendationsRequest,
    ]


async def test_response_is_limited_before_filtering_and_does_not_request_a_second_page(native):
    native.response = Chats([channel(i, f"books_{i}") for i in range(100, 201)])
    assert await recommend(native) == [(i, (f"books_{i}",)) for i in range(100, 200)]
    assert len(native.calls) == 2


async def test_discussion_hint_prioritizes_inspection_but_never_becomes_an_action(native):
    native.response = Chats([
        channel(31, "books_first"), channel(44, "club_books", has_link=True),
        channel(29, "books_third"), channel(26, "club_lit", has_link=True),
    ])
    assert await recommend(native) == [
        (44, ("club_books",)), (26, ("club_lit",)), (31, ("books_first",)), (29, ("books_third",)),
    ]
    assert len(native.calls) == 2


@pytest.mark.parametrize("target,requested", [("resolved", False), ("response", True)])
@pytest.mark.parametrize("failure", [FloodWaitError, FloodPremiumWaitError, OSError])
async def test_failure_reports_the_actual_step_without_retry_or_sensitive_data(
    native, target, requested, failure,
):
    error = failure("private value") if failure is OSError else failure(None, capture=69123)
    setattr(native, target, error)
    expected = TelegramResearchUnavailableError if failure is OSError else TelegramFloodWaitError
    with pytest.raises(expected) as caught:
        await recommend(native)
    assert caught.value.recommendation_requested is requested
    if failure is not OSError:
        assert caught.value.seconds == 69123
    assert "private value" not in str(caught.value)
    assert len(native.calls) == 1 + int(requested)
    assert native.disconnected


async def test_disabled_or_malformed_seed_does_not_open_a_session(native):
    for seed, handle in [(0, "seed_books"), (True, "seed_books"), (12, "joinchat"), (12, "bad/name")]:
        assert await recommend(native, seed, handle) is None
    assert not TelegramResearchConnector(object()).supports_channel_recommendations
    native.connector = TelegramResearchConnector(native.transport, known_handle_limit=0)
    assert not native.connector.supports_channel_recommendations
    with pytest.raises(TelegramResearchUnavailableError):
        await recommend(native)
    assert not native.options


async def test_no_authorization_prevents_the_public_lookup(native):
    native.authorized = False
    with pytest.raises(TelegramResearchUnavailableError) as caught:
        await recommend(native)
    assert not caught.value.recommendation_requested
    assert not native.calls and native.disconnected
