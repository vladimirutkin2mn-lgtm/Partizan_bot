"""Hub discovery reads only bounded public channel history, offline."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import telethon
from telethon.errors import FloodPremiumWaitError, FloodWaitError, UsernameNotOccupiedError
from telethon.tl.functions.contacts import ResolveUsernameRequest
from telethon.tl.functions.messages import GetHistoryRequest
from telethon.tl.types import (
    Channel,
    ChatPhotoEmpty,
    InlineButtonTypeUrl,
    InputPeerChannel,
    KeyboardInlineButton,
    KeyboardInlineButtonRow,
    Message,
    MessageEntityMention,
    MessageEntityMentionName,
    MessageEntityTextUrl,
    MessageEntityUrl,
    PeerChannel,
    PeerUser,
    ReplyInlineMarkup,
    Username,
)
from telethon.tl.types.contacts import ResolvedPeer

from app import telegram_search_ab as ab
from app.telegram_public_post_links import hub_public_handles, message_references
from app.telegram_research import (
    MAX_HUB_HANDLES,
    MAX_HUB_HISTORY,
    TelegramFloodWaitError,
    TelegramHubPost,
    TelegramResearchConnector,
    TelegramResearchUnavailableError,
    TelethonTelegramResearchTransport,
)


def channel(key=12, name="seed_books", **flags):
    return Channel(
        id=key, title="Books", photo=ChatPhotoEmpty(), date=None, username=name,
        broadcast=flags.pop("broadcast", True), access_hash=flags.pop("access_hash", -98459), **flags,
    )


def post(key, body, **fields):
    return Message(
        id=key, peer_id=fields.pop("peer_id", PeerChannel(12)),
        date=fields.pop("date", datetime.now(UTC)), message=body, **fields,
    )


def mentions(body, text):
    start = body.index(text)
    return MessageEntityMention(len(body[:start].encode("utf-16-le")) // 2, len(text))


def test_extracts_large_hub_from_text_entities_and_raw_buttons_without_writer_cap():
    names = tuple(f"book_{index:03}" for index in range(30))
    body = "\n".join(f"https://t.me/{name.upper()}/123" for name in names) + (
        "\nhttps://telegram.me/s/Preview_Books/123, t.me/plain_books "
        "😀 @mention_books @unchecked_name mail@example.org\n"
        "t.me/BOOK_001 https://t.me/seed_books t.me/seed_alias/123 "
        "t.me/+invite123 t.me/c/123/42 t.me/joinchat/invite t.me/books_bot "
        "t.me/share t.me/oauth t.me/auction "
        "https://example.org/t.me/fake_books https://t.me.example.org/fake_books "
        "https://attacker@t.me/fake_books http://t.me/unsafe_books t.me/fake_books/extra"
    )
    message = post(43, body, entities=[
        mentions(body, "@mention_books"),
        MessageEntityMentionName(0, 6, 456),
        MessageEntityTextUrl(0, 8, "https://t.me/Hidden_Books?single=secret"),
        MessageEntityTextUrl(0, 8, "https://t.me/c/123/456"),
        MessageEntityTextUrl(0, 8, "https://t.me/fake_books:23"),
    ], reply_markup=ReplyInlineMarkup([KeyboardInlineButtonRow([
        KeyboardInlineButton("Group", InlineButtonTypeUrl("https://telegram.me/button_books/55")),
        KeyboardInlineButton("Private", InlineButtonTypeUrl("https://t.me/+secret")),
    ])]))
    assert hub_public_handles(message, own_handles=("seed_books", "seed_alias")) == (
        *names, "preview_books", "plain_books", "hidden_books", "button_books", "mention_books",
    )
    # Existing snapshots and drafts must still use the ordinary six-post cap.
    assert len(message_references(message, own_handle="seed_books")[0]) == 6


def test_native_mentions_are_not_guessed_from_emails_partial_names_or_numeric_users():
    body = "😀 @real_books mail@other_books.com @partial_books_more @invalid_bot"
    message = post(14, body, entities=[
        mentions(body, "@real_books"), mentions(body, "@other_books"),
        mentions(body, "@partial_books"), mentions(body, "@invalid_bot"),
        MessageEntityMentionName(3, 7, 42),
        MessageEntityMention(1, 10),  # starts inside a surrogate pair
        MessageEntityMention(1000, 10),
    ])
    assert hub_public_handles(message) == ("real_books",)


def test_native_visible_url_entity_keeps_url_next_to_emoji():
    url = "https://t.me/entity_books"
    body = "😀 " + url + "🌟"
    entity = MessageEntityUrl(len("😀 ".encode("utf-16-le")) // 2, len(url))
    assert hub_public_handles(post(14, body, entities=[entity])) == ("entity_books",)


@pytest.fixture
def native(monkeypatch):
    state = SimpleNamespace(
        resolved=ResolvedPeer(PeerChannel(12), [channel()], []),
        history=SimpleNamespace(messages=[]), authorized=True, calls=[], options=[], disconnected=False,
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
                assert isinstance(request, GetHistoryRequest)
                result = state.history
            if isinstance(result, Exception):
                raise result
            return result

        async def get_messages(self, *args, **kwargs):
            pytest.fail("Paged Telethon helper would violate one-history-RPC budget")

    monkeypatch.setattr(telethon, "TelegramClient", Client)
    monkeypatch.setattr(telethon.sessions, "StringSession", lambda _: None)
    state.transport = TelethonTelegramResearchTransport(api_id=1, api_hash="test", session_string="test")
    state.connector = TelegramResearchConnector(state.transport)
    return state


async def hubs(native, seed=12, handle="seed_books"):
    return await native.connector.find_public_channel_hubs(seed_entity_id=seed, seed_handle=handle)


async def test_one_public_source_one_raw_history_request_no_writer_or_followups(native):
    native.resolved.chats = [channel(name="seed_alias", usernames=[Username("Seed_Books", active=True)])]
    names = tuple(f"book_{index:03}" for index in range(32))
    body = "\n".join(f"t.me/{name}" for name in names)
    native.history.messages = [
        post(10, body + "\nt.me/seed_alias"),
        post(9, "t.me/book_001 t.me/book_002 t.me/one_new_book"),
        post(8, "t.me/book_010 t.me/pair_only"),
        post(7, "t.me/book_001 t.me/book_002 t.me/old_book", date=datetime.now(UTC) - timedelta(days=91)),
        post(6, "t.me/book_001 t.me/book_002 t.me/future_book", date=datetime.now(UTC) + timedelta(days=1)),
        post(5, "t.me/book_001 t.me/book_002 t.me/protected_book", noforwards=True),
    ]
    assert native.connector.supports_channel_hubs
    assert await hubs(native, handle="@Seed_Books") == [
        TelegramHubPost(10, names), TelegramHubPost(9, ("one_new_book",)),
    ]
    first, second = native.calls
    assert isinstance(first, ResolveUsernameRequest) and first.username == "seed_books"
    assert isinstance(second, GetHistoryRequest) and second.peer == InputPeerChannel(12, -98459)
    assert second.limit == 50 and second.offset_id == second.add_offset == second.min_id == second.max_id == 0
    assert second.offset_date is None and second.hash == 0
    options, = native.options
    assert options["request_retries"] == options["connection_retries"] == 0
    assert options["flood_sleep_threshold"] == 0
    assert not options["auto_reconnect"] and not options["receive_updates"]
    assert native.disconnected


async def test_caps_response_without_losing_thirty_link_hub(native):
    names = tuple(f"book_{index:03}" for index in range(MAX_HUB_HANDLES + 20))
    native.history.messages = [post(10, " ".join(f"t.me/{name}" for name in names))]
    assert await hubs(native) == [TelegramHubPost(10, names[:MAX_HUB_HANDLES])]
    assert len(native.calls) == 2
    native.history.messages = [post(100 - index, "nothing") for index in range(MAX_HUB_HISTORY)] + [
        post(1, "t.me/book_one t.me/book_two t.me/book_three"),
    ]
    native.calls.clear()
    assert await hubs(native) == []
    assert len(native.calls) == 2


@pytest.mark.parametrize("peer,seed", [
    (PeerUser(12), channel()), (PeerChannel(13), channel()), (PeerChannel(12), channel(13)),
    (PeerChannel(12), channel(name="renamed")), (PeerChannel(12), channel(broadcast=False)),
    (PeerChannel(12), channel(megagroup=True)), (PeerChannel(12), channel(monoforum=True)),
    (PeerChannel(12), channel(min=True)), (PeerChannel(12), channel(access_hash=None)),
    (PeerChannel(12), channel(access_hash=0)), (PeerChannel(12), channel(name=None)),
    (PeerChannel(12), channel(restricted=True)), (PeerChannel(12), channel(scam=True)),
    (PeerChannel(12), channel(fake=True)), (PeerChannel(12), channel(noforwards=True)),
    (PeerChannel(12), channel(name="other_name", usernames=[
        Username("seed_books", active=True, expired=True),
    ])),
])
async def test_unverified_or_protected_seed_never_reads_history(native, peer, seed):
    native.resolved = ResolvedPeer(peer, [seed], [])
    assert await hubs(native) is None
    assert len(native.calls) == 1 and isinstance(native.calls[0], ResolveUsernameRequest)
    assert native.disconnected


async def test_missing_seed_is_not_a_completed_empty_history(native):
    valid = native.resolved
    native.resolved = UsernameNotOccupiedError(None)
    assert await hubs(native) is None
    native.resolved = valid
    assert await hubs(native) == []


async def test_wrong_history_source_fails_closed(native):
    native.history.messages = [
        post(9, "t.me/book_one t.me/book_two t.me/book_three"),
        post(8, "t.me/book_four t.me/book_five t.me/book_six", peer_id=PeerChannel(99)),
    ]
    with pytest.raises(TelegramResearchUnavailableError, match="Unexpected Telegram hub history source"):
        await hubs(native)
    assert native.disconnected


@pytest.mark.parametrize("error_type", [FloodWaitError, FloodPremiumWaitError])
@pytest.mark.parametrize("stage", ["resolved", "history"])
async def test_native_flood_wait_preserves_full_delay_without_retry(native, error_type, stage):
    setattr(native, stage, error_type(None, capture=777))
    with pytest.raises(TelegramFloodWaitError) as exc:
        await hubs(native)
    assert exc.value.seconds == 777
    assert exc.value.history_requested is (stage == "history")
    assert len(native.calls) == (2 if stage == "history" else 1) and native.disconnected


async def test_assignment_and_invalid_handle_fail_before_any_telegram_call(native, monkeypatch):
    assert await hubs(native, handle="+private") is None
    assert await hubs(native, seed=-12) is None
    assert not native.calls and not native.options
    monkeypatch.setattr(ab, "check_transport", lambda *_: True)
    with pytest.raises(TelegramResearchUnavailableError, match="not part of search assignments"):
        await hubs(native)
    with pytest.raises(TelegramResearchUnavailableError, match="not part of search assignments"):
        await native.transport.find_public_channel_hubs(seed_entity_id=12, seed_handle="seed_books")
    assert not native.calls and not native.options
