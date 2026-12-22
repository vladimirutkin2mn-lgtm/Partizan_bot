"""Discover public Telegram post links in the ONE selected message, no network calls.

A linked post is a research lead, NOT a verified target or permission to send.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_LINK = re.compile(
    r"(?i)(?<![\w.-])(?<!://)(?:https?://)?(?:t\.me|telegram\.me)"
    r"/[A-Za-z][A-Za-z0-9_]{4,31}/[0-9]+(?:\?[^\s)\]>]*)?"
)
_HANDLE = re.compile(r"[a-z][a-z0-9_]{4,31}")
_ID = re.compile(r"[0-9]{1,15}")
_COMMUNITY = re.compile(r"/(?:s/)?([a-z][a-z0-9_]{4,31})/?", re.I | re.ASCII)
_SERVICE_PATHS = {
    "joinchat", "share", "proxy", "socks", "login", "contact", "addstickers", "addemoji",
    "addlist", "addtheme", "setlanguage", "confirmphone", "invoice", "giftcode", "boost",
    "sharegame", "passport", "resolve", "privatepost", "addstyle", "addaccount", "sharefolder",
}


def is_community_candidate(handle: str) -> bool:
    return bool(_HANDLE.fullmatch(handle)) and handle not in _SERVICE_PATHS and not handle.endswith("bot")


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


def referenced_public_communities(
    message: object, *, own_handle: str, max_refs: int = 6,
) -> tuple[str, ...]:
    """Only direct public destinations hidden behind text or buttons. Never follow the URL."""
    found: dict[str, None] = {}
    for raw in _attached_urls(message):
        if len(found) >= max_refs:
            break
        if not raw.lower().startswith(("https://", "t.me/", "telegram.me/")):
            continue
        try:
            parsed = urlsplit(raw if raw.lower().startswith("https://") else "https://" + raw)
        except ValueError:
            continue
        if parsed.scheme != "https" or parsed.netloc.lower() not in {"t.me", "telegram.me"}:
            continue
        match = _COMMUNITY.fullmatch(parsed.path)
        if not match:
            continue
        handle = match[1].casefold()
        if handle != own_handle.casefold() and is_community_candidate(handle):
            # Do not store tracking parameters, fragments, or the underlying button.
            found[f"https://t.me/{handle}"] = None
    return tuple(found)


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
    candidates: list[str] = []
    body = str(getattr(message, "message", "") or "")
    candidates.extend(match.group(0) for match in _LINK.finditer(body))
    candidates.extend(_attached_urls(message))
    found: list[str] = []
    for raw in candidates:
        normalized = canonical_public_post(raw, exclude_handle=own_handle)
        if normalized and normalized not in found:
            found.append(normalized)
            if len(found) >= max_refs:
                break
    return tuple(found)
