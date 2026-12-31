"""Bounded, inert excerpts for operator review. Never follow the result URL."""

import re
from html import unescape
from unicodedata import normalize
from urllib.parse import unquote, urlsplit

from app.telegram_production_diagnostics import redact
from app.telegram_searxng_client import _BOT_ACTION, SNIPPET_LIMIT, _address, _external, snippet_links

_PHONE = re.compile(r"(?<!\d)\d(?:[ .-]?\d){9,11}(?!\d)")
_REDIRECT_PATH = re.compile(r"/(?:ck/a|l|url|redirect|out|go)/?$", re.I)
_REDIRECT_KEY = re.compile(r"(?:^|&)(?:url|target|redirect(?:_url)?|destination|uddg)=", re.I)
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
# Invalid URLs cannot establish a safe origin. Omit ambiguous fields, including
# split contacts and unlabelled opaque codes that normal redaction cannot locate.
_UNSAFE_EXCERPT = re.compile(
    r"[@/\\%=<>。+]|\w\.\w|\s\.\s*\w|&#|\bt\s*\.\s*me\b|\b(?:https?|javascript|data|tg|mailto|tel)\s*:|"
    r"\b(?:pwd|otp|pin|пин)\b|[a-z0-9_-]{16,}",
    re.I,
)
# Check the remaining text without punctuation, including Unicode dash variants.
_PRIVATE_SEQUENCE = re.compile(
    r"\d{7}|private|secret|cookie|session|token|password|passwd|passcode|authorization|bearer|"
    r"apikey|invite|joinchat|accesscode|verificationcode|парол|токен|секрет|инвайт|пинкод|"
    r"ключдоступа|ключapi|apiключ|коддоступа|доступпокоду|кодподтверждения|кодвхода|коддлявхода|смскод",
)
_TELEGRAM_REFERENCE = re.compile(r"(?:t\.me|telegram\.me)(?::\d+)?/+((?:s/)?[^/?&#\s]*)")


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
    if _PHONE.search(parts.netloc + path) or redact(parts.netloc + path) != parts.netloc + path:
        return None
    return "https://" + parts.netloc.lower() + path.replace(" ", "%20")


def _plain(value: str) -> str:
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
    return " ".join(text.split())


def _mask(text: str) -> str:
    return redact(_CONTACT.sub("[REDACTED]", text))


def _restricted_reference(url: str) -> bool:
    """Withhold text for recognizable invites, bots and services even behind an invalid wrapper."""
    if len(url) > 4096:
        return True
    # Decode only to suppress excerpts. Never use this input to select or visit a destination.
    text = normalize("NFKC", unquote(unquote(url))).casefold().replace("\\", "/")
    if re.search(r"%[0-9a-f]{2}|tg://join|[?&]domain=\w+bot\b", text) or _BOT_ACTION.search(text):
        return True
    return any(
        _address("https://t.me/" + match[1])[0] in ("PRIVATE", "BOT", "SERVICE")
        for match in _TELEGRAM_REFERENCE.finditer(text)
    )


def rejected_preview(row: object, rank: int) -> dict:
    """Recheck Google INVALID excerpts on capture and on read. Never copy the URL."""
    out = {"rank": rank}
    if not isinstance(row, dict) or (
        isinstance(row.get("url"), str) and _restricted_reference(row["url"])
    ):
        return out
    for key, value, limit in (
        ("title", row.get("title"), 200),
        ("snippet", row.get("content", row.get("snippet")), 500),
    ):
        if not isinstance(value, str) or len(value) > 4096:
            continue
        plain = normalize("NFKC", _plain(value))
        if re.search(r"[@/\\+]\s", plain):
            continue
        text = _mask(plain)
        if not text or text == "[REDACTED]" or _UNSAFE_EXCERPT.search(text):
            continue
        if _PRIVATE_SEQUENCE.search(re.sub(r"[\W_]+", "", text.casefold())):
            continue
        out[key] = text[:limit].rstrip()
        if len(text) > limit or row.get("shortened") is True:
            out["shortened"] = True
    return out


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
        text = _mask(_plain(value[:4096]))
        if len(text) > limit or len(value) > 4096:
            out["shortened"] = True
        if text:
            out[key] = text[:limit].rstrip()
    return out


def capture_preview(row: object, rank: int) -> dict:
    """Record only categorical hints from the original, never a nested URL or its query."""
    item = preview(row, rank)
    if "url" not in item or not _external(item["url"]):
        return item
    parts = urlsplit(row["url"])
    item["redirect_hint"] = bool(_REDIRECT_PATH.search(parts.path) or _REDIRECT_KEY.search(parts.query))
    content = row.get("content")
    if not isinstance(content, str) or not content.strip():
        check = "MISSING"
    elif len(content) > SNIPPET_LIMIT:
        check = "TOO_LONG"
    elif any(_address(token)[1] for token in snippet_links(content)):
        check = "PUBLIC_LINK"
    else:
        check = "NONE"
    item["snippet_check"] = check
    return item


def saved_preview(row: dict, rank: int) -> dict:
    """Recheck persisted safe fields. A redacted snippet cannot reconstruct a missing hint."""
    item = preview({k: row.get(k) for k in ("url", "title", "snippet", "shortened")}, rank)
    if "url" in item and _external(item["url"]):
        if row.get("snippet_check") in ("PUBLIC_LINK", "NONE", "MISSING", "TOO_LONG"):
            item["snippet_check"] = row["snippet_check"]
        if type(row.get("redirect_hint")) is bool:
            item["redirect_hint"] = row["redirect_hint"]
    return item
