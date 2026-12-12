from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from app.runtime_store import RuntimeStateStore, get_runtime_store

DISCOVERY_NEGATIVE_LEARNING_NAMESPACE = "discovery_negative_learning"
NEGATIVE_LEARNING_TTL = timedelta(days=30)
MAX_BLOCKED_CANONICAL_KEYS = 200
MAX_NEGATIVE_TERMS = 40
MIN_NEGATIVE_COMMUNITY_OBSERVATIONS = 2
MIN_NEGATIVE_THEME_OBSERVATIONS = 2

_GENERIC_TERMS = {
    "about",
    "advice",
    "channel",
    "chat",
    "community",
    "discussion",
    "group",
    "help",
    "official",
    "people",
    "questions",
    "telegram",
    "thread",
    "today",
    "with",
    "канал",
    "комментарии",
    "люди",
    "обсуждение",
    "официальный",
    "официальная",
    "сообщество",
    "советы",
    "чат",
}

_TELEGRAM_MATCH_UTILITY_TERMS = {
    "active",
    "any",
    "around",
    "http",
    "https",
    "link",
    "links",
    "public",
    "replies",
    "site",
    "test",
    "ссылка",
}

_TELEGRAM_GENERATED_ICP_BOILERPLATE_TERMS = {
    "alternative",
    "alternatives",
    "asset",
    "audience",
    "business",
    "customer",
    "customers",
    "frequency",
    "generic",
    "goal",
    "high",
    "manual",
    "market",
    "paying",
    "power",
    "problem",
    "problems",
    "product",
    "products",
    "promoted",
    "segment",
    "solution",
    "solutions",
    "solver",
    "solvers",
    "switcher",
    "switchers",
    "tool",
    "tools",
    "user",
    "users",
}


