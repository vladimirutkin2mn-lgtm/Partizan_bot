"""Stable audience decisions; message availability is deliberately not a decision."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

LEGACY_SEMANTIC_SEGMENT_LIMIT = 12

GENERIC_OVERLAP_TERMS = frozenset(
    {
        "experience",
        "experiences",
        "introductions",
        "introduction",
        "people",
        "members",
        "welcome",
        "community",
        "online",
        "interested",
        "интересы",
        "общение",
    }
)
LEXICAL_REASONS = frozenset(
    {
        "NATIVE_COMMUNITY_OVERLAP",
        "SOURCE_BOUND_COMMUNITY_OVERLAP",
        "INVITE_SOURCE_OVERLAP",
    }
)


def _audience_fingerprint(profiles) -> str | None:
    if not profiles:
        return None
    # Regenerated UUIDs, ordering and scores are not changes to the audience.
    facts = [
        {
            key: (row.get(key) if isinstance(row, dict) else getattr(row, key, None))
            for key in ("title", "description", "pain", "desired_outcome", "trigger")
        }
        for row in profiles
    ]
    normalized = sorted({json.dumps(row, sort_keys=True, ensure_ascii=False) for row in facts})
    return hashlib.sha256(json.dumps(normalized, ensure_ascii=False).encode()).hexdigest()


def audience_scope(store, product_id) -> tuple[str | None, int]:
    raw = store.get("icp_generation", str(product_id)) or {}
    profiles = raw.get("icps") or []
    return _audience_fingerprint(profiles), len(profiles)


def audience_revision(store, product_id) -> str | None:
    return audience_scope(store, product_id)[0]


def incomplete_semantic_coverage(judgment: dict, segment_count: int) -> bool:
    covered = judgment.get("audience_segments_evaluated")
    if type(covered) is not int:
        covered = LEGACY_SEMANTIC_SEGMENT_LIMIT
    return covered < segment_count


def audience_summary(icps):
    """Assess the product's complete audience in one bounded call, not only ICP #1."""

    def value(row, key):
        return str((row.get(key) if isinstance(row, dict) else getattr(row, key, "")) or "")

    titles = list(dict.fromkeys(value(row, "title") for row in icps))
    per_title = max(8, 560 // max(len(titles), 1) - 3)
    segments = [
        (
            value(row, "title"),
            value(row, "description") or value(row, "pain") or value(row, "desired_outcome"),
        )
        for row in icps
    ]
    legacy_profiles = [
        title[:28] + ": " + detail[:36] for title, detail in segments[:LEGACY_SEMANTIC_SEGMENT_LIMIT]
    ]
    profiles = legacy_profiles
    if len(segments) > LEGACY_SEMANTIC_SEGMENT_LIMIT:
        # Share the available text across every segment, including the lowest-ranked.
        # Long titles often share a prefix and distinguish their audience at the end.
        per_segment = min(80, 1200 // len(segments))
        title_limit = max(10, per_segment - 14)
        profiles = []
        for title, detail in segments:
            if len(title) > title_limit:
                tail = title_limit // 3
                title = title[:title_limit - tail - 1] + "…" + title[-tail:]
            profiles.append(title + ": " + detail[:max(0, per_segment - len(title) - 2)])
    return SimpleNamespace(
        title=" | ".join(title[:per_title] for title in titles),
        pain=" | ".join(dict.fromkeys(value(row, "pain") for row in icps)),
        audience_revision_id=_audience_fingerprint(icps),
        audience_profiles=profiles,
        legacy_audience_profiles=legacy_profiles,
    )


def normalized_decision(fit: dict, metadata: dict) -> str:
    reason = str(fit.get("reason") or metadata.get("community_fit_reason") or "")
    terms = {str(t).casefold() for t in fit.get("terms", metadata.get("community_fit_terms", []))}
    if reason in LEXICAL_REASONS and terms and terms <= GENERIC_OVERLAP_TERMS:
        return "UNKNOWN"
    if fit.get("status") in {"CONFIRMED", "REJECTED"}:
        return str(fit["status"])
    if fit.get("confirmed") is True or metadata.get("community_fit_pass") is True:
        return "CONFIRMED"
    # A false pass flag, provider failure or INSUFFICIENT is not a rejection.
    return "UNKNOWN"
