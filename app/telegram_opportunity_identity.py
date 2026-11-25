"""One native community per product; ICP matches and historical IDs survive."""

import re
from uuid import UUID

from app.distribution_types import DistributionPlatform, OpportunityKind

_COMMUNITY_KEY = re.compile(r"^telegram:(-?[1-9][0-9]*):community$")


def community_entity(opportunity) -> int | None:
    m = opportunity.metadata
    if (
        opportunity.platform != DistributionPlatform.TELEGRAM
        or opportunity.kind not in {OpportunityKind.CHANNEL, OpportunityKind.GROUP}
        or m.get("native_research_status") != "VERIFIED"
        or m.get("opportunity_scope") == "POST"
    ):
        return None
    match = _COMMUNITY_KEY.fullmatch(opportunity.canonical_key)
    if match is None:
        return None
    entity = int(match.group(1))
    recorded = m.get("telegram_entity_id")
    if recorded is not None and str(recorded) != str(entity):
        return None
    return entity


def _ids(values):
    result = set()
    for value in values:
        try:
            result.add(str(UUID(str(value))))
        except (TypeError, ValueError):
            continue
    return sorted(result)


def _list(metadata, key):
    value = metadata.get(key)
    return value if isinstance(value, list) else []


def coalesce_communities(opportunities, *, entity_id=None):
    """Pure compaction; return canonical rows and originals needing preservation.

    No grouping by handle: handles can move to a different Telegram peer.
    Post-specific surfaces and unverified leads retain their ICP scope.
    """
    groups = {}
    for row in opportunities:
        entity = community_entity(row)
        if entity is not None and (entity_id is None or entity == entity_id):
            groups.setdefault((entity, row.kind), []).append(row)
    replacements, aliases = {}, []
    for rows in groups.values():
        canonical = min(
            rows,
            key=lambda r: (
                r.metadata.get("canonical_community_id") != str(r.id),
                str(r.id),
            ),
        )
        matches, merged_ids, evidence, seen = [], [], [], set()
        for row in rows:
            matches.extend([str(row.icp_id), *_list(row.metadata, "matched_icp_ids")])
            merged_ids.extend(_list(row.metadata, "merged_opportunity_ids"))
            if row.id != canonical.id:
                merged_ids.append(str(row.id))
                aliases.append(row)
            for item in row.evidence:
                key = (str(item.get("url") or ""), str(item.get("title") or ""))
                if key not in seen:
                    evidence.append(item)
                    seen.add(key)
        merged = canonical.model_copy(
            update={
                "metadata": {
                    **canonical.metadata,
                    "canonical_community_id": str(canonical.id),
                    "matched_icp_ids": _ids(matches),
                    "merged_opportunity_ids": [i for i in _ids(merged_ids) if i != str(canonical.id)],
                },
                "evidence": evidence,
                "relevance_score": (
                    max((r.relevance_score or 0) for r in rows)
                    if len(rows) > 1
                    else canonical.relevance_score
                ),
            }
        )
        for row in rows:
            replacements[row.id] = merged
    result, emitted = [], set()
    for row in opportunities:
        replacement = replacements.get(row.id, row)
        if replacement.id not in emitted:
            result.append(replacement)
            emitted.add(replacement.id)
    return result, aliases
