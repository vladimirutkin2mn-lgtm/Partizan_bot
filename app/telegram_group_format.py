"""Choose one target for a group draft before checking that target's write access."""

import re
from datetime import datetime, timedelta
from typing import Literal

from app.customer_telegram_communities import public_telegram_url, timestamp
from app.telegram_discovery_strategy import _PROMOTIONAL_PATTERNS
from app.telegram_message_precheck import precheck_telegram_target
from app.telegram_participation_target import TelegramParticipationMode, TelegramParticipationTarget
from app.telegram_public_post_links import canonical_public_post

# A chat can move on quickly. An older question doesn't rule out addressing the group.
GROUP_REPLY_WINDOW = timedelta(days=1)
GroupFormatReason = Literal[
    "REPLY_QUESTION", "REPLY_REQUEST", "NO_CUE", "STALE", "NO_CONTEXT", "UNSUITABLE", "FORMAT_UNAVAILABLE",
]
_REQUEST = re.compile(
    r"\b(?:подскажите|посоветуйте|помогите|порекомендуйте|поделитесь|кто знает|что думаете|"
    r"нуж(?:ен|на) (?:совет|помощь)|please (?:help|recommend|suggest|share|advise)|"
    r"(?:can|could|would) (?:anyone|somebody|someone|you)|"
    r"(?:anyone|anybody) (?:know|recommend|suggest|help|tried)|"
    r"(?:any|need|looking for) (?:advice|suggestions?|recommendations?|feedback|thoughts))\b",
    re.I,
)
_NON_CONVERSATION = re.compile(
    r"(?:@|://|\bwww\.|\b[\w-]+\.[a-zа-я]{2,}\b|"
    r"\b(?:розыгрыш|промокод|раздача|реклама|переходите|giveaway|advertisement|"
    r"pinned a message|joined the group|вступил[аи]? в группу|закрепил[аи]? сообщение)\b)",
    re.I,
)
_ACCESS_FIELDS = (
    "publisher_community_access", "publisher_participation_preflight", "publisher_comment_preflight",
)


def latest_group_message(metadata: dict, group_url: str) -> dict | None:
    """Require a unique newest native message in this exact public chat, never an older fallback."""
    group = public_telegram_url(group_url)
    if (
        not group or group != str(group_url).rstrip("/")
        or metadata.get("native_research_status") != "VERIFIED"
        or metadata.get("surface_kind", "GROUP") != "GROUP"
    ):
        return None
    handle = group.removeprefix("https://t.me/").lower()
    if "/" in handle or str(metadata.get("handle", handle)).lstrip("@").lower() != handle:
        return None
    rows = metadata.get("recent_context")
    if not isinstance(rows, list) or not rows or any(
        not isinstance(item, dict) or type(item.get("message_id")) is not int or item["message_id"] <= 0
        for item in rows
    ):
        return None
    newest = max(item["message_id"] for item in rows)
    matches = [item for item in rows if item["message_id"] == newest]
    if len(matches) != 1:
        return None
    url = str(matches[0].get("url") or "")
    expected = f"{group.lower()}/{newest}"
    if canonical_public_post(url) != expected or url.lower() != expected:
        return None
    return matches[0]


def meaningful_group_message(message: dict) -> bool:
    """Check the text itself. Native identity, freshness and access are verified separately."""
    text = message.get("text")
    if not isinstance(text, str) or not precheck_telegram_target(text).eligible:
        return False
    if (
        message.get("linked_post_urls") or message.get("linked_community_urls")
        or message.get("text_truncated") or message.get("is_service")
        or message.get("outgoing") or message.get("album_caption_source_id")
        or _NON_CONVERSATION.search(text) or any(pattern.search(text) for pattern in _PROMOTIONAL_PATTERNS)
    ):
        return False
    return len(text.strip()) >= 10 and len(set(re.findall(r"[a-zа-яё]+", text.lower()))) >= 3


def choose_group_format_with_reason(
    metadata: dict, group_url: str, *, now: datetime,
) -> tuple[dict, GroupFormatReason]:
    """Select the target once. Only the bounded reason is safe to expose as diagnostics."""
    caps = metadata.get("surface_capabilities")
    original = str(metadata.get("action_target_url") or "").rstrip("/").lower()
    signals = metadata.get("conversation_signals") or ()
    if (
        metadata.get("action_target_mode") != "STANDALONE_POST"
        or metadata.get("action_target_specific") is not False
        or original != str(group_url).rstrip("/").lower()
        or metadata.get("actionability") in {"RESEARCH_ONLY", "JOIN_REQUIRED"}
        or metadata.get("access_state") == "JOIN_REQUIRED"
        or metadata.get("publisher_target_eligible") is False
        or metadata.get("community_fit_pass") is False
        or metadata.get("audience_decision") == "REJECTED"
        or not isinstance(caps, dict) or caps.get("standalone_post") != "AVAILABLE"
        or caps.get("reply") != "AVAILABLE"
        or metadata.get("native_reply_surface", "AVAILABLE") != "AVAILABLE"
        or not isinstance(signals, (list, tuple))
    ):
        return metadata, "FORMAT_UNAVAILABLE"
    for key in _ACCESS_FIELDS:
        old = metadata.get(key)
        if old is not None and (not isinstance(old, dict) or old.get("status") != "READY"):
            return metadata, "FORMAT_UNAVAILABLE"
    latest = latest_group_message(metadata, group_url)
    if latest is None:
        return metadata, "NO_CONTEXT"
    published = timestamp(latest.get("published_at"))
    if not published or published > now:
        return metadata, "NO_CONTEXT"
    if now - published >= GROUP_REPLY_WINDOW:
        return metadata, "STALE"
    if (
        metadata.get("source_post_category") == "PROMOTIONAL" or "PROMOTIONAL_POST" in signals
        or not meaningful_group_message(latest)
    ):
        return metadata, "UNSUITABLE"
    text = latest["text"]
    if "?" in text or "？" in text:
        cue = "QUESTION"
    elif _REQUEST.search(" ".join(text.split())):
        cue = "REQUEST"
    else:
        return metadata, "NO_CUE"
    target = TelegramParticipationTarget(
        mode=TelegramParticipationMode.GROUP_REPLY, target_url=latest["url"],
        target_specific=True, resolution="LATEST_COMMUNITY_TARGET",
        actionability="NEEDS_PREFLIGHT", target_published_at=published,
    )
    # A successful check for a standalone message doesn't authorize a reply to this post.
    result = {**metadata, **target.metadata(now=now)}
    for key in (*_ACCESS_FIELDS, "publisher_target_eligible", "autonomous_join_recoverable"):
        result.pop(key, None)
    result["surface_capabilities"] = {**caps, "publisher_permission_verified": False}
    result["conversation_signals"] = [cue]
    return result, "REPLY_QUESTION" if cue == "QUESTION" else "REPLY_REQUEST"


def choose_group_format(metadata: dict, group_url: str, *, now: datetime) -> dict:
    """A direct question/request justifies a reply. Otherwise keep the native group target."""
    return choose_group_format_with_reason(metadata, group_url, now=now)[0]


def group_format_reason(metadata: dict, group_url: str, *, now: datetime) -> GroupFormatReason:
    """Explain the choice from the same original, pre-selection metadata."""
    return choose_group_format_with_reason(metadata, group_url, now=now)[1]