class DiscoveryRelevanceLearningService:
    """Filter weak acquisition candidates and learn reusable negative discovery signals.

    Learning is scoped to a product. An exact platform/community candidate is suppressed
    after repeated weak semantic observations for 30 days, unless the same candidate also
    produced a valid final match for another ICP in that discovery batch. Theme terms are
    activated only after they are independently observed in at least two finally rejected
    communities and only when they are not part of the product/ICP vocabulary.

    Telegram gets one additional audience-first rule: generic generated-ICP words cannot
    count as semantic evidence. A single product-specific anchor term may still pass when
    it is supported by strong independent signal families. Anchorless adjacent contexts
    remain valid, but they still need at least two meaningful observed terms.
    """

    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()

    def filter(
        self,
        *,
        product: Any,
        opportunities: list[Any],
    ) -> tuple[list[Any], list[dict]]:
        """Classify candidates without mutating negative-learning state."""
        product_id = self._product_id(product)
        snapshot = self.snapshot(product_id) if product_id is not None else self._empty_snapshot()
        product_anchor_terms = self._product_anchor_terms(product)
        accepted: list[Any] = []
        rejected: list[dict] = []

        for opportunity in opportunities:
            decision = self._decision(
                opportunity,
                snapshot,
                product_anchor_terms=product_anchor_terms,
            )
            platform = self._platform_value(getattr(opportunity, "platform", None))
            canonical_key = str(getattr(opportunity, "canonical_key", "") or "")
            if decision["accepted"]:
                metadata = (
                    dict(getattr(opportunity, "metadata", {}) or {})
                    if isinstance(getattr(opportunity, "metadata", {}), dict)
                    else {}
                )
                metadata["relevance_guard"] = {
                    "status": "PASS",
                    "reason": decision["reason"],
                    "signal_families": decision["signal_families"],
                    "direct_product_anchor_count": decision.get(
                        "direct_product_anchor_count",
                        0,
                    ),
                }
                if hasattr(opportunity, "model_copy"):
                    opportunity = opportunity.model_copy(update={"metadata": metadata})
                accepted.append(opportunity)
                continue

            rejected.append(
                {
                    "canonical_key": canonical_key,
                    "platform": platform,
                    "title": str(getattr(opportunity, "title", "") or ""),
                    "reason": decision["reason"],
                    "signal_families": decision["signal_families"],
                }
            )
        return accepted, rejected

    def learn_final_rejections(
        self,
        *,
        product: Any,
        icps: list[Any],
        accepted: list[Any],
        rejections: list[dict],
    ) -> list[dict]:
        """Persist only candidates that remain rejected after all rescue/final rules."""
        accepted_keys = {
            self._memory_key(
                self._platform_value(getattr(item, "platform", None)),
                str(getattr(item, "canonical_key", "") or ""),
            )
            for item in accepted
        }
        final_rejections = [
            row
            for row in rejections
            if self._memory_key(
                str(row.get("platform") or ""),
                str(row.get("canonical_key") or ""),
            )
            not in accepted_keys
        ]
        product_id = self._product_id(product)
        if product_id is not None and final_rejections:
            self.observe_rejections(
                product_id=product_id,
                product=product,
                icps=icps,
                rejections=final_rejections,
            )
        return final_rejections

    def filter_and_learn(
        self,
        *,
        product: Any,
        icps: list[Any],
        opportunities: list[Any],
    ) -> tuple[list[Any], list[dict]]:
        """Compatibility path: return raw rejects but learn only final rejects."""
        accepted, rejected = self.filter(product=product, opportunities=opportunities)
        self.learn_final_rejections(
            product=product,
            icps=icps,
            accepted=accepted,
            rejections=rejected,
        )
        return accepted, rejected

    def filter_hints(
        self,
        product_id: UUID | str | None,
        hints: list[str] | tuple[str, ...],
    ) -> list[str]:
        """Remove hypotheses that repeat product-scoped negative discovery themes."""
        normalized_product_id = self._uuid(product_id)
        if normalized_product_id is None:
            return self._dedupe_hints(hints)
        negative_terms = self.snapshot(normalized_product_id)["negative_terms"]
        filtered: list[str] = []
        for hint in self._dedupe_hints(hints):
            if len(self._tokens(hint) & negative_terms) >= 2:
                continue
            filtered.append(hint)
        return filtered

    def snapshot(self, product_id: UUID) -> dict[str, set[str]]:
        payload = self._store.get(
            DISCOVERY_NEGATIVE_LEARNING_NAMESPACE,
            str(product_id),
        ) or {}
        now = datetime.now(UTC)
        blocked = {
            str(key).casefold()
            for key, entry in (payload.get("blocked_keys") or {}).items()
            if self._entry_active(entry, now)
            and int((entry or {}).get("count") or 0) >= MIN_NEGATIVE_COMMUNITY_OBSERVATIONS
        }
        negative_terms = {
            str(term).casefold()
            for term, entry in (payload.get("negative_terms") or {}).items()
            if len(self._recent_theme_sources(entry, now)) >= MIN_NEGATIVE_THEME_OBSERVATIONS
        }
        return {
            "blocked_keys": blocked,
            "negative_terms": negative_terms,
        }

    def observe_rejections(
        self,
        *,
        product_id: UUID,
        product: Any,
        icps: list[Any],
        rejections: list[dict],
    ) -> None:
        now = datetime.now(UTC)
        payload = self._store.get(
            DISCOVERY_NEGATIVE_LEARNING_NAMESPACE,
            str(product_id),
        ) or {
            "product_id": str(product_id),
            "blocked_keys": {},
            "negative_terms": {},
        }
        blocked = dict(payload.get("blocked_keys") or {})
        term_rows = dict(payload.get("negative_terms") or {})

        unique_rejections: dict[str, dict] = {}
        for row in rejections:
            if self._platform_value(row.get("platform")).upper() == "TELEGRAM" and row.get("reason") in {
                "NEGATIVE_COMMUNITY_MEMORY", "NEGATIVE_THEME_MEMORY",
            }:
                # Replaying our own decision is not a new negative observation.
                continue
            memory_key = self._memory_key(
                str(row.get("platform") or ""),
                str(row.get("canonical_key") or ""),
            )
            if memory_key:
                unique_rejections.setdefault(memory_key, row)

        for memory_key, row in unique_rejections.items():
            current = dict(blocked.get(memory_key) or {})
            current["count"] = int(current.get("count") or 0) + 1
            current["last_seen_at"] = now.isoformat()
            current["reason"] = str(row.get("reason") or "IRRELEVANT")
            current["platform"] = str(row.get("platform") or "")
            current["canonical_key"] = str(row.get("canonical_key") or "")
            blocked[memory_key] = current

        anchor_terms = self._anchor_terms(product, icps)
        sources_by_term: dict[str, set[str]] = {}
        for memory_key, row in unique_rejections.items():
            if str(row.get("reason") or "") != "INSUFFICIENT_SEMANTIC_EVIDENCE":
                continue
            title_terms = {
                term
                for term in self._tokens(str(row.get("title") or ""))
                if term not in anchor_terms and term not in _GENERIC_TERMS
            }
            for term in title_terms:
                sources_by_term.setdefault(term, set()).add(memory_key)

        term_rows = {
            term: entry for term, entry in term_rows.items() if self._recent_theme_sources(entry, now)
        }
        for term, sources in sources_by_term.items():
            recent = self._recent_theme_sources(term_rows.get(term), now)
            recent.update({key: now.isoformat() for key in sources})
            selected = sorted(recent, key=lambda key: (recent[key], key), reverse=True)[:8]
            term_rows[term] = {
                "count": len(selected),
                "last_seen_at": now.isoformat(),
                "communities": {key: recent[key] for key in selected},
            }

        blocked = self._trim_entries(blocked, MAX_BLOCKED_CANONICAL_KEYS)
        term_rows = self._trim_entries(term_rows, MAX_NEGATIVE_TERMS)
        self._store.put(
            DISCOVERY_NEGATIVE_LEARNING_NAMESPACE,
            str(product_id),
            {
                "product_id": str(product_id),
                "blocked_keys": blocked,
                "negative_terms": term_rows,
                "updated_at": now.isoformat(),
            },
        )

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(DISCOVERY_NEGATIVE_LEARNING_NAMESPACE)

    def _decision(
        self,
        opportunity: Any,
        snapshot: dict[str, set[str]],
        *,
        product_anchor_terms: set[str] | None = None,
    ) -> dict:
        platform = self._platform_value(getattr(opportunity, "platform", None))
        memory_key = self._memory_key(
            platform,
            str(getattr(opportunity, "canonical_key", "") or ""),
        )
        metadata = getattr(opportunity, "metadata", {}) or {}
        confirmed_telegram_audience = (
            platform.upper() == "TELEGRAM"
            and isinstance(metadata, dict)
            and metadata.get("native_research_status") == "VERIFIED"
            and metadata.get("audience_decision") == "CONFIRMED"
            and metadata.get("community_fit_pass") is True
            and metadata.get("publisher_target_eligible") is not False
        )
        if not confirmed_telegram_audience and memory_key and memory_key in snapshot["blocked_keys"]:
            return self._rejected("NEGATIVE_COMMUNITY_MEMORY")

        title_terms = self._tokens(str(getattr(opportunity, "title", "") or ""))
        negative_theme_overlap = title_terms & snapshot["negative_terms"]
        if not confirmed_telegram_audience and len(negative_theme_overlap) >= 2:
            return self._rejected("NEGATIVE_THEME_MEMORY")

        signals = metadata.get("research_signals") if isinstance(metadata, dict) else None
        if not isinstance(signals, dict):
            return self._rejected("INSUFFICIENT_SEMANTIC_EVIDENCE")

        ratios = {
            "fit": self._as_float(signals.get("fit_ratio")),
            "pain": self._as_float(signals.get("pain_ratio")),
            "trigger": self._as_float(signals.get("trigger_ratio")),
            "alternative": self._as_float(signals.get("alternative_ratio")),
        }
        signal_families = [name for name, value in ratios.items() if value >= 0.15]
        raw_matched_terms = {
            str(term).casefold()
            for term in list(signals.get("matched_terms") or [])
            if len(str(term).strip()) >= 3
        }
        if platform.upper() == "TELEGRAM":
            matched_terms: set[str] = set()
            for term in raw_matched_terms:
                matched_terms.update(self._telegram_signal_tokens(term))
        else:
            matched_terms = raw_matched_terms

        demand_intent = int(signals.get("demand_intent_hits") or 0)
        commercial_intent = int(signals.get("commercial_intent_hits") or 0)
        intent_hits = demand_intent + commercial_intent
        independent_evidence = int(signals.get("independent_evidence_count") or 0)
        confidence = str(signals.get("confidence") or "LOW").upper()

        diversified_match = len(signal_families) >= 2 and len(matched_terms) >= 2
        direct_problem_match = (
            max(ratios["pain"], ratios["trigger"]) >= 0.25
            and intent_hits >= 1
            and len(matched_terms) >= 2
        )
        corroborated_fit = (
            ratios["fit"] >= 0.35
            and independent_evidence >= 2
            and (intent_hits >= 1 or ratios["alternative"] >= 0.15)
            and len(matched_terms) >= 2
        )
        confidence_supported = (
            confidence in {"MEDIUM", "HIGH"}
            and len(signal_families) >= 2
            and len(matched_terms) >= 2
        )

        direct_product_anchor_terms: set[str] = set()
        direct_product_anchor_match = False
        if platform.upper() == "TELEGRAM":
            direct_product_anchor_terms = matched_terms & set(product_anchor_terms or set())
            direct_product_anchor_match = bool(direct_product_anchor_terms) and confidence in {
                "MEDIUM",
                "HIGH",
            } and (
                len(signal_families) >= 2
                or (
                    max(ratios["pain"], ratios["trigger"]) >= 0.25
                    and intent_hits >= 1
                )
            )

        if (
            diversified_match
            or direct_problem_match
            or corroborated_fit
            or confidence_supported
            or direct_product_anchor_match
        ):
            return {
                "accepted": True,
                "reason": "MULTI_SIGNAL_RELEVANCE",
                "signal_families": signal_families,
                "direct_product_anchor_count": len(direct_product_anchor_terms),
            }
        return self._rejected(
            "INSUFFICIENT_SEMANTIC_EVIDENCE",
            signal_families=signal_families,
        )

    @staticmethod
    def _rejected(reason: str, *, signal_families: list[str] | None = None) -> dict:
        return {
            "accepted": False,
            "reason": reason,
            "signal_families": list(signal_families or []),
        }

    def _anchor_terms(self, product: Any, icps: list[Any]) -> set[str]:
        values = [
            getattr(product, "name", ""),
            getattr(product, "problem_or_desire", ""),
            getattr(product, "value_proposition", ""),
            " ".join(getattr(product, "known_audience", []) or []),
        ]
        for icp in icps:
            values.extend(
                [
                    getattr(icp, "title", ""),
                    getattr(icp, "description", ""),
                    getattr(icp, "pain", ""),
                    getattr(icp, "trigger", ""),
                    getattr(icp, "desired_outcome", ""),
                    " ".join(getattr(icp, "alternatives", []) or []),
                ]
            )
        result: set[str] = set()
        for value in values:
            result.update(self._tokens(str(value or "")))
        return result

    def _product_anchor_terms(self, product: Any) -> set[str]:
        values = [
            getattr(product, "name", ""),
            getattr(product, "problem_or_desire", ""),
            getattr(product, "value_proposition", ""),
            getattr(product, "description", ""),
            " ".join(getattr(product, "known_audience", []) or []),
        ]
        result: set[str] = set()
        for value in values:
            result.update(self._telegram_signal_tokens(str(value or "")))
        return result

    @staticmethod
    def _tokens(value: str) -> set[str]:
        words = re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", value.casefold())
        return {
            word
            for word in words
            if len(word) > 3 and not word.isdigit() and word not in _GENERIC_TERMS
        }

    @staticmethod
    def _telegram_signal_tokens(value: str) -> set[str]:
        words = re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", value.casefold())
        return {
            word
            for word in words
            if len(word) > 3
            and not word.isdigit()
            and word not in _GENERIC_TERMS
            and word not in _TELEGRAM_MATCH_UTILITY_TERMS
            and word not in _TELEGRAM_GENERATED_ICP_BOILERPLATE_TERMS
        }

    @staticmethod
    def _dedupe_hints(values: list[str] | tuple[str, ...]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for raw in values:
            value = " ".join(str(raw or "").split()).strip()[:180]
            if len(value) < 3:
                continue
            key = value.casefold()
            if key in seen:
                continue
            seen.add(key)
            result.append(value)
        return result

    @staticmethod
    def _memory_key(platform: str, canonical_key: str) -> str:
        normalized_platform = str(platform or "").strip().casefold()
        normalized_key = str(canonical_key or "").strip().casefold()
        if not normalized_key:
            return ""
        return f"{normalized_platform}|{normalized_key}"

    @staticmethod
    def _platform_value(platform: Any) -> str:
        return str(getattr(platform, "value", platform) or "")

    @staticmethod
    def _as_float(value: Any) -> float:
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def _product_id(cls, product: Any) -> UUID | None:
        return cls._uuid(getattr(product, "id", None))

    @staticmethod
    def _uuid(value: Any) -> UUID | None:
        if value is None:
            return None
        try:
            return value if isinstance(value, UUID) else UUID(str(value))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    def _entry_active(self, entry: Any, now: datetime) -> bool:
        if not isinstance(entry, dict):
            return False
        last_seen = self._parse_datetime(entry.get("last_seen_at"))
        return last_seen is not None and last_seen >= now - NEGATIVE_LEARNING_TTL

    def _recent_theme_sources(self, entry: Any, now: datetime) -> dict[str, str]:
        # Old aggregate counts could represent the same community repeated.
        sources = entry.get("communities") if isinstance(entry, dict) else None
        if not isinstance(sources, dict):
            return {}
        return {
            key: checked for key, checked in sources.items()
            if self._entry_active({"last_seen_at": checked}, now)
        }

    def _trim_entries(self, entries: dict[str, dict], limit: int) -> dict[str, dict]:
        ranked = sorted(
            entries.items(),
            key=lambda item: (
                int((item[1] or {}).get("count") or 0),
                str((item[1] or {}).get("last_seen_at") or ""),
            ),
            reverse=True,
        )
        return dict(ranked[:limit])

    @staticmethod
    def _empty_snapshot() -> dict[str, set[str]]:
        return {"blocked_keys": set(), "negative_terms": set()}


discovery_relevance_learning_service = DiscoveryRelevanceLearningService()
