from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from app.product_revisions import require_current_result
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_audience_decisions import (
    audience_revision,
    audience_scope,
    incomplete_semantic_coverage,
    normalized_decision,
)

TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE = "telegram_community_registry"
TELEGRAM_COMMUNITY_ALIAS_NAMESPACE = "telegram_community_registry_alias"

_DYNAMIC_METADATA_KEYS = {
    "access_state",
    "action_target_mode",
    "action_target_quality",
    "action_target_resolution",
    "action_target_specific",
    "action_target_url",
    "actionability",
    "about",
    "comment_surface",
    "community_only_reason",
    "community_registry_key",
    "group_evidence_version",
    "group_language_evidence",
    "group_size_checked_at",
    "group_suitability",
    "handle",
    "last_activity_at",
    "linked_discussion_id",
    "linked_broadcast_handle",
    "member_count",
    "native_research_status",
    "recent_context",
    "source_post_category",
    "conversation_signals",
    "reply_surface",
    "source_checked_at",
    "source_type",
    "standalone_post_surface",
    "surface_capabilities",
    "surface_kind",
    "target_age_days",
    "target_published_at",
    "telegram_entity_id",
    "telegram_peer_type",
}

_FIT_METADATA_KEYS = {
    "community_fit_pass",
    "community_fit_reason",
    "community_fit_terms",
    "registry_confirmed",
    "audience_decision",
    "audience_revision_id",
}


