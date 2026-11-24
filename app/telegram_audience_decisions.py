"""Stable audience decisions; message availability is deliberately not a decision."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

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


def audience_revision(store, product_id) -> str | None:
    raw = store.get("icp_generation", str(product_id)) or {}
    return _audience_fingerprint(raw.get("icps") or [])


def audience_summary(icps):
    """Assess the product's complete audience in one bounded call, not only ICP #1."""

    def value(row, key):
        return str((row.get(key) if isinstance(row, dict) else getattr(row, key, "")) or "")

    titles = list(dict.fromkeys(value(row, "title") for row in icps))
    per_title = max(8, 560 // max(len(titles), 1) - 3)
    return SimpleNamespace(
        title=" | ".join(title[:per_title] for title in titles),
        pain=" | ".join(dict.fromkeys(value(row, "pain") for row in icps)),
        audience_revision_id=_audience_fingerprint(icps),
        audience_profiles=[
            value(row, "title")[:28]
            + ": "
            + (value(row, "description") or value(row, "pain") or value(row, "desired_outcome"))[:36]
            for row in icps[:12]
        ],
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
