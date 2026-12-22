"""Latest Telegram post can link to a different community with discussions."""

from datetime import UTC, datetime
from types import SimpleNamespace

from telethon.tl import types

from app.platform_discovery import TelegramDiscoveryAdapter
from app.telegram_public_post_links import (
    canonical_public_post,
    referenced_public_communities,
    referenced_public_posts,
)
from app.telegram_research import (
    SurfaceAvailability,
    TelethonTelegramResearchTransport,
)


def test_linked_bizarre_channel_from_message_body_and_url_button():
    message = SimpleNamespace(
        message="Подробности в https://t.me/bizarreclubmsk/7552 и у нас",
        entities=[SimpleNamespace(url="https://t.me/bizarreclubmsk/7552")],
        buttons=[[SimpleNamespace(url="https://t.me/a_sfera/2117")]],
    )
    assert referenced_public_posts(
        message, own_handle="Bizarre_afisha",
    ) == (
        "https://t.me/bizarreclubmsk/7552",
        "https://t.me/a_sfera/2117",
    )


def test_external_links_private_invites_and_own_post_never_become_leads():
    obj = SimpleNamespace(
        message=(
            "https://t.me/+private123 "
            "https://t.me/current_channel/15 "
            "http://t.me/offtopic/17 "
            "https://t.me/other_public/21"
        ),
        entities=[
            SimpleNamespace(url="https://example.org/this/is/not/telegram"),
            SimpleNamespace(url="https://t.me/new_public/40"),
        ],
        buttons=None,
    )
    assert referenced_public_posts(obj, own_handle="current_channel") == (
        "https://t.me/other_public/21",
        "https://t.me/new_public/40",
    )


def test_native_snapshot_retains_referenced_posts_as_unverified_leads():
    transport = TelethonTelegramResearchTransport(
        api_id=1, api_hash="mock-hash", session_string="mock-session",
    )
    entity = SimpleNamespace(
        id=77, username="Bizarre_afisha",
        megagroup=False, broadcast=True, title="Bizarre",
    )
    full = SimpleNamespace(
        full_chat=SimpleNamespace(
            linked_chat_id=None, about="Event channel", participants_count=250,
        ),
    )
    message = SimpleNamespace(
        id=910,
        message="Другой канал: https://t.me/bizarreclubmsk/7552",
        date=datetime(2026, 10, 24, tzinfo=UTC),
        entities=[SimpleNamespace(url="https://t.me/related_channel")],
        buttons=[[SimpleNamespace(url="https://telegram.me/partner_channel?campaign=private")]],
    )
    snap = transport._snapshot(entity, full, [message], query="")
    assert snap.recent_context[0].linked_post_urls == (
        "https://t.me/bizarreclubmsk/7552",
    )
    md = TelegramDiscoveryAdapter._native_metadata(
        None, SimpleNamespace(discovery_query=SimpleNamespace(query="")), snap,
    )
    assert md["linked_public_post_leads"] == [
        "https://t.me/bizarreclubmsk/7552"
    ]
    assert md["recent_context"][0]["linked_post_urls"] == [
        "https://t.me/bizarreclubmsk/7552"
    ]
    assert md["recent_context"][0]["linked_community_urls"] == [
        "https://t.me/related_channel", "https://t.me/partner_channel",
    ]
    assert "campaign" not in str(md)
    assert md["action_target_url"] is None
    assert md["surface_capabilities"]["comment"] == (
        SurfaceAvailability.UNAVAILABLE.value
    )
    assert md["surface_capabilities"]["publisher_permission_verified"] is False


def test_attached_community_links_are_bounded_and_never_substitute_for_a_post():
    urls = [
        "https://t.me/current_channel", "https://t.me/Example_bot?start=payload",
        "https://t.me/+private", "https://t.me/joinchat/token", "https://t.me/share?url=example",
        "http://t.me/insecure", "https://t.me:443/withport", "https://[malformed", "tg://resolve",
        "https://example.org/t.me/redirect", "https://t.me@example.org/redirect",
        "https://example.org@t.me/redirect", "https://t.me.proxy.invalid/redirect",
        "https://t.me/s/First_Public?from=tracking", "https://t.me/FIRST_public#section",
        "https://t.me/other_post/11", "telegram.me/second_public/", "https://t.me/third_public",
    ]
    msg = SimpleNamespace(entities=[SimpleNamespace(url=url) for url in urls])
    links = referenced_public_communities(msg, own_handle="Current_Channel", max_refs=2)
    assert links == ("https://t.me/first_public", "https://t.me/second_public")
    assert all(canonical_public_post(link) is None for link in links)
    assert referenced_public_posts(msg, own_handle="current_channel") == ("https://t.me/other_post/11",)
    assert referenced_public_communities(msg, own_handle="current_channel", max_refs=0) == ()


def test_plain_button_in_native_markup_without_chat_context():
    if hasattr(types, "KeyboardInlineButton"):
        row = types.KeyboardInlineButtonRow(buttons=[
            types.KeyboardInlineButton("More", types.InlineButtonTypeUrl("https://t.me/partner_public")),
            types.KeyboardInlineButton("App", types.InlineButtonTypeWebView("https://t.me/ignore_app")),
        ])
    else:
        row = types.KeyboardButtonRow(buttons=[
            types.KeyboardButtonUrl(text="More", url="https://t.me/partner_public"),
        ])
    message = types.Message(
        id=41, peer_id=types.PeerChannel(777), message="Read more", date=datetime.now(UTC),
        reply_markup=types.ReplyInlineMarkup(rows=[row]),
    )
    assert referenced_public_communities(message, own_handle="current_channel") == (
        "https://t.me/partner_public",
    )
