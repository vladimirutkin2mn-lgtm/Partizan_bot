"""Discover public Telegram post links in the ONE selected message, no network calls.

A linked post is a research lead, NOT a verified target or permission to send.
"""

from __future__ import annotations

import re
from collections import Counter
from urllib.parse import urlsplit

_LINK = re.compile(
    r"(?i)(?<![\w.-])(?<!://)(?:https?://)?(?:t\.me|telegram\.me)"
    r"/[A-Za-z][A-Za-z0-9_]{4,31}/[0-9]+(?:\?[^\s)\]>]*)?"
)
_HANDLE = re.compile(r"[a-z][a-z0-9_]{4,31}")
_ID = re.compile(r"[0-9]{1,15}")
_COMMUNITY = re.compile(r"/(?:s/)?([a-z][a-z0-9_]{4,31})/?", re.I | re.ASCII)
_PREVIEW_POST = re.compile(r"/s/([a-z][a-z0-9_]{4,31})/[1-9][0-9]{0,14}/?", re.I | re.ASCII)
_SERVICE_PATHS = {
    "joinchat", "share", "proxy", "socks", "login", "contact", "addstickers", "addemoji",
    "addlist", "addtheme", "setlanguage", "confirmphone", "invoice", "giftcode", "boost",
    "sharegame", "passport", "resolve", "privatepost", "addstyle", "addaccount", "sharefolder",
}


def is_community_candidate(handle: str) -> bool:
    return bool(_HANDLE.fullmatch(handle)) and handle not in _SERVICE_PATHS and not handle.endswith("bot")


def _forwarded_channel(message) -> str | None:
    """Read only the cached broadcast for a native post. Never resolve senders or display names."""
    header = getattr(message, "fwd_from", None)
    if header is None:
        return None
    from telethon.tl.types import Channel, MessageFwdHeader, PeerChannel

    forward = getattr(message, "forward", None)
    if (
        not isinstance(header, MessageFwdHeader) or header.imported
        or getattr(forward, "original_fwd", None) is not header
        or not isinstance(header.from_id, PeerChannel)
        or type(header.from_id.channel_id) is not int or header.from_id.channel_id <= 0
        or type(header.channel_post) is not int or header.channel_post <= 0
        or header.from_id == getattr(message, "peer_id", None)
    ):
        return None
    # Forward.chat is local to this response. get_chat() would make an extra request.
    peer = getattr(forward, "chat", None)
    if (
        not isinstance(peer, Channel) or type(peer.id) is not int or peer.id != header.from_id.channel_id
        or not peer.broadcast or peer.megagroup or peer.gigagroup or peer.forum or peer.monoforum
        or peer.noforwards or peer.restricted or peer.fake or peer.scam
    ):
        return None
    names = [peer.username]
    names.extend(
        item.username for item in peer.usernames or () if item.active and not getattr(item, "expired", False)
    )
    for name in names:
        if isinstance(name, str) and name.isascii() and is_community_candidate(name.casefold()):
            return name.casefold()
    return None


def _attached_urls(message):
    for entity in getattr(message, "entities", None) or []:
        if getattr(entity, "url", None):
            yield str(entity.url)
    buttons = getattr(message, "buttons", None)
    for row in buttons or []:
        for button in row if isinstance(row, (list, tuple)) else [row]:
            if getattr(button, "url", None):
                yield str(button.url)
    if not buttons:
        # Telethon may lack the chat context to wrap buttons. Read plain
        # URL buttons from the saved markup without resolving or clicking.
        markup = getattr(message, "reply_markup", None)
        for row in getattr(markup, "rows", None) or ():
            for button in getattr(row, "buttons", None) or ():
                target = getattr(button, "type", button)
                if type(target).__name__ in {"InlineButtonTypeUrl", "KeyboardButtonUrl"}:
                    yield str(target.url)
    if origin := _forwarded_channel(message):
        yield f"https://t.me/{origin}"


def excluded_link_reason(path: str, handle: str = "") -> str:
    """Non-sensitive reason only. Never retain private invite paths or parameters."""
    first = path.lstrip("/").partition("/")[0].casefold()
    if first.startswith("+") or first in {"joinchat", "c", "privatepost"}:
        return "private"
    return "bot" if handle.endswith("bot") else "unsupported"


def referenced_public_communities(
    message: object, *, own_handle: str, max_refs: int = 6,
) -> tuple[str, ...]:
    """Public destinations attached to text, buttons or native forwards. Never follow the URL."""
    return message_references(message, own_handle=own_handle, max_refs=max_refs)[1]


def canonical_public_post(raw: object, *, exclude_handle: str = "") -> str | None:
    text = str(raw or "").strip().rstrip(".,!;:)]}>")
    if not text:
        return None
    if not text.lower().startswith(("https://", "http://")):
        text = "https://" + text
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.hostname not in {
        "t.me", "telegram.me",
    } or parsed.username or parsed.password or port:
        return None
    parts = [x for x in parsed.path.split("/") if x]
    if (
        len(parts) != 2
        or not _HANDLE.fullmatch(parts[0].casefold())
        or not _ID.fullmatch(parts[1])
        or int(parts[1]) <= 0
        or parts[0].casefold() == exclude_handle.casefold()
    ):
        return None
    return f"https://t.me/{parts[0].casefold()}/{int(parts[1])}"


def referenced_public_posts(
    message: object, *, own_handle: str, max_refs: int = 6,
) -> tuple[str, ...]:
    """Read native body, hyperlink entities and URL buttons, not older posts."""
    return message_references(message, own_handle=own_handle, max_refs=max_refs)[0]


def message_references(
    message: object, *, own_handle: str, max_refs: int = 6,
) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, int]]:
    """Keep only public URLs and counts of discarded Telegram links.

    The visible text is counted by the registry scan, not by this transport.
    Preserve the independent limits and ordering of posts and communities.
    """
    own = own_handle.casefold()
    posts: dict[str, None] = {}
    peers: dict[str, None] = {}
    dropped: Counter[str] = Counter()
    for match in _LINK.finditer(str(getattr(message, "message", "") or "")):
        if len(posts) >= max_refs:
            break
        post = canonical_public_post(match.group(), exclude_handle=own)
        if post:
            posts[post] = None
    for raw in _attached_urls(message):
        post = canonical_public_post(raw)
        if post:
            normalized, destinations = post, posts
        else:
            if not raw.lower().startswith(("https://", "http://", "t.me/", "telegram.me/")):
                continue
            try:
                url = urlsplit(raw if raw.lower().startswith(("https://", "http://")) else "https://" + raw)
            except ValueError:
                continue
            if url.netloc.lower() not in {"t.me", "telegram.me"}:
                continue
            # Preview URLs identify a public peer only. Never turn them into action targets.
            match = _COMMUNITY.fullmatch(url.path) or _PREVIEW_POST.fullmatch(url.path)
            if url.scheme != "https" or not match or not is_community_candidate(match[1].casefold()):
                dropped[excluded_link_reason(url.path, match[1].casefold() if match else "")] += 1
                continue
            normalized, destinations = f"https://t.me/{match[1].casefold()}", peers
        if normalized.split("/")[3] == own:
            dropped["self_link"] += 1
        elif normalized in destinations:
            dropped["duplicate"] += 1
        elif len(destinations) >= max_refs:
            dropped["deferred"] += 1
        else:
            destinations[normalized] = None
    return tuple(posts), tuple(peers), dict(dropped)
