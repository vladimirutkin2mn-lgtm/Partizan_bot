"""Check a public group's reach and recent conversation independently of topic fit."""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Literal

from app.telegram_research import GROUP_EVIDENCE_VERSION
from app.telegram_search_rotation import has_ukrainian_signal, text_language

MIN_GROUP_MEMBERS = 20
GROUP_ACTIVITY_DAYS = 14
_ACTIVITY = timedelta(days=GROUP_ACTIVITY_DAYS)
_MAX_CHECK_AGE = timedelta(hours=24)
GroupSuitability = Literal[
    "ELIGIBLE", "TOO_SMALL", "INACTIVE", "LANGUAGE_MISMATCH", "SIZE_UNKNOWN",
    "ACTIVITY_UNKNOWN", "LANGUAGE_UNKNOWN", "RECHECK_REQUIRED",
]


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(str(value))
        return stamp.astimezone(UTC) if stamp.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def _messages(metadata, now):
    checked = _stamp(metadata.get("source_checked_at"))
    rows = metadata.get("recent_context")
    if not checked or checked > now or not isinstance(rows, (list, tuple)):
        return []
    valid = {}
    handle = str(metadata.get("handle") or "").lower()
    for row in rows:
        mid = row.get("message_id") if isinstance(row, dict) else None
        if type(mid) is not int or mid <= 0 or mid in valid:
            continue
        if handle and row.get("url") and str(row["url"]).lower() != f"https://t.me/{handle}/{mid}":
            continue
        stamp = _stamp(row.get("published_at"))
        raw = row.get("text")
        if stamp and stamp <= checked and isinstance(raw, str):
            words = re.sub(r"(?:https?://|www\.|t\.me/|@|#)\S+", " ", raw[:4000], flags=re.I)
            if re.search(r"[^\W\d_]{2}", words):
                valid[mid] = (mid, stamp, words)
    return sorted(valid.values(), reverse=True)[:4]


def _observed_language(messages):
    votes = Counter()
    for _, _, text in messages:
        if lang := text_language(text):
            votes[lang] += 1
        elif has_ukrainian_signal(text):
            votes["uk"] += 1
    if not votes:
        # Several short replies can provide enough words together.
        combined = " ".join(text for _, _, text in messages)
        return text_language(combined) or ("uk" if has_ukrainian_signal(combined) else None)
    lang, count = votes.most_common(1)[0]
    return lang if count * 2 > votes.total() else None


def group_language(metadata: dict, *, now=None) -> str | None:
    """A short reply or service-only inspection may retain an unexpired language observation."""
    now = now or datetime.now(UTC)
    recent = [row for row in _messages(metadata, now) if now - row[1] <= _ACTIVITY]
    language = _observed_language(recent)
    if language or len(recent) > 1:
        return language
    sample = metadata.get("group_language_evidence")
    if not isinstance(sample, dict) or sample.get("language") not in ("en", "ru", "uk"):
        return None
    if not recent and (metadata.get("recent_context") != [] or type(sample.get("event_id")) is not int):
        return None
    upper = recent[0][0] if recent else sample["event_id"] - 1
    stamp = _stamp(sample.get("observed_at"))
    checked = _stamp(metadata.get("source_checked_at"))
    return sample["language"] if (
        stamp and checked and stamp <= checked <= now and now - stamp <= _MAX_CHECK_AGE
        and type(sample.get("message_id")) is int and 0 < sample["message_id"] <= upper
        and type(sample.get("peer")) is int and sample["peer"] > 0
        and sample.get("peer") == metadata.get("telegram_entity_id")
    ) else None


def retain_group_language(
    previous: dict, current: dict, *, now: datetime, event_id: int | None = None,
) -> None:
    """A one-message refresh must not renew or transfer a previous language observation."""
    current.pop("group_language_evidence", None)
    peer = current.get("telegram_entity_id")
    if (
        type(peer) is not int or peer <= 0 or previous.get("telegram_entity_id") != peer
        or not current.get("handle") or previous.get("handle") != current.get("handle")
        or previous.get("group_evidence_version") != GROUP_EVIDENCE_VERSION
        or current.get("group_evidence_version") != GROUP_EVIDENCE_VERSION
        or previous.get("surface_kind") != "GROUP" or current.get("surface_kind") != "GROUP"
        or current.get("native_research_status") != "VERIFIED"
    ):
        return
    fresh = _messages(current, now)
    only_events = type(event_id) is int and event_id > 0 and current.get("recent_context") == []
    if not only_events and (len(fresh) != 1 or _observed_language(fresh)):
        return
    older = [row for row in _messages(previous, now) if now - row[1] <= _ACTIVITY]
    if older and fresh and older[0][0] > fresh[0][0]:
        return
    if older and fresh and older[0][0] == fresh[0][0] and older[0][1:] != fresh[0][1:]:
        return
    if not group_language(previous, now=now):
        return
    if observed := _observed_language(older):
        sample = {
            "peer": peer, "language": observed, "message_id": older[0][0],
            "observed_at": previous.get("source_checked_at"),
        }
    else:
        sample = dict(previous["group_language_evidence"])
    if only_events:
        sample["event_id"] = event_id
    else:
        sample.pop("event_id", None)
    if group_language({**current, "group_language_evidence": sample}, now=now):
        current["group_language_evidence"] = sample


def group_activity_at(metadata: dict, *, now=None) -> datetime | None:
    now = now or datetime.now(UTC)
    checked = _stamp(metadata.get("source_checked_at"))
    if not checked or checked > now:
        return None
    activity = max((stamp for _, stamp, _ in _messages(metadata, now)),
                   default=_stamp(metadata.get("last_activity_at")))
    return activity if activity and activity <= checked else None


def group_suitability(metadata: dict, languages=(), *, now=None) -> GroupSuitability:
    """An unknown size or date is not evidence that the group is active and large enough."""
    now = now or datetime.now(UTC)
    size = metadata.get("member_count")
    if type(size) is int and 0 <= size < MIN_GROUP_MEMBERS:
        return "TOO_SMALL"
    checked = _stamp(metadata.get("source_checked_at"))
    messages = _messages(metadata, now)
    size_checked = _stamp(metadata.get("group_size_checked_at", metadata.get("source_checked_at")))
    activity = group_activity_at(metadata, now=now)
    if activity and now - activity > _ACTIVITY:
        return "INACTIVE"
    observed = group_language(metadata, now=now) if languages and messages else None
    if observed and observed not in languages:
        return "LANGUAGE_MISMATCH"
    version = metadata.get("group_evidence_version")
    if (
        type(version) is not int or version != GROUP_EVIDENCE_VERSION
        or not checked or not size_checked or size_checked > checked or checked > now
        or now - size_checked > _MAX_CHECK_AGE
        or metadata.get("native_research_status") != "VERIFIED" or metadata.get("surface_kind") != "GROUP"
    ):
        return "RECHECK_REQUIRED"
    if type(size) is not int or not 0 <= size < 2**31:
        return "SIZE_UNKNOWN"
    if not messages:
        return "ACTIVITY_UNKNOWN"
    if languages and not observed:
        return "LANGUAGE_UNKNOWN"
    return "ELIGIBLE"
