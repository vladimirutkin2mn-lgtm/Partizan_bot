"""Reusable community observations, independent of acquisition hypotheses.

Catalog matches are a shortlist. Product fit and posting rights are evaluated separately.
The product scope retains the existing project boundary for stored observations.
"""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta

from pydantic import BaseModel, Field

from app.audience_portraits import audience_text

CATALOG_NAMESPACE = "telegram_community_audience_catalog"
INDEX_NAMESPACE = "telegram_community_audience_index"
CATALOG_TTL = timedelta(days=60)


class CommunityAudienceDescription(BaseModel):
    description: str = Field(default="", max_length=500)
    interests: list[str] = Field(default_factory=list, max_length=12)
    roles: list[str] = Field(default_factory=list, max_length=8)
    language: str | None = None
    geography: str | None = None
    evidence: list[str] = Field(default_factory=list, max_length=4)
    confidence: float = Field(default=0, ge=0, le=1)


def _tokens(value):
    ignored = {"people", "adults", "audience", "community", "telegram", "channel", "interested",
               "люди", "взрослые", "сообщество", "аудитория", "канал", "для", "and", "the", "who"}
    return {t for t in re.findall(r"[\w]+", value.casefold()) if len(t) >= 3 and t not in ignored}


class TelegramAudienceCatalog:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def key(product_id, handle):
        return f"{product_id}:{str(handle).lstrip('@').casefold()}"

    def get(self, product_id, handle):
        return self.store.get(CATALOG_NAMESPACE, self.key(product_id, handle))

    @staticmethod
    def needs_refresh(row, now=None):
        now = now or datetime.now(UTC)
        stamp = row.get("audience_checked_at") or row["source_checked_at"]
        age = now - datetime.fromisoformat(stamp)
        return not timedelta(0) <= age <= CATALOG_TTL

    def record(self, product_id, handle, title, metadata, audience=None, *, checked_at=None):
        if metadata.get("native_research_status") != "VERIFIED":
            return None
        checked_at = checked_at or datetime.now(UTC).isoformat()
        description = CommunityAudienceDescription.model_validate(audience or {})
        about = str(metadata.get("about") or "")[:1000]
        evidence_text = " ".join([title, about, *[
            str(item.get("text") or "") for item in metadata.get("recent_context", [])[:2]
            if isinstance(item, dict)
        ]]).casefold()
        grounded = []
        for clue in description.evidence:
            # Models commonly quote source text or prefix it with Title/Description.
            # Only literal source fragments establish evidence; labels and quote marks
            # are presentation, not a reason to erase the neutral audience description.
            fragments = [clue.strip(), *re.findall(r'[«“"]([^»”"]{4,160})[»”"]', clue)]
            for fragment in fragments:
                if len(fragment) >= 4 and fragment.casefold() in evidence_text:
                    if fragment not in grounded:
                        grounded.append(fragment)
                    break
        if not grounded:
            description = CommunityAudienceDescription()
        else:
            description = description.model_copy(update={"evidence": grounded})
        source = json.dumps([title, about], ensure_ascii=False).encode()
        source_fingerprint = hashlib.sha256(source).hexdigest()
        key = self.key(product_id, handle)
        for _ in range(4):
            old = self.store.get(CATALOG_NAMESPACE, key)
            if old and old["checked_at"] > checked_at:
                return old
            # A lexical refresh keeps a grounded description when stable source facts agree.
            if (not grounded and old and old.get("source_fingerprint") == source_fingerprint
                    and old.get("audience", {}).get("evidence")):
                description = CommunityAudienceDescription.model_validate(old["audience"])
            terms = _tokens(" ".join([title, about, description.description,
                                      *description.interests, *description.roles]))
            row = {
                "product_id": str(product_id), "handle": str(handle).lstrip("@").casefold(),
                "title": title, "about": about, "audience": description.model_dump(),
                "terms": sorted(terms), "checked_at": checked_at,
                "source_checked_at": metadata.get("source_checked_at") or checked_at,
                "audience_checked_at": (
                    checked_at if grounded else (old or {}).get("audience_checked_at")
                    if description.evidence else None
                ),
                "source_fingerprint": source_fingerprint,
                "description_status": "DESCRIBED" if description.evidence else "OBSERVED_SOURCE_ONLY",
            }
            saved = (self.store.put_if_absent(CATALOG_NAMESPACE, key, row) if old is None
                     else self.store.compare_and_swap(CATALOG_NAMESPACE, key, old, row))
            if saved:
                self._index(row)
                return row
        raise RuntimeError("COMMUNITY_AUDIENCE_CHANGED_DURING_UPDATE")

    def _index(self, row):
        # Additive postings prevent a delayed index update from removing a newer term.
        # Search checks current rows, so old postings cannot establish a stale match.
        for term in row["terms"]:
            key = f"{row['product_id']}:{term}"
            for _ in range(4):
                old = self.store.get(INDEX_NAMESPACE, key)
                handles = set((old or {}).get("handles", [])) | {row["handle"]}
                value = {"handles": sorted(handles)}
                saved = (self.store.put_if_absent(INDEX_NAMESPACE, key, value) if old is None
                         else self.store.compare_and_swap(INDEX_NAMESPACE, key, old, value))
                if saved:
                    break
            else:
                raise RuntimeError("COMMUNITY_AUDIENCE_INDEX_CHANGED")

    def search(self, product_id, icp, *, limit=20, now=None):
        now = now or datetime.now(UTC)
        terms = _tokens(audience_text(icp))
        handles = set()
        for term in terms:
            posting = self.store.get(INDEX_NAMESPACE, f"{product_id}:{term}") or {}
            handles.update(posting.get("handles", []))
        found = []
        for handle in sorted(handles):
            row = self.get(product_id, handle)
            if not row:
                continue
            overlap = terms & set(row["terms"])
            if not overlap:
                continue
            found.append({**row, "matched_terms": sorted(overlap),
                          "needs_refresh": self.needs_refresh(row, now),
                          "selection_status": "CATALOG_CANDIDATE"})
        found.sort(key=lambda row: (-len(row["matched_terms"]), row["handle"]))
        return found[:max(0, limit)]