class TelegramCommunityRegistry:
    """Persist one logical Telegram community with fit and native state separated."""

    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()

    def replace_group_context(self, saved: dict, context: dict) -> bool:
        """Persist an exact recheck only if no discovery or audience edit superseded it."""
        if saved.get("kind") != "GROUP" or not isinstance(saved.get("native_snapshot"), dict):
            return False
        updated = {
            **saved, "metadata": {**saved["metadata"], **context},
            "native_snapshot": {**saved["native_snapshot"], **context},
            "updated_at": datetime.now(UTC).isoformat(),
        }
        return self._store.compare_and_swap(
            TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, saved["id"], saved, updated,
        )

    def list_for_product(self, product_id: object) -> list[dict]:
        rows = self._store.list_namespace(
            TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, match={"product_id": str(product_id)},
        )
        # A username can move to another numeric Telegram peer. Keep each peer's
        # decision for its own identity, and expose only the current owner of the URL.
        owners = {}
        for row in rows:
            meta = self._row_metadata(row)
            handle = str(meta.get("handle") or "").casefold()
            if handle and meta.get("native_research_status") == "VERIFIED" and meta.get("telegram_entity_id"):
                rank = (
                    self._timestamp_value(meta.get("source_checked_at")), str(row.get("updated_at") or "")
                )
                if handle not in owners or rank > owners[handle][0]:
                    owners[handle] = rank, str(meta["telegram_entity_id"])
        current = []
        for row in rows:
            meta = self._row_metadata(row)
            owner = owners.get(str(meta.get("handle") or "").casefold())
            if owner and meta.get("telegram_entity_id") and str(meta["telegram_entity_id"]) != owner[1]:
                continue
            current.append(row)
        return current

    def hydrate_metadata(self, row: dict) -> dict:
        metadata = dict(row.get("metadata") or {})
        native_snapshot = row.get("native_snapshot")
        if isinstance(native_snapshot, dict):
            for key in _DYNAMIC_METADATA_KEYS:
                metadata.pop(key, None)
            metadata.update(native_snapshot)

        fit = row.get("audience_fit")
        if isinstance(fit, dict) or metadata.get("community_fit_pass") is True:
            try:
                require_current_result(
                    self._store,
                    row.get("product_id"),
                    (
                        fit.get("product_revision_id")
                        if isinstance(fit, dict)
                        else metadata.get("product_revision_id")
                    ),
                )
            except KeyError:
                metadata.update(
                    {
                        "registry_confirmed": False,
                        "community_fit_pass": False,
                        "community_fit_reason": "PRODUCT_REVISION_CHANGED",
                        "research_audience_status": "UNVERIFIED",
                        "audience_decision": "UNKNOWN",
                    }
                )
                metadata.pop("semantic_audience_fit", None)
                return metadata
        fit = fit if isinstance(fit, dict) else {}
        decision = normalized_decision(fit, metadata)
        scope = fit.get("audience_revision_id")
        semantic = metadata.get("semantic_audience_fit") or {}
        semantic_rejection = (
            decision == "REJECTED" and fit.get("reason") in {"SEMANTIC_UNRELATED", "SEMANTIC_ADJACENT"}
            and semantic.get("prompt_version") == "audience-interest-v3"
        )
        if scope is not None or semantic_rejection:
            current_scope, segment_count = audience_scope(self._store, row.get("product_id"))
            if scope is not None and scope != current_scope:
                decision = "UNKNOWN"
                metadata["community_fit_reason"] = "AUDIENCE_REVISION_CHANGED"
            elif semantic_rejection and incomplete_semantic_coverage(semantic, segment_count):
                decision = "UNKNOWN"
                metadata["community_fit_reason"] = "INCOMPLETE_AUDIENCE_COVERAGE"
        metadata["audience_decision"] = decision
        metadata["registry_confirmed"] = decision == "CONFIRMED"
        metadata["community_fit_pass"] = decision == "CONFIRMED"
        if decision == "REJECTED":
            metadata.update(
                {
                    "action_target_url": None,
                    "action_target_specific": False,
                    "actionability": "RESEARCH_ONLY",
                    "research_audience_status": "REJECTED",
                }
            )
            metadata["community_fit_reason"] = str(fit.get("reason") or "AUDIENCE_REJECTED")
        if decision == "CONFIRMED":
            metadata["registry_confirmed"] = True
            metadata["community_fit_pass"] = True
            metadata["community_fit_reason"] = str(
                fit.get("reason") or metadata.get("community_fit_reason") or "REGISTRY_CONFIRMED"
            )
            metadata["community_fit_terms"] = list(
                fit.get("terms") or metadata.get("community_fit_terms") or []
            )
        return metadata

    def review(
        self, *, product_id, canonical_key, title, url, kind, metadata, decision: str, reason: str
    ) -> dict:
        """Explicit reconsideration; ordinary refreshes cannot flip a settled decision."""
        if decision not in {"CONFIRMED", "REJECTED", "UNKNOWN"} or not reason.strip():
            raise ValueError("An explicit audience decision and reason are required")
        return self.upsert(
            product_id=product_id,
            canonical_key=canonical_key,
            title=title,
            url=url,
            kind=kind,
            metadata={
                **metadata,
                "audience_decision": decision,
                "community_fit_pass": decision == "CONFIRMED",
                "community_fit_reason": reason,
                "audience_decision_override": True,
            },
        )

    def apply_reviewed_corrections(self, product_id, *, reviews=None) -> int:
        """Repair only the recorded bad evidence in its original product/audience scope."""
        if reviews is None:
            path = Path(__file__).resolve().parents[1] / "ops/telegram_audience_corrections.json"
            reviews = json.loads(path.read_text())["reviews"] if path.exists() else []
        applied = 0
        for review in reviews:
            if str(review["product_id"]) != str(product_id):
                continue
            if review["audience_revision_id"] != audience_revision(self._store, product_id):
                continue
            try:
                require_current_result(self._store, product_id, review["product_revision_id"])
            except KeyError:
                continue
            for row in self.list_for_product(product_id):
                fit = row.get("audience_fit") or {}
                metadata = self.hydrate_metadata(row)
                if (
                    str(metadata.get("handle") or "").casefold() != review["handle"].casefold()
                    or fit.get("product_revision_id") != review["product_revision_id"]
                    or fit.get("reason") != review["prior_reason"]
                    or sorted(fit.get("terms") or []) != sorted(review["prior_terms"])
                ):
                    continue
                self.review(
                    product_id=product_id,
                    canonical_key=row["canonical_key"],
                    title=row["title"],
                    url=row.get("url"),
                    kind=row["kind"],
                    decision=review["decision"],
                    reason=review["reason"],
                    metadata={
                        **metadata,
                        "product_revision_id": review["product_revision_id"],
                        "audience_review_source": review["review_source"],
                    },
                )
                applied += 1
        return applied

    def stage_public_handle_if_new(
        self, *, product_id, handle: str, title: str, kind: str, metadata: dict,
    ) -> bool:
        """Reserve a research-only identity and its reverse handle index together."""
        rows = self.research_rows_if_new(
            product_id=product_id, handle=handle, title=title, kind=kind, metadata=metadata,
        )
        return bool(rows) and self._store.insert_snapshots(rows)

    def knows_public_handle(self, product_id, handle: str) -> bool:
        return bool(self._matching_rows(product_id, {"metadata": {"handle": handle}}))

    def research_rows_if_new(
        self, *, product_id, handle: str, title: str, kind: str, metadata: dict,
    ) -> list[tuple[str, str, dict]]:
        """Prepare both unique keys for an atomic insert or reserve transfer."""
        handle = handle.casefold()
        if not re.fullmatch(r"[a-z][a-z0-9_]{4,31}", handle) or handle.endswith("bot"):
            return []
        incoming = {
            "product_id": str(product_id),
            "canonical_key": f"telegram:{handle}:community",
            "title": title, "kind": kind, "url": f"https://t.me/{handle}",
            "metadata": {
                **metadata, "handle": handle, "audience_decision": "UNKNOWN",
                "community_fit_pass": False, "native_research_status": "NOT_CHECKED",
                "actionability": "RESEARCH_ONLY", "action_target_url": None,
                "action_target_specific": False, "publisher_permission_verified": False,
            },
        }
        if self._matching_rows(product_id, incoming):
            return []
        row = self._merge_rows(product_id, [], incoming)
        alias = f"handle:{handle}"
        return [
            (TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], row),
            (TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, self._alias_index_key(product_id, alias),
             {"product_id": str(product_id), "alias": alias, "registry_id": row["id"]}),
        ]

    def upsert(
        self,
        *,
        product_id: object,
        canonical_key: str,
        title: str,
        url: str | None,
        kind: str,
        metadata: dict,
    ) -> dict:
        incoming = {
            "product_id": str(product_id),
            "canonical_key": str(canonical_key or ""),
            "title": str(title or ""),
            "url": str(url or ""),
            "kind": str(kind or ""),
            "metadata": dict(metadata or {}),
        }
        # A reviewed decision can land after the worker read an older fit.
        # Re-read it on conflict, including when a handle row moves to a peer ID.
        for _ in range(6):
            matched = self._matching_rows(product_id, incoming)
            merged = self._merge_rows(product_id, list(matched.values()), incoming)
            storage_key = str(merged["id"])
            changes = [
                (TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, storage_key, matched.pop(storage_key, None), merged),
                *((TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, key, row, None) for key, row in matched.items()),
            ]
            for alias in sorted(self._identity_aliases(self._aliases(merged))):
                key = self._alias_index_key(product_id, alias)
                prior = self._store.get(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, key)
                index = {"product_id": str(product_id), "alias": alias, "registry_id": storage_key}
                if prior != index:
                    changes.append((TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, key, prior, index))
            if self._store.replace_snapshots(changes):
                return merged
        raise RuntimeError("Telegram community changed during update")

    def _matching_rows(self, product_id: object, incoming: dict) -> dict[str, dict]:
        """Resolve rows through stable keys and reverse aliases without a namespace scan."""
        aliases = set(self._aliases(incoming))
        entity_id = self._row_metadata(incoming).get("telegram_entity_id")
        matched: dict[str, dict] = {}
        checked_storage_keys: set[str] = set()
        checked_aliases: set[str] = set()

        while True:
            storage_keys = self._storage_keys_for_aliases(product_id, aliases)
            for alias in sorted(self._identity_aliases(aliases) - checked_aliases):
                checked_aliases.add(alias)
                index = self._store.get(
                    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
                    self._alias_index_key(product_id, alias),
                )
                if isinstance(index, dict):
                    registry_id = str(index.get("registry_id") or "")
                    if registry_id:
                        storage_keys.add(registry_id)

            pending = storage_keys - checked_storage_keys
            if not pending:
                break
            checked_storage_keys.update(pending)
            before_alias_count = len(aliases)
            for storage_key in sorted(pending):
                row = self._store.get(
                    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
                    storage_key,
                )
                if not isinstance(row, dict):
                    continue
                saved_entity = self._row_metadata(row).get("telegram_entity_id")
                if entity_id is not None and saved_entity is not None and str(saved_entity) != str(entity_id):
                    continue
                if entity_id is None and saved_entity is not None:
                    entity_id = saved_entity
                matched[storage_key] = row
                aliases.update(self._aliases(row))
            if len(aliases) == before_alias_count:
                break
        return matched

    @staticmethod
    def _alias_index_key(product_id: object, alias: str) -> str:
        return f"{product_id}:{str(alias or '').casefold()}"

    @staticmethod
    def _identity_aliases(aliases: set[str]) -> set[str]:
        return {alias for alias in aliases if str(alias).startswith(("entity:", "handle:", "invite:"))}

    @staticmethod
    def _storage_keys_for_aliases(product_id: object, aliases: set[str]) -> set[str]:
        keys: set[str] = set()
        prefix = f"{product_id}:"
        for alias in aliases:
            value = str(alias or "").casefold()
            if value.startswith(("entity:", "handle:", "invite:")):
                keys.add(f"{prefix}{value}")
                continue
            if not value.startswith("canonical:telegram:"):
                continue
            canonical = value.removeprefix("canonical:telegram:")
            if canonical.startswith("invite:") and canonical.endswith(":community"):
                token = canonical.removeprefix("invite:").removesuffix(":community")
                if token:
                    keys.add(f"{prefix}invite:{token}")
                continue
            if not canonical.endswith(":community"):
                continue
            identity = canonical.removesuffix(":community")
            if not identity:
                continue
            if identity.lstrip("-").isdigit():
                keys.add(f"{prefix}entity:{identity}")
            else:
                keys.add(f"{prefix}handle:{identity}")
        return keys

    def _merge_rows(self, product_id: object, rows: list[dict], incoming: dict) -> dict:
        now = datetime.now(UTC).isoformat()
        all_rows = [*rows, incoming]
        aliases = sorted({alias for row in all_rows for alias in self._aliases(row)})

        entity_id = self._first_entity_id(all_rows)
        handle = self._first_handle(all_rows)
        invite_hash = self._first_invite_hash(all_rows)
        identity = (
            f"entity:{entity_id}"
            if entity_id is not None
            else f"handle:{handle}"
            if handle
            else f"invite:{invite_hash}"
            if invite_hash
            else f"canonical:{str(incoming.get('canonical_key') or '').casefold()}"
        )
        storage_key = f"{product_id}:{identity}"

        audience_fit = self._merged_audience_fit(rows, incoming, now)
        native_snapshot = self._latest_native_snapshot(rows, incoming)
        compatibility_metadata = self._compatibility_metadata(
            rows,
            incoming,
            audience_fit,
            native_snapshot,
        )

        first_seen_at = min(
            [str(row.get("first_seen_at") or row.get("updated_at") or now) for row in rows] or [now]
        )
        latest_verified_row = self._latest_verified_row(rows, incoming)
        display_source = latest_verified_row or incoming

        return {
            "id": storage_key,
            "product_id": str(product_id),
            "canonical_key": self._canonical_key(
                entity_id,
                handle,
                invite_hash,
                incoming,
            ),
            "title": str(display_source.get("title") or incoming.get("title") or ""),
            "url": str(display_source.get("url") or incoming.get("url") or ""),
            "kind": str(display_source.get("kind") or incoming.get("kind") or ""),
            "aliases": aliases,
            "audience_fit": audience_fit,
            "native_snapshot": native_snapshot,
            "metadata": compatibility_metadata,
            "first_seen_at": first_seen_at,
            "updated_at": now,
        }

    def _merged_audience_fit(self, rows: list[dict], incoming: dict, now: str) -> dict:
        historical = []
        scope = audience_revision(self._store, incoming.get("product_id"))
        for row in rows:
            metadata = self.hydrate_metadata(row)
            decision = metadata.get("audience_decision", "UNKNOWN")
            if decision not in {"CONFIRMED", "REJECTED"}:
                continue
            fit = dict(row.get("audience_fit") or {})
            historical.append(
                {
                    **fit,
                    "status": decision,
                    "confirmed": decision == "CONFIRMED",
                    "reason": metadata.get("community_fit_reason") or "REGISTRY_CONFIRMED",
                    "terms": list(fit.get("terms") or metadata.get("community_fit_terms") or []),
                    "decided_at": fit.get("decided_at") or fit.get("confirmed_at") or row.get("updated_at"),
                    "product_revision_id": fit.get(
                        "product_revision_id", metadata.get("product_revision_id")
                    ),
                }
            )
        prior = max(
            historical,
            key=lambda item: (
                self._timestamp_value(item.get("decided_at")),
                item["status"] == "REJECTED",
            ),
            default={},
        )
        metadata = dict(incoming.get("metadata") or {})
        decision = metadata.get("audience_decision")
        if decision not in {"CONFIRMED", "REJECTED"}:
            decision = "CONFIRMED" if metadata.get("community_fit_pass") is True else "UNKNOWN"
        try:
            require_current_result(
                self._store,
                incoming.get("product_id"),
                metadata.get("product_revision_id"),
            )
        except KeyError:
            decision = "UNKNOWN"
            metadata.pop("audience_decision_override", None)
        if "audience_revision_id" in metadata and metadata["audience_revision_id"] != scope:
            decision = "UNKNOWN"
            metadata.pop("audience_decision_override", None)
        # Keep both terminal decisions through metadata-only/native refreshes.
        override = metadata.get("audience_decision_override") is True
        reuse = prior and not override
        if reuse:
            return {**prior, "audience_revision_id": scope}
        return {
            "product_revision_id": metadata.get("product_revision_id"),
            "audience_revision_id": scope,
            "status": decision,
            "confirmed": decision == "CONFIRMED",
            "reason": str(metadata.get("community_fit_reason") or ""),
            "terms": list(metadata.get("community_fit_terms") or [])[:20],
            "confirmed_at": now if decision == "CONFIRMED" else "",
            "decided_at": now if decision != "UNKNOWN" else "",
        }

    def _latest_native_snapshot(self, rows: list[dict], incoming: dict) -> dict:
        candidates: list[dict] = []
        for row in rows:
            snapshot = row.get("native_snapshot")
            if isinstance(snapshot, dict) and snapshot:
                candidates.append(dict(snapshot))
            else:
                metadata = dict(row.get("metadata") or {})
                if metadata:
                    candidates.append(self._native_fields(metadata))
        incoming_metadata = dict(incoming.get("metadata") or {})
        if incoming_metadata:
            candidates.append(self._native_fields(incoming_metadata))
        candidates = [item for item in candidates if item]
        if not candidates:
            return {}
        return max(candidates, key=self._native_rank)

    def _latest_verified_row(self, rows: list[dict], incoming: dict) -> dict | None:
        candidates = [*rows, incoming]
        verified = [
            row
            for row in candidates
            if str(self.hydrate_metadata(row).get("native_research_status") or "").upper() == "VERIFIED"
        ]
        if not verified:
            return None
        return max(
            verified,
            key=lambda row: self._timestamp_value(
                self.hydrate_metadata(row).get("source_checked_at") or row.get("updated_at")
            ),
        )

    def _compatibility_metadata(
        self,
        rows: list[dict],
        incoming: dict,
        audience_fit: dict,
        native_snapshot: dict,
    ) -> dict:
        metadata: dict = {}
        for row in rows:
            metadata.update(dict(row.get("metadata") or {}))
        metadata.update(dict(incoming.get("metadata") or {}))
        metadata.pop("audience_decision_override", None)
        for key in _DYNAMIC_METADATA_KEYS | _FIT_METADATA_KEYS:
            metadata.pop(key, None)
        metadata.update(native_snapshot)
        if audience_fit.get("confirmed") is True:
            metadata.update(
                {
                    "registry_confirmed": True,
                    "community_fit_pass": True,
                    "community_fit_reason": str(audience_fit.get("reason") or "REGISTRY_CONFIRMED"),
                    "community_fit_terms": list(audience_fit.get("terms") or []),
                }
            )
        metadata["audience_decision"] = audience_fit.get("status", "UNKNOWN")
        metadata["community_fit_pass"] = audience_fit.get("confirmed") is True
        metadata["registry_confirmed"] = audience_fit.get("confirmed") is True
        metadata["community_fit_reason"] = str(audience_fit.get("reason") or "")
        return metadata

    @classmethod
    def _aliases(cls, row: dict) -> set[str]:
        metadata = cls._row_metadata(row)
        aliases = {str(item).casefold() for item in list(row.get("aliases") or []) if item}
        canonical_key = str(row.get("canonical_key") or "").strip().casefold()
        if canonical_key:
            aliases.add(f"canonical:{canonical_key}")
        registry_key = str(metadata.get("community_registry_key") or "").strip().casefold()
        if registry_key:
            aliases.add(f"canonical:{registry_key}")

        entity_id = metadata.get("telegram_entity_id")
        if entity_id is not None:
            aliases.add(f"entity:{entity_id}")
        handle = str(metadata.get("handle") or "").strip().lstrip("@").casefold()
        if handle:
            aliases.add(f"handle:{handle}")
            aliases.add(f"canonical:telegram:{handle}:community")
        invite_hash = str(metadata.get("invite_token_hash") or "").strip().casefold()
        if invite_hash:
            aliases.add(f"invite:{invite_hash}")

        url_handle = cls._handle_from_url(str(row.get("url") or ""))
        if url_handle:
            aliases.add(f"handle:{url_handle}")
            aliases.add(f"canonical:telegram:{url_handle}:community")
        return aliases

    @classmethod
    def _row_metadata(cls, row: dict) -> dict:
        metadata = dict(row.get("metadata") or {})
        snapshot = row.get("native_snapshot")
        if isinstance(snapshot, dict):
            metadata.update(snapshot)
        return metadata

    @classmethod
    def _first_entity_id(cls, rows: list[dict]) -> object | None:
        for row in reversed(rows):
            value = cls._row_metadata(row).get("telegram_entity_id")
            if value is not None:
                return value
        return None

    @classmethod
    def _first_handle(cls, rows: list[dict]) -> str:
        for row in reversed(rows):
            value = str(cls._row_metadata(row).get("handle") or "").strip().lstrip("@").casefold()
            if value:
                return value
        for row in reversed(rows):
            value = cls._handle_from_url(str(row.get("url") or ""))
            if value:
                return value
        return ""

    @classmethod
    def _first_invite_hash(cls, rows: list[dict]) -> str:
        for row in reversed(rows):
            value = str(cls._row_metadata(row).get("invite_token_hash") or "").strip().casefold()
            if value:
                return value
        return ""

    @staticmethod
    def _canonical_key(
        entity_id: object | None,
        handle: str,
        invite_hash: str,
        incoming: dict,
    ) -> str:
        if entity_id is not None:
            return f"telegram:{entity_id}:community"
        if handle:
            return f"telegram:{handle}:community"
        if invite_hash:
            return f"telegram:invite:{invite_hash}:community"
        return str(incoming.get("canonical_key") or "")

    @classmethod
    def _native_fields(cls, metadata: dict) -> dict:
        return {key: metadata[key] for key in _DYNAMIC_METADATA_KEYS if key in metadata}

    @classmethod
    def _native_rank(cls, metadata: dict) -> tuple[int, float]:
        verified = 1 if str(metadata.get("native_research_status") or "").upper() == "VERIFIED" else 0
        timestamp = cls._timestamp_value(
            metadata.get("source_checked_at") or metadata.get("last_activity_at")
        )
        return verified, timestamp

    @staticmethod
    def _timestamp_value(value: object) -> float:
        if not value:
            return 0.0
        if isinstance(value, datetime):
            parsed = value
        else:
            try:
                parsed = datetime.fromisoformat(str(value))
            except (TypeError, ValueError):
                return 0.0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).timestamp()

    @staticmethod
    def _handle_from_url(value: str) -> str:
        if not value:
            return ""
        parts = urlsplit(value)
        host = parts.netloc.casefold().removeprefix("www.")
        if host not in {"t.me", "telegram.me"}:
            return ""
        segments = [segment for segment in parts.path.split("/") if segment]
        if not segments:
            return ""
        if segments[0].startswith("+") or segments[0].casefold() == "joinchat":
            return ""
        if segments[0].casefold() == "s" and len(segments) > 1:
            return segments[1].casefold()
        return segments[0].casefold()
