"""Small, typed evidence for the operator's first Telegram web search."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from app.audience_privacy import redact_audience_data
from app.search import SearchHit, SourceClass
from app.telegram_public_post_links import is_community_candidate
from app.telegram_publication_language import _language

_HOSTS = {"t.me", "telegram.me"}
_BOILERPLATE = re.compile(
    r"^(?:if you have telegram,? you can|you are invited to (?:a |join)|"
    r"join (?:group|channel|group chat)|view in telegram|telegram[: ]+contact|"
    r"присоединиться к (?:чату|группе|каналу)|открыть в telegram|вас приглашают в)\b",
    re.I,
)
_INVITE = re.compile(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|%2b|joinchat/|c/)", re.I)
_PUBLIC = re.compile(r"/(?:s/)?([a-z][a-z0-9_]{4,31})(?:/([1-9][0-9]{0,14}))?/?", re.I | re.ASCII)
_CITATION = re.compile(r"\[[^\]\n]{0,160}\]\(https?://[^)\s]+\)", re.I)
_LINK = re.compile(r"(?:https?://|www\.|t\.me/|telegram\.me/|@)\S+", re.I)
# Permit plain attribution tags only. No decoding, nested URLs, deep links or fragments.
_TAG = re.compile(r"utm_(?:source|medium|campaign|content|term)=[a-zA-Z0-9._~-]{1,100}")


class PreviewCandidate(BaseModel):
    reason: Literal[
        "accepted", "invite", "unsupported_address", "parameters", "own_product", "bot",
        "service", "missing_evidence", "boilerplate", "language_unknown", "language_mismatch",
    ]
    target: str | None = Field(default=None, pattern=r"^@[a-z][a-z0-9_]{4,31}(/[1-9][0-9]{0,14})?$")
    language: Literal["ru", "en"] | None = None
    tracking_removed: bool = False


class PreviewAttempt(BaseModel):
    rank: int = Field(ge=1)
    query: str = Field(min_length=1, max_length=300)
    language: Literal["ru", "en"]
    surface: Literal["chat", "channel", "community"]
    cached: bool
    duration_ms: int = Field(ge=0, default=0)
    outcome: Literal["results", "empty", "error", "no_cached_hits", "cached_rejections"] = "error"
    results: list[PreviewCandidate] = Field(default_factory=list, max_length=2)


def evaluate_hit(
    hit: SearchHit, excluded: set[str], languages: tuple[str, ...],
) -> tuple[SearchHit | None, PreviewCandidate]:
    """Only a validated community handle and optional post number can enter the operator trace."""
    url = hit.url or ""
    if _INVITE.search(url) or _INVITE.search(hit.title or "") or _INVITE.search(hit.snippet or ""):
        return None, PreviewCandidate(reason="invite")
    if (
        hit.source_class != SourceClass.COMMUNITY or len(url) > 2000 or not url.lower().startswith("https://")
        or re.search(r"[\s\x00-\x1f\x7f]", url)
    ):
        return None, PreviewCandidate(reason="unsupported_address")
    try:
        parts = urlsplit(url)
    except ValueError:
        return None, PreviewCandidate(reason="unsupported_address")
    match = _PUBLIC.fullmatch(parts.path)
    if parts.netloc.lower() not in _HOSTS or not match:
        return None, PreviewCandidate(reason="unsupported_address")
    handle, post = match[1].lower(), match[2]
    if handle in excluded:
        return None, PreviewCandidate(reason="own_product")
    if not is_community_candidate(handle):
        return None, PreviewCandidate(reason="bot" if handle.endswith("bot") else "service")
    tags = parts.query.split("&") if "?" in url else []
    if (
        "#" in url or any(not _TAG.fullmatch(tag) for tag in tags)
        or len({tag.partition("=")[0] for tag in tags}) != len(tags)
    ):
        return None, PreviewCandidate(reason="parameters")

    target = "@" + handle + (f"/{post}" if post else "")
    result = PreviewCandidate(reason="missing_evidence", target=target, tracking_removed=bool(tags))
    title = (hit.title or "").strip()
    excerpt = _CITATION.sub(" ", (hit.snippet or "")[:1200])
    snippet = " ".join(_LINK.sub(" ", excerpt).split()).strip(" ()[]")
    if (
        not title or not (hit.query or "").strip() or not snippet or snippet.casefold() == title.casefold()
        or (hit.metadata or {}).get("evidence_binding") == "TITLE_ONLY"
    ):
        return None, result
    if _BOILERPLATE.search(snippet):
        result.reason = "boilerplate"
        return None, result
    result.language = _language(snippet)
    if result.language not in languages:
        result.reason = "language_mismatch" if result.language else "language_unknown"
        return None, result
    result.reason = "accepted"
    clean = url.partition("?")[0]
    binding = (hit.metadata or {}).get("evidence_binding")
    verified = binding in ("ANNOTATION_WINDOW", "ANNOTATION_TEXT")
    return replace(
        hit, url=clean, title=title.replace(url, clean),
        snippet=(hit.snippet or "").replace(url, clean),
        metadata={"evidence_binding": binding} if verified else {},
    ), result


def save_attempt(attempts: list[dict], attempt: PreviewAttempt) -> None:
    attempts.append(redact_audience_data(attempt.model_dump()))


def restore_cached_reasons(attempts: list[dict], measurements: dict | None) -> None:
    """The shared web cache contains no rejected links. Retain known operator-only decisions."""
    if not isinstance(measurements, dict) or not isinstance(measurements.get("attempts"), list):
        return
    previous = {}
    for item in measurements["attempts"]:
        try:
            old = PreviewAttempt.model_validate(item)
        except ValueError:
            continue
        previous[old.query] = old
    for attempt in attempts:
        old = previous.get(attempt["query"])
        if attempt["outcome"] != "no_cached_hits" or not old:
            continue
        if old.outcome == "empty":
            attempt["outcome"] = "empty"
        elif old.results and all(hit.reason != "accepted" for hit in old.results):
            attempt.update(outcome="cached_rejections", results=old.model_dump()["results"])
