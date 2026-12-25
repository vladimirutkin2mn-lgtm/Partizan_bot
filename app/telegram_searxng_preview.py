"""Bounded, inert excerpts for operator review. Never follow the result URL."""

import re
from html import unescape
from urllib.parse import unquote, urlsplit

from app.telegram_production_diagnostics import redact
from app.telegram_searxng_client import _address

_SENSITIVE_PATH = re.compile(
    r"(?:^|[/._-])(?:joinchat|invite|private|login|oauth|auth|session|token|key|secret|"
    r"password|reset|verify|api)(?:$|[/._-])|\.\.|//|/r/[a-z0-9_-]{16,}(?:/|$)|[a-z0-9_]{32}|"
    r"(?:t\.me|telegram\.(?:me|dog))/",
    re.I,
)
_MARKUP = re.compile(r"<(script|style)\b[^>]*>.*?(?:</\1\s*>|$)|<[^>]*(?:>|$)", re.I | re.S)
_CONTACT = re.compile(
    r"(?<!\S)\S*(?:@|://|www\.|\.[a-zа-я]{2,24}\b|joinchat/|\+[a-z0-9_-]{6,}|%2[fb]|%40)\S*"
    r"|\b\d{6,12}:[\w-]{24,}|\+?\d(?:[ ().-]*\d){6,}"
    r"|(?:password|api[_-]?key|session|token|secret|cookie|authorization)[\"']?\s*[:=]\s*(?:bearer\s+)?\S+",
    re.I,
)


def _url(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048 or not value.isprintable() or "\\" in value:
        return None
    reason, _, canonical = _address(value)
    if reason != "NOT_TELEGRAM":
        return canonical
    # _address has already checked the HTTPS authority, excluding credentials,
    # non-DNS hosts and Telegram lookalikes. Never keep tracking parameters.
    parts = urlsplit(value)
    if len(parts.netloc) > 253 or parts.netloc.lower().endswith(
        ("telegram.dog", "discord.gg", "chat.whatsapp.com"),
    ):
        return None
    path = unquote(parts.path)
    if not re.fullmatch(r"[\w. /~-]{0,400}", path) or _SENSITIVE_PATH.search(path):
        return None
    return "https://" + parts.netloc.lower() + path.replace(" ", "%20")


def _text(value: str) -> str:
    # Do not keep markup, contact links or escape sequences in a terminal report.
    for _ in range(3):
        text = "".join(ch for ch in unescape(value) if ch.isprintable() or ch.isspace())
        if value == text:
            break
        value = text
    else:
        return ""
    # Engines highlight parts of a link, even between an invite prefix and its code.
    text = _MARKUP.sub("", text)
    text = " ".join(text.split())
    return redact(_CONTACT.sub("[REDACTED]", text))


def preview(row: object, rank: int) -> dict:
    """Rebuild the same allowlisted fields both from SearXNG and on later reads."""
    out = {"rank": rank}
    if not isinstance(row, dict) or not (url := _url(row.get("url"))):
        return out
    out["url"] = url
    if row.get("shortened") is True:
        out["shortened"] = True
    for key, value, limit in (
        ("title", row.get("title"), 200),
        ("snippet", row.get("content", row.get("snippet")), 500),
    ):
        if not isinstance(value, str):
            continue
        text = _text(value[:4096])
        if len(text) > limit or len(value) > 4096:
            out["shortened"] = True
        if text:
            out[key] = text[:limit].rstrip()
    return out
