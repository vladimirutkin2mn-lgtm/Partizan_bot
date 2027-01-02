from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from itertools import product as cartesian_product
from itertools import zip_longest
from urllib.parse import unquote, urlsplit
from uuid import UUID

from app import telegram_search_ab as ab
from app.customer_live_opportunities import (
    CUSTOMER_LIVE_OPPORTUNITY_NAMESPACE,
    CUSTOMER_PROJECT_NAMESPACE,
)
from app.discovery_relevance_learning import (
    DiscoveryRelevanceLearningService,
    discovery_relevance_learning_service,
)
from app.distribution_types import DistributionPlatform, OpportunityKind
from app.platform_discovery import (
    PlatformCandidate,
    PlatformDiscoveryRequest,
    TelegramDiscoveryAdapter,
)
from app.product_revisions import assert_source_current
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.search import SearchHit
from app.telegram_audience_decisions import audience_fingerprint, audience_revision, audience_summary
from app.telegram_audience_semantic_fit import TelegramAudienceSemanticFit
from app.telegram_community_promotion_rules import explicitly_prohibits_promotion
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE as _TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
)
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue, public_candidate_ref
from app.telegram_discovery_strategy import _PROMOTIONAL_PATTERNS, ExpandedTelegramDiscoveryAdapter
from app.telegram_group_suitability import group_suitability, retain_group_language
from app.telegram_hub_reserve import (
    count_pending,
    release_hubs,
    reserve_hubs,
    select_hub_seed,
    usable_hub_reserve_count,
)
from app.telegram_manual_native import ManualNativeAttempt, operator_handle
from app.telegram_native_flood_wait import record_research_flood_wait, research_flood_wait_until
from app.telegram_participation_target import (
    latest_linked_comment_target,
    select_telegram_participation_target,
)
from app.telegram_research import (
    GROUP_EVIDENCE_VERSION,
    PartialTelegramSnapshots,
    TelegramFloodWaitError,
    TelegramResearchConnector,
    TelegramResearchUnavailableError,
    TelegramSurfaceKind,
)
from app.telegram_review_policy import telegram_review_policy
from app.telegram_saved_target_bridge import sync_verified_telegram_opportunity
from app.telegram_search_languages import search_languages, usable_hint
from app.telegram_search_rotation import (
    assert_language_selection,
    language_order,
    localized_requests,
    native_requests,
    surface_rank,
    web_requests,
)
from app.telegram_search_surfaces import preferred_surface
from app.telegram_similar_channels import release_recommendations, select_seed, stage_recommendations

COMMUNITY_FIRST_TELEGRAM_QUERY_BUDGET = 3
TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE = _TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE
TELEGRAM_NATIVE_REPLENISH_NAMESPACE = "telegram_native_replenishment"
TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE = "telegram_native_replenishment_day"
TELEGRAM_NATIVE_HINT_NAMESPACE = "telegram_native_pending_hints"
TELEGRAM_NATIVE_MIN_CONFIRMED_COMMUNITIES = 3
TELEGRAM_NATIVE_REPLENISH_COOLDOWN = timedelta(hours=24)
TELEGRAM_NATIVE_SHORTAGE_COOLDOWN = timedelta(hours=6)
_NATIVE_DAY_SUFFIXES = ("", ":second", ":third", ":fourth")
TELEGRAM_NATIVE_QUERY_CACHE_TTL = timedelta(days=7)
_NATIVE_COMPLETED = frozenset({
    "FOUND", "NO_FIT_MATCH", "QUALIFICATION_PENDING", "NO_NEW_COMMUNITIES", "STAGED_UNVERIFIED",
})
_POST_JOIN_REFRESH_WINDOW = timedelta(hours=24)
_QUERY_POLICY = "topic-phrases-v3"


def _query_scope(source, audience, icps, languages) -> list[str | None]:
    return [_QUERY_POLICY, source, audience or audience_fingerprint(icps), *languages]


def native_audience_scope(store, product, icps) -> list[str | None]:
    return _query_scope(
        assert_source_current(store, product), audience_revision(store, product.id),
        icps, assert_language_selection(store, product),
    )


_SEMANTIC_UTILITY_TERMS = {
    "site",
    "telegram",
    "channel",
    "group",
    "chat",
    "community",
    "discussion",
    "english",
    "comments",
    "questions",
    "public",
    "replies",
    "education",
    "advice",
    "online",
    "any",
    "https",
    "канал",
    "группа",
    "чат",
    "сообщество",
    "обсуждение",
    "комментарии",
    "вопросы",
    "советы",
}


class CommunityFirstTelegramDiscoveryAdapter(ExpandedTelegramDiscoveryAdapter):
    """Treat a Telegram community as the opportunity and posts as evidence/targets."""

    def __init__(
        self,
        research_connector=None,
        *,
        use_default_research_connector: bool = True,
        adaptive_hints: list[str] | tuple[str, ...] | None = None,
        relevance_learning_service: DiscoveryRelevanceLearningService | None = None,
        store: RuntimeStateStore | None = None,
        publisher_access_gate=None,
    ) -> None:
        super().__init__(
            research_connector=research_connector,
            use_default_research_connector=use_default_research_connector,
            adaptive_hints=adaptive_hints,
            relevance_learning_service=(relevance_learning_service or discovery_relevance_learning_service),
        )
        self._store = store or get_runtime_store()
        from app.telegram_publisher_access import TelegramPublisherAccessGate

        self._publisher_access = publisher_access_gate or TelegramPublisherAccessGate(self._store)
        self._registry = TelegramCommunityRegistry(self._store)
        self._semantic_fit = TelegramAudienceSemanticFit(store=self._store)
        self._product_id: UUID | None = None
        self._source_revision: str | None = None
        self._source_audience_revision: str | None = None
        self._fit_product = None
        self._fit_icp = None

    def build_requests(self, product, icp) -> list[PlatformDiscoveryRequest]:
        self._prepare_context(product, icp)
        return web_requests(product, icp, search_languages(product), COMMUNITY_FIRST_TELEGRAM_QUERY_BUDGET)

    def _prepare_context(self, product, icp):
        self._product_id = getattr(product, "id", None)
        self._source_revision = assert_source_current(self._store, product) if self._product_id else None
        self._source_audience_revision = audience_revision(self._store, self._product_id)
        if self._product_id:
            assert_language_selection(self._store, product)
        self._fit_product = product
        saved_icps = (self._store.get("icp_generation", str(self._product_id)) or {}).get("icps")
        self._fit_icp = audience_summary(saved_icps or [icp])

    def _screen_group(self, metadata, kind, *, now=None) -> bool:
        """A topical match cannot compensate for an unsuitable group."""
        if kind != OpportunityKind.GROUP:
            return True
        result = group_suitability(metadata, search_languages(self._fit_product), now=now)
        metadata["group_suitability"] = result
        if result == "ELIGIBLE":
            return True
        # Keep the independently verified audience and access evidence. Do not
        # persist a permanent rejection for a transient property of the chat.
        reason = metadata.get("community_only_reason")
        metadata.update(
            publisher_target_eligible=False, actionability="RESEARCH_ONLY", action_target_url=None,
            action_target_specific=False,
            community_only_reason=(
                reason if reason == "PUBLISHER_ACCESS_NO_WRITE_ACCESS" else "GROUP_" + result
            ),
        )
        return False

    def _defer_group(self, metadata, *, now):
        """Avoid checking the same unsuitable peer on each rotation or new query."""
        version = metadata.get("group_evidence_version")
        if type(version) is not int or version != GROUP_EVIDENCE_VERSION:
            return False
        observed = self._replenishment_timestamp(metadata.get("source_checked_at"))
        if not timedelta(0) <= now - observed < TELEGRAM_NATIVE_QUERY_CACHE_TTL:
            return False
        return group_suitability(metadata, search_languages(self._fit_product), now=now) in {
            "TOO_SMALL", "INACTIVE", "LANGUAGE_MISMATCH",
        }

    async def _reconcile_cached_direct_audiences(self, product, icp) -> int:
        """Persist prior validated DIRECT verdicts; never buy them again.

        Semantic pilots store verified judgments in a separate cache. A cache
        hit by itself does not update the canonical registry, so previously
        approved communities can be treated as unconfirmed on the next run.
        Cache-only evaluation checks product/ICP/title/about fingerprint, TTL,
        native verification and the grounded direct_fit verdict. It makes no
        model or Telegram calls. Publisher rights remain a separate gate.
        """
        if self._fit_product is None:
            self.build_requests(product, icp)
        if not isinstance(self._product_id, UUID):
            return 0
        reconciled = 0
        for row in self._registry.list_for_product(self._product_id):
            metadata = self._registry.hydrate_metadata(row)
            if metadata.get("audience_decision") in {"CONFIRMED", "REJECTED"}:
                continue
            if str(metadata.get("native_research_status") or "") != "VERIFIED":
                continue
            if str(metadata.get("access_state") or "").upper() == "JOIN_REQUIRED":
                continue
            if not self._screen_group(metadata, row.get("kind")):
                continue
            handle = str(metadata.get("handle") or "").strip().lstrip("@").casefold()
            if not handle:
                continue
            cached = await self._semantic_fit.evaluate(
                product=product,
                icp=self._fit_icp or icp,
                handle=handle,
                title=str(row.get("title") or ""),
                metadata=metadata,
                cache_only=True,
            )
            if cached.get("status") != "CACHED":
                continue
            updated = dict(metadata)
            self._apply_semantic_decision(updated, cached, cached=True)
            if updated.get("audience_decision") not in {"CONFIRMED", "REJECTED"}:
                continue
            updated.update(
                {
                    "product_revision_id": self._source_revision,
                    "audience_revision_id": self._source_audience_revision,
                    "publisher_permission_verified": False,
                    "actionability": "RESEARCH_ONLY",
                    "action_target_url": None,
                    "action_target_specific": False,
                    "community_only_reason": "CACHED_FIT_AWAITING_FRESH_TARGET",
                }
            )
            self._registry.upsert(
                product_id=self._product_id,
                canonical_key=str(row.get("canonical_key") or ""),
                title=str(row.get("title") or handle),
                url=str(row.get("url") or f"https://t.me/{handle}"),
                kind=str(row.get("kind") or "CHANNEL"),
                metadata=updated,
            )
            reconciled += 1
        return reconciled

    @staticmethod
    def _is_public_group_url(url: object, handle: str) -> bool:
        return bool(
            re.fullmatch(r"[a-z0-9_]{5,32}", handle)
            and str(url or "").rstrip("/").casefold()
            in {f"https://t.me/{handle}", f"https://telegram.me/{handle}"}
        )

    def _may_research_before_join(self, handle, url, kind, access=None):
        if not self._is_public_group_url(url, handle):
            return False
        project = self._publisher_access.project_id(self._product_id)
        if project is None or self._publisher_access.restrictions.account_key(project) is None:
            return False
        grant = self._store.get("customer_telegram_automation_authorization", str(project)) or {}
        owner = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project)) or {}
        linked = (access or {}).get("linked_chat_id")
        if kind == OpportunityKind.CHANNEL or (kind == "UNKNOWN" and linked):
            mandate = self._store.get("growth_mandate", str(self._product_id)) or {}
            if not (
                (access is None or (type(linked) is int and linked > 0))
                and mandate.get("status") == "ACTIVE" and mandate.get("autonomous_prepare") is True
                and "TELEGRAM" in (mandate.get("allowed_platforms") or [])
                and "COMMENT" in (mandate.get("allowed_actions") or [])
            ):
                return False
        elif kind != OpportunityKind.GROUP and not (
            kind == "UNKNOWN" and (access is None or access.get("reason") == "USER_NOT_PARTICIPANT")
        ):
            return False
        return (
            (owner.get("channel_preferences") or {}).get("TELEGRAM") == "AUTO"
            and grant.get("status") == "ENABLED"
            and grant.get("allow_community_joins") is True
            and self._publisher_access.restrictions.get(project, handle) is None
        )

    def _joined_source_for_refresh(
        self, project_id: UUID | None, account_key: str | None, row: dict, metadata: dict,
        handle: str, now: datetime,
    ) -> tuple[str, datetime] | None:
        if (
            project_id is None
            or account_key is None
            or row.get("kind") not in {OpportunityKind.GROUP.value, OpportunityKind.CHANNEL.value}
            or metadata.get("audience_decision") != "CONFIRMED"
            or metadata.get("native_research_status") != "VERIFIED"
            or metadata.get("surface_kind") != row.get("kind")
            or not self._is_public_group_url(row.get("url"), handle)
        ):
            return None
        entity_id = str(metadata.get("telegram_entity_id") or "")
        if not re.fullmatch(r"[1-9][0-9]*", entity_id):
            return None
        from app.telegram_autonomous_membership_recovery import AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS

        channel = row.get("kind") == OpportunityKind.CHANNEL.value
        destination_id = str(metadata.get("linked_discussion_id") or "") if channel else entity_id
        attempt = self._store.get(
            AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS, f"{project_id}:{destination_id}"
        ) or {}
        if (
            attempt.get("status") != "JOINED_AND_READY"
            or str(attempt.get("product_id")) != str(self._product_id)
            or attempt.get("publisher_account_key") != account_key
            or attempt.get("handle") != handle
            or str(attempt.get("target_id")) != destination_id
            or (channel and str(attempt.get("source_channel_id")) != entity_id)
        ):
            return None
        ready_at = self._replenishment_timestamp(attempt.get("ready_at"))
        previous = self._replenishment_timestamp(metadata.get("source_checked_at"))
        if (
            not timedelta(0) <= now - ready_at <= _POST_JOIN_REFRESH_WINDOW
            or not datetime.min.replace(tzinfo=UTC) < previous < ready_at
        ):
            return None
        return entity_id, ready_at

    async def refresh_registered(
        self, product, icps, *, now: datetime | None = None, batch_report: dict | None = None,
        joined_only: set[str] | None = None, linked_handles: tuple[str, ...] = (),
    ) -> list[PlatformCandidate]:
        """Rotate saved peers or re-read just the verified receipts without advancing the rotation."""
        self._product_id = getattr(product, "id", None)
        if self._product_id is None or not icps:
            return []
        self._registry.apply_reviewed_corrections(self._product_id)
        # Existing peers use their saved identity, even when there is no safe
        # search term in the selected language. Never issue a search here.
        self._prepare_context(product, icps[0])
        # This request never goes to a search provider. Keep the existing fit
        # evidence independent of whether an external query can be built.
        request = self._request(
            OpportunityKind.GROUP, self._stable_search_anchor(product, icps[0]),
            self._participation_terms(self._market_language(product)[1])[2],
            "Telegram group community audience", *self._market_language(product),
        )
        self._fit_icp = audience_summary(
            (self._store.get("icp_generation", str(self._product_id)) or {}).get("icps") or icps
        )
        # Semantic pilot results can be valid without being present in the
        # canonical audience flags. Reconcile validated cache hits first so
        # those peers take the one-latest-message refresh path, not 4 posts.
        if joined_only is None:
            await self._reconcile_cached_direct_audiences(product, icps[0])
        checked_at = now or datetime.now(UTC)
        checked_at = (
            checked_at.replace(tzinfo=UTC) if checked_at.tzinfo is None else checked_at.astimezone(UTC)
        )
        rows = sorted(
            [
                row
                for row in self._registry.list_for_product(self._product_id)
                if self._registry.hydrate_metadata(row).get("audience_decision") != "REJECTED"
            ],
            key=lambda item: str(item.get("id") or item.get("canonical_key") or ""),
        )
        if not rows:
            return []

        # Only public handles can be inspected directly. Unverified invite
        # links remain in the registry and cannot become READY by refresh.
        by_handle: dict[str, dict] = {}
        joined: dict[str, tuple[str, datetime]] = {}
        project = self._publisher_access.project_id(self._product_id)
        account_key = self._publisher_access.restrictions.account_key(project) if project else None
        languages = search_languages(product)
        requalify = set()
        for row in rows:
            stored = self._registry.hydrate_metadata(row)
            original = row.get("metadata") or {}
            handle = str(stored.get("handle") or "").strip().lstrip("@").casefold()
            if not handle or handle in by_handle:
                continue
            receipt = self._joined_source_for_refresh(project, account_key, row, stored, handle, checked_at)
            if joined_only is not None and (handle not in joined_only or receipt is None):
                continue
            if row.get("kind") == "GROUP" and receipt is None:
                if self._defer_group(stored, now=checked_at):
                    continue
                if languages and group_suitability(stored, languages, now=checked_at) != "ELIGIBLE":
                    requalify.add(handle)
            if receipt is None and any(
                str(source.get("access_state") or "").upper() == "JOIN_REQUIRED"
                for source in (stored, original)
            ) and not self._may_research_before_join(handle, row.get("url"), row.get("kind")):
                continue
            by_handle[handle] = row
            if receipt is not None:
                joined[handle] = receipt
        if project is not None:
            by_handle = {
                handle: row
                for handle, row in by_handle.items()
                if self._publisher_access.restrictions.get(project, handle) is None
            }
        handles = sorted(by_handle)
        cursor_namespace = "telegram_registered_native_refresh_cursor"
        cursor_key = str(self._product_id)
        cursor = self._store.get(cursor_namespace, cursor_key) or {}
        if "rotation" in cursor:
            # Finish each pass before starting a new one. New arrivals cannot
            # move the rest of the batch by sorting before its previous position.
            order = [handle for handle in cursor["rotation"] if handle in by_handle] or handles
        else:
            # Resume the saved position once when upgrading from the old index.
            offset = int(cursor.get("next_index") or 0) % len(handles) if handles else 0
            order = handles[offset:]
        connector = self._research_connector
        batch_size = min(3, getattr(connector, "known_handle_limit", 3))
        last_attempt = self._replenishment_timestamp(cursor.get("last_attempt_at"))
        previous_batch = set(cursor.get("last_batch") or []) if not cursor.get("blocked_until") else set()
        priority = [
            handle for handle in handles
            if handle in joined and not (handle in previous_batch and last_attempt >= joined[handle][1])
        ][:batch_size]
        # A new grant or an upgrade from a pre-screening snapshot can unblock
        # public groups outside the saved rotation.
        # Use spare slots once and let the existing rotation keep moving.
        grant = self._store.get(
            "customer_telegram_automation_authorization", str(project),
        ) if project else None
        if grant and grant.get("allow_community_joins") is True and not cursor.get("blocked_until"):
            new_grant = last_attempt < self._replenishment_timestamp(grant.get("authorized_at")) <= checked_at
            for handle in handles:
                if len(priority) >= batch_size - 1:
                    break
                row = by_handle[handle]
                saved = self._registry.hydrate_metadata(row)
                first_screen = (
                    saved.get("audience_decision") == "CONFIRMED"
                    and saved.get("group_evidence_version") is None and handle not in previous_batch
                )
                if (handle not in priority and row.get("kind") == "GROUP"
                        and (first_screen or (new_grant and saved.get("audience_decision") == "UNKNOWN"))
                        and self._may_research_before_join(handle, row.get("url"), row.get("kind"))
                        and (self._publisher_access.restrictions.latest_access(project, handle) or {}).get(
                            "status") == "JOIN_REQUIRED"):
                    priority.append(handle)
        # Give one newly reserved referral a chance in the current batch. Leave
        # room for the ordinary rotation and never displace a post-join check.
        if joined_only is None and not cursor.get("blocked_until") and len(priority) < batch_size - 1:
            for handle in linked_handles:
                if handle in by_handle and handle not in priority:
                    priority.append(handle)
                    break
        batch = [*priority, *(handle for handle in order if handle not in priority)][:batch_size]
        if joined_only is not None:
            # Only a matching receipt for this product, account and destination can
            # participate. Never substitute unrelated peers when a receipt is stale.
            batch = handles[:batch_size]
        results = {}
        per_handle_error: dict[str, str] = {}
        inspection_error = None
        inspector = getattr(connector, "inspect_known", None)
        latest_inspector = getattr(connector, "inspect_latest_known", None)

        # Fit belongs to each individual peer, not the surrounding batch:
        # a qualified community needs just its newest post even when the
        # rotation also contains newly discovered, unqualified communities.
        confirmed_handles = [
            handle
            for handle in batch
            if handle not in requalify
            and self._registry.hydrate_metadata(by_handle[handle]).get("community_fit_pass") is True
        ]
        unconfirmed_handles = [handle for handle in batch if handle not in confirmed_handles]
        latest_only_handles = confirmed_handles if callable(latest_inspector) else []
        # A legacy test/transport with no single-post method can still
        # inspect old peers normally; production Telethon supports both.
        publisher_results = {}
        checked_access = {}
        read_before_join = set()
        joined_publisher_access = {}
        for handle in batch:
            metadata = dict(self._registry.hydrate_metadata(by_handle[handle]))
            if handle in joined:
                metadata.pop("publisher_community_access", None)
            if not await self._writable_for_research(metadata, handle):
                row = by_handle[handle]
                if (metadata.get("publisher_community_access") or {}).get("status") == "JOIN_REQUIRED" and (
                    self._may_research_before_join(
                        handle, row.get("url"), row.get("kind"), metadata["publisher_community_access"]
                    )
                ):
                    read_before_join.add(handle)
                else:
                    publisher_results[handle] = metadata
                    per_handle_error[handle] = metadata["community_only_reason"]
            elif (
                handle in joined
                and (metadata.get("publisher_community_access") or {}).get("status") == "READY"
                and account_key == self._publisher_access.restrictions.account_key(project)
            ):
                joined_publisher_access[handle] = metadata["publisher_community_access"]
            if metadata.get("publisher_community_access"):
                checked_access[handle] = metadata["publisher_community_access"]
        plan = [
            (
                confirmed_handles,
                latest_inspector if callable(latest_inspector) else inspector,
            ),
            (unconfirmed_handles, inspector),
        ]

        blocked_until = research_flood_wait_until(self._store, now=checked_at)
        deferred_for_flood = blocked_until is not None
        flood_during_attempt = False
        has_inspector = any(handles_for_method and callable(method) for handles_for_method, method in plan)
        if batch and not deferred_for_flood:
            for handles_for_method, method in plan:
                if not handles_for_method:
                    continue
                handles_for_method = [
                    handle for handle in handles_for_method if handle not in publisher_results
                ]
                if not handles_for_method:
                    continue
                if not callable(method):
                    for handle in handles_for_method:
                        per_handle_error[handle] = "INSPECTION_UNAVAILABLE"
                    inspection_error = inspection_error or "INSPECTION_UNAVAILABLE"
                    continue
                try:
                    inspected = await method(handles_for_method)
                    results.update({str(item.handle).casefold(): item for item in inspected})
                except TelegramFloodWaitError as exc:
                    blocked_until = record_research_flood_wait(self._store, exc.seconds, now=checked_at)
                    deferred_for_flood = True
                    flood_during_attempt = True
                    inspection_error = "TELEGRAM_FLOOD_WAIT"
                    break
                except Exception as exc:
                    error_type = type(exc).__name__
                    for handle in handles_for_method:
                        per_handle_error[handle] = error_type
                    inspection_error = inspection_error or error_type

        # A reused Telegram username is not the group we joined. Never carry
        # the old audience decision or join evidence onto the new identity.
        for handle in batch:
            snapshot = getattr(results.get(handle), "snapshot", None)
            if handle in joined and snapshot is not None and (
                str(snapshot.entity_id) != joined[handle][0]
                or snapshot.kind != by_handle[handle].get("kind")
                or (snapshot.kind == TelegramSurfaceKind.CHANNEL and (
                    snapshot.linked_discussion_id != self._registry.hydrate_metadata(
                        by_handle[handle]
                    ).get("linked_discussion_id")
                    or snapshot.linked_discussion_id != checked_access.get(handle, {}).get("linked_chat_id")
                ))
                or str(snapshot.username or "").casefold() != handle
                or not self._is_public_group_url(snapshot.url, handle)
                or self._replenishment_timestamp(snapshot.source_checked_at) < joined[handle][1]
            ):
                results.pop(handle)
                per_handle_error[handle] = "POST_JOIN_NATIVE_IDENTITY_NOT_VERIFIED"

        if batch and batch_report is not None and not deferred_for_flood:
            # Count even a newly rejected peer, which leaves the candidate list
            # below. A confirmed access restriction is not a transport failure.
            counts = {"verified": 0, "unavailable": 0, "retry": 0}
            for handle in batch:
                inspected = results.get(handle)
                if (per_handle_error.get(handle) in {
                    "PUBLISHER_ACCESS_NO_WRITE_ACCESS", "PUBLISHER_ACCESS_NO_DISCUSSION",
                    "PUBLISHER_ACCESS_JOIN_REQUIRED",
                } or getattr(inspected, "status", None) == "NOT_FOUND"):
                    counts["unavailable"] += 1
                elif getattr(inspected, "status", None) == "VERIFIED" and inspected.snapshot is not None:
                    counts["verified"] += 1
                else:
                    counts["retry"] += 1
            batch_report["registry_batch"] = counts

        if batch and has_inspector and blocked_until is None and joined_only is None:
            # A single peer-group error does not erase successfully inspected
            # neighbours. FloodWait keeps the interrupted batch pending.
            statuses = {
                handle: (
                    "RETRYABLE_FAILED"
                    if handle in per_handle_error
                    else str(getattr(results.get(handle), "status", "RETRYABLE_FAILED"))
                )
                for handle in batch
            }
            visited = [handle for handle in batch if handle in results or handle in per_handle_error]
            self._store.put(
                cursor_namespace,
                cursor_key,
                {
                    "rotation": [handle for handle in order if handle not in visited],
                    "last_batch": batch,
                    "last_batch_latest_only": len(latest_only_handles) == len(batch),
                    "last_batch_latest_handles": latest_only_handles,
                    "last_batch_context_handles": unconfirmed_handles,
                    "last_batch_statuses": statuses,
                    "last_batch_error_type": inspection_error,
                    "last_attempt_at": checked_at.isoformat(),
                    "blocked_until": None,
                },
            )
        elif batch and has_inspector and flood_during_attempt and joined_only is None:
            # Optional state recording if FloodWait was raised during this
            # attempt; preserve cursor position for the retry.
            self._store.put(
                cursor_namespace,
                cursor_key,
                {
                    "rotation": order,
                    "last_batch": batch,
                    "last_batch_latest_only": len(latest_only_handles) == len(batch),
                    "last_batch_latest_handles": latest_only_handles,
                    "last_batch_context_handles": unconfirmed_handles,
                    "last_batch_statuses": {handle: "DEFERRED_FLOOD_WAIT" for handle in batch},
                    "last_batch_error_type": "TELEGRAM_FLOOD_WAIT",
                    "last_attempt_at": checked_at.isoformat(),
                    "blocked_until": blocked_until.isoformat(),
                },
            )

        candidates: list[PlatformCandidate] = []
        for row in rows:
            metadata = self._registry.hydrate_metadata(row)
            handle = str(metadata.get("handle") or "").strip().lstrip("@").casefold()
            if joined_only is not None and (handle not in batch or row is not by_handle[handle]):
                continue
            if project is not None and self._publisher_access.restrictions.get(project, handle) is not None:
                await self._writable_for_research(metadata, handle)
            if handle in publisher_results:
                metadata.update(publisher_results[handle])
            has_fit = metadata.get("community_fit_pass") is True
            metadata["registry_confirmed"] = bool(has_fit)
            metadata["community_fit_pass"] = bool(has_fit)
            metadata.setdefault(
                "community_fit_reason",
                "REGISTRY_CONFIRMED" if has_fit else "NOT_YET_QUALIFIED",
            )
            status = "DEFERRED"
            if handle in batch:
                status = (
                    "RETRYABLE_FAILED"
                    if flood_during_attempt
                    else "DEFERRED_FLOOD_WAIT"
                    if deferred_for_flood
                    else "INSPECTION_UNAVAILABLE"
                    if per_handle_error.get(handle) == "INSPECTION_UNAVAILABLE"
                    else "RETRYABLE_FAILED"
                    if handle in per_handle_error
                    else str(getattr(results.get(handle), "status", "RETRYABLE_FAILED"))
                )
            metadata["registry_refresh_status"] = status
            metadata["registry_refresh_attempted"] = handle in batch and (
                not deferred_for_flood or flood_during_attempt
            )
            if blocked_until is not None:
                metadata["native_resume_after"] = blocked_until.isoformat()
            if flood_during_attempt and handle in batch:
                metadata["registry_refresh_error_type"] = "TELEGRAM_FLOOD_WAIT"
            elif handle in per_handle_error:
                metadata["registry_refresh_error_type"] = per_handle_error[handle]

            raw_kind = str(row.get("kind") or "CHANNEL").upper()
            kind = (
                OpportunityKind.GROUP if raw_kind == OpportunityKind.GROUP.value else OpportunityKind.CHANNEL
            )
            hits = []
            canonical_key = str(row.get("canonical_key") or "")
            title = str(row.get("title") or metadata.get("handle") or "Telegram community")
            url = str(row.get("url") or "") or None
            inspected = results.get(handle) if status == "VERIFIED" else None
            snapshot = getattr(inspected, "snapshot", None)
            if snapshot is not None:
                previous_id = metadata.get("telegram_entity_id")
                if previous_id is not None and str(snapshot.entity_id) != str(previous_id):
                    # The username now belongs to a different peer. Start its assessment
                    # with fresh evidence and no audience, policy or membership history.
                    metadata = {"previous_telegram_entity_id": previous_id, "audience_decision": "UNKNOWN"}
                    has_fit = False
                observed = self._native_metadata(request, snapshot)
                as_of = checked_at if now is not None else datetime.now(UTC)
                retain_group_language(
                    metadata, observed, now=as_of, event_id=getattr(snapshot, "group_event_only_id", None),
                )
                metadata.pop("group_language_evidence", None)
                metadata.pop("group_size_checked_at", None)
                if metadata.get("group_suitability") not in (None, "ELIGIBLE"):
                    metadata.pop("publisher_target_eligible", None)
                metadata.pop("group_suitability", None)
                metadata.update(observed)
                if handle in checked_access:
                    metadata["publisher_community_access"] = checked_access[handle]
                    metadata["publisher_target_eligible"] = checked_access[handle]["status"] == "READY"
                if handle in joined_publisher_access:
                    # Native inspection and the publisher gate both ran; the
                    # old invite-only hint no longer describes this public group.
                    metadata.update(
                        access_state="PUBLIC", publisher_target_eligible=True,
                        publisher_community_access=joined_publisher_access[handle],
                    )
                metadata["registry_refresh_status"] = "VERIFIED"
                metadata["registry_refresh_attempted"] = True
                canonical_key = f"telegram:{snapshot.entity_id}:community"
                kind = (
                    OpportunityKind.GROUP
                    if snapshot.kind == TelegramSurfaceKind.GROUP
                    else OpportunityKind.CHANNEL
                )
                title = snapshot.title
                url = snapshot.url
                hits.append(self._native_hit(request, snapshot))

                suitable = self._screen_group(metadata, kind, now=as_of)
                if suitable and not has_fit:
                    # A catalog row is only an untrusted discovery lead.
                    # Require actual Telegram-native community overlap before
                    # promoting it into the usable audience registry.
                    probe = PlatformCandidate(
                        platform=DistributionPlatform.TELEGRAM,
                        kind=kind,
                        canonical_key=canonical_key,
                        title=title,
                        url=url,
                        metadata=dict(metadata),
                        hits=list(hits),
                    )
                    has_fit, fit_reason, fit_terms = self._community_fit(request, probe)
                    metadata["community_fit_reason"] = fit_reason
                    metadata["community_fit_terms"] = fit_terms[:12]
                    if not has_fit:
                        await self._assess_audience(
                            metadata, title, handle, checked_access=checked_access.get(handle),
                            allow_join_research=handle in read_before_join,
                        )
                        has_fit = metadata.get("community_fit_pass") is True

                metadata["registry_confirmed"] = bool(has_fit)
                metadata["community_fit_pass"] = bool(has_fit)
                if handle in read_before_join:
                    self._mark_publisher_blocked(metadata, "JOIN_REQUIRED")
                    if not suitable:
                        metadata["community_only_reason"] = "GROUP_" + metadata["group_suitability"]
                if suitable and not has_fit:
                    # Native identity verification alone is NOT permission to
                    # draft against this audience, regardless of send access.
                    metadata["actionability"] = "RESEARCH_ONLY"
                    metadata["action_target_url"] = None
                    metadata["action_target_specific"] = False
                    metadata["community_only_reason"] = "AUDIENCE_FIT_UNCONFIRMED"
            else:
                self._screen_group(metadata, kind, now=checked_at if now is not None else datetime.now(UTC))

            candidate = PlatformCandidate(
                platform=DistributionPlatform.TELEGRAM,
                kind=kind,
                canonical_key=canonical_key,
                title=title,
                url=url,
                metadata=metadata,
                hits=hits,
            )
            if snapshot is not None:
                self._remember_community(candidate)
                if candidate.metadata.get("audience_decision") == "REJECTED":
                    continue
                # Registry research alone cannot supply a preview target.
                # Synchronize the fresh native evidence to its unique saved
                # opportunity; actionability remains a separate safety gate.
                # Native inspection stamps its result after the batch started.
                # Comparing it with the earlier batch clock makes fresh data
                # look future-dated and clears an otherwise usable target.
                sync_verified_telegram_opportunity(
                    self._store,
                    self._product_id,
                    candidate,
                    now=checked_at if now is not None else datetime.now(UTC),
                )
            if metadata.get("audience_decision") != "REJECTED":
                candidates.append(candidate)
        return candidates

    def _pending_native_hints(self, product, now):
        """Retain a bounded set across worker restarts, scoped to this product and audience."""
        key = str(product.id)
        prior = self._store.get(TELEGRAM_NATIVE_HINT_NAMESPACE, key)
        if not prior and not self._adaptive_hints:
            return {}
        scope = [
            _QUERY_POLICY, assert_source_current(self._store, product),
            audience_revision(self._store, product.id),
            *assert_language_selection(self._store, product),
        ]
        for _ in range(3):
            current = prior or {}
            age = now - self._replenishment_timestamp(current.get("queued_at"))
            active = (
                current.get("scope") == scope
                and timedelta(0) <= age < TELEGRAM_NATIVE_QUERY_CACHE_TTL
            )
            queued = (current.get("hints") or []) if active else []
            if not self._adaptive_hints:
                return current if active else {}
            clean = [h for h in [*queued, *self._adaptive_hints] if usable_hint(h)]
            hints = self._relevance_learning.filter_hints(product.id, clean)[:8]
            if not hints:
                return {}
            if hints == queued and active:
                return current
            updated = {"scope": scope, "queued_at": now.isoformat(), "hints": hints}
            if prior is None:
                saved = self._store.put_if_absent(TELEGRAM_NATIVE_HINT_NAMESPACE, key, updated)
            else:
                saved = self._store.compare_and_swap(TELEGRAM_NATIVE_HINT_NAMESPACE, key, prior, updated)
            if saved:
                return updated
            prior = self._store.get(TELEGRAM_NATIVE_HINT_NAMESPACE, key)
        return prior if prior and prior.get("scope") == scope else {}

    def _native_query_plan(self, product, icps, hints, *, language=None, surface=None):
        """Build the exact Telegram topics before deduplication and rotation."""
        languages = search_languages(product)
        if languages and not language:
            return {
                key: value
                for code in languages
                for key, value in self._native_query_plan(
                    product, icps, hints, language=code, surface=surface,
                ).items()
            }
        segment_plans = []
        for icp in icps:
            if language or hints:
                pairs = localized_requests(product, icp, language, hints=hints, preferred_surface=surface)
            else:
                pairs = [(request, None) for request in self.build_requests(product, icp)]
            segment_plans.append([
                (request, request.topic, hint)
                for request, hint in native_requests(pairs, english_variants=language == "en", icp=icp)
                if request.topic and len(request.topic) <= 96
            ])
        plans = {}
        for across_segments in zip_longest(*segment_plans):
            for plan in across_segments:
                if plan is not None:
                    digest = hashlib.sha256(plan[1].casefold().encode("utf-8")).hexdigest()
                    plans.setdefault(digest, plan)
        return plans

    def _reserve_native(self, state_key, prior, started, checked_at, last_attempt) -> bool:
        # Six hours between atomic product reservations bound any rolling
        # 24 hours, including across UTC midnight. Retain the first two legacy
        # keys. A worker losing the compare-and-swap never retries another slot.
        claim_key = f"{state_key}:{checked_at.date().isoformat()}"
        if checked_at.date() == last_attempt.date():
            for suffix in _NATIVE_DAY_SUFFIXES[1:]:
                if self._store.get(TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE, claim_key + suffix) is None:
                    claim_key += suffix
                    break
            else:
                return False
        claim = {"product_id": state_key, "claimed_at": checked_at.isoformat()}
        changes = [
            (TELEGRAM_NATIVE_REPLENISH_NAMESPACE, state_key, prior, started),
            (TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE, claim_key, None, claim),
        ]
        window = ab.assigned(self._store, state_key)
        if window and started.get("source") == "TELEGRAM_HUB_POST":
            # History discovery is not an arm of the existing experiment.
            return False
        source = "similar" if started.get("source") == "TELEGRAM_SIMILAR" else "native"
        if window or (prior or {}).get("audience_scope") != started["audience_scope"]:
            started.pop("similar_reserve", None)
            started.pop("last_similar_release_at", None)
            started.pop("hub_reserve", None)
            started.pop("last_hub_release_at", None)
        reserved = (ab.reserve_request(self._store, window, source, datetime.now(UTC), changes=changes)
                    if window else self._store.replace_snapshots(changes))
        if not reserved:
            return False
        old_day = (checked_at - timedelta(days=3)).date().isoformat()
        for suffix in _NATIVE_DAY_SUFFIXES:
            self._store.delete(
                TELEGRAM_NATIVE_REPLENISH_DAY_CLAIM_NAMESPACE, f"{state_key}:{old_day}{suffix}",
            )
        return True

    async def _replenish_similar(
        self, product, icps, seed, *, prior, scope, checked_at, last_attempt, recent_queries,
        mark, inspection, native_report, manual=None,
    ):
        if scope != native_audience_scope(self._store, product, icps):
            raise ValueError("AUDIENCE_CHANGED_DURING_ANALYSIS")
        key = str(product.id)
        started = {
            **(prior or {}), "source": "TELEGRAM_SIMILAR", "last_status": "STARTED",
            "last_attempt_at": checked_at.isoformat(), "last_similar_attempt_at": checked_at.isoformat(),
            "last_similar_seed": seed.digest, "last_query_kind": "SIMILAR_CHANNELS",
            "last_query": None, "last_query_hash": None, "last_query_surface": "CHANNEL",
            "last_query_hypothesis": None, "last_explicit_surface": None, "conclusive_no_fit": False,
            "recent_queries": {**recent_queries, seed.digest: checked_at.isoformat()},
            "audience_scope": scope, "last_candidate_count": 0, "pending_candidate_count": 0,
        }
        if not self._reserve_native(key, prior, started, checked_at, last_attempt):
            mark("DEFERRED_COOLDOWN", "NATIVE_DAY_CLAIMED")
            return
        state = dict(started)
        state.pop("last_error_type", None)
        requested = False
        try:
            if manual is not None:
                manual.attempted = True
                manual.seed = seed.handle
            window = ab.assigned(self._store, key)
            peers = await self._research_connector.recommend_public_channels(
                seed_entity_id=seed.entity_id, seed_handle=seed.handle,
            )
            requested = peers is not None
            if window:
                ab.require_live(self._store, window)
                ab.finish_request(self._store, window, "similar", datetime.now(UTC), requested=requested)
            # A different product revision or newer worker cannot inherit this response.
            if (scope != native_audience_scope(self._store, product, icps)
                    or self._store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, key) != started):
                raise ValueError("STALE_RECOMMENDATION")
            count, reserved = stage_recommendations(
                self._registry, product.id, seed, peers,
                restricted=self._publisher_access.restricted_handles(product.id), trace=manual,
                state=state, now=checked_at, languages=search_languages(product), save_overflow=not window,
            ) if peers else (0, 0)
        except Exception as exc:
            inspection["recommendation_requested"] = requested or getattr(
                exc, "recommendation_requested", False,
            )
            state.update(last_status="RETRYABLE_FAILED", last_error_type=type(exc).__name__,
                         recent_queries=recent_queries)
            due = checked_at + TELEGRAM_NATIVE_REPLENISH_COOLDOWN
            if isinstance(exc, TelegramFloodWaitError):
                blocked = record_research_flood_wait(self._store, exc.seconds, now=checked_at)
                state.update(next_attempt_at=blocked.isoformat(), last_error_type="TELEGRAM_FLOOD_WAIT")
                mark("DEFERRED_RATE_LIMIT", "TELEGRAM_FLOOD_WAIT", due=max(due, blocked))
            else:
                mark("FAILED_RETRYABLE", "RETRYABLE_FAILED", error=type(exc).__name__, due=due)
        else:
            inspection["recommendation_requested"] = requested
            if manual is not None and requested:
                inspection["similar_returned"] = len(peers)
            state.update(last_status="STAGED_UNVERIFIED" if count else "NO_NEW_COMMUNITIES",
                         last_candidate_count=count, pending_candidate_count=count)
            if native_report is not None:
                native_report["similar_staged"] = native_report.get("similar_staged", 0) + count
            saved = self._store.compare_and_swap(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, key, started, state)
            if saved and reserved:
                inspection["similar_reserved"] = reserved
            reason = "SIMILAR_CHANNELS_EMPTY" if requested else "SIMILAR_SEED_UNAVAILABLE"
            if count:
                mark("STAGED_UNVERIFIED", "SIMILAR_CHANNELS_STAGED", count=count)
            else:
                mark("COMPLETED", reason)
            return
        self._store.compare_and_swap(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, key, started, state)

    async def _replenish_hubs(
        self, product, icps, seed, *, prior, scope, checked_at, last_attempt,
        recent_queries, mark, inspection, native_report,
    ):
        """Use one ordinary native slot; never run a second text/recommendation query."""
        key = str(product.id)
        if scope != native_audience_scope(self._store, product, icps):
            raise ValueError("AUDIENCE_CHANGED_DURING_ANALYSIS")
        started = {
            **(prior or {}), "source": "TELEGRAM_HUB_POST", "last_status": "STARTED",
            "last_attempt_at": checked_at.isoformat(), "last_hub_attempt_at": checked_at.isoformat(),
            "last_hub_seed": seed.digest, "last_query_kind": "HUB_POSTS",
            "last_query": None, "last_query_hash": None, "last_query_hypothesis": None,
            "last_explicit_surface": None, "conclusive_no_fit": False,
            "recent_queries": {**recent_queries, seed.digest: checked_at.isoformat()},
            "audience_scope": scope, "last_candidate_count": 0, "pending_candidate_count": 0,
        }
        if not self._reserve_native(key, prior, started, checked_at, last_attempt):
            mark("DEFERRED_COOLDOWN", "NATIVE_DAY_CLAIMED")
            return
        state = dict(started)
        state.pop("last_error_type", None)
        requested = False
        try:
            if not self._hub_trial_clear(product.id, datetime.now(UTC)):
                raise ValueError("HUB_EXPERIMENT_ACTIVE")
            posts = await self._research_connector.find_public_channel_hubs(
                seed_entity_id=seed.entity_id, seed_handle=seed.handle,
            )
            requested = posts is not None
            if (not self._hub_trial_clear(product.id, datetime.now(UTC))
                    or scope != native_audience_scope(self._store, product, icps)
                    or self._store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, key) != started):
                raise ValueError("STALE_HUB_SEARCH")
            reserved = reserve_hubs(
                self._registry, product.id, seed, posts or (),
                state=state, now=checked_at, languages=search_languages(product),
                restricted=self._publisher_access.restricted_handles(product.id),
            )
        except Exception as exc:
            inspection["hub_requested"] = requested or getattr(exc, "history_requested", False)
            state.update(
                last_status="RETRYABLE_FAILED", last_error_type=type(exc).__name__,
                recent_queries=recent_queries,
            )
            due = checked_at + TELEGRAM_NATIVE_REPLENISH_COOLDOWN
            if isinstance(exc, TelegramFloodWaitError):
                blocked = record_research_flood_wait(self._store, exc.seconds, now=checked_at)
                state.update(next_attempt_at=blocked.isoformat(), last_error_type="TELEGRAM_FLOOD_WAIT")
                mark("DEFERRED_RATE_LIMIT", "TELEGRAM_FLOOD_WAIT", due=max(due, blocked))
            else:
                mark("FAILED_RETRYABLE", "RETRYABLE_FAILED", error=type(exc).__name__, due=due)
            self._store.compare_and_swap(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, key, started, state)
            return
        inspection["hub_requested"] = requested
        if requested:
            inspection["hub_posts"] = len(posts)
            inspection["hub_found"] = len({handle for post in posts for handle in post.handles})
        state["last_status"] = "STAGED_UNVERIFIED" if reserved else "NO_NEW_COMMUNITIES"
        if not self._store.compare_and_swap(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, key, started, state):
            mark("FAILED_RETRYABLE", "RETRYABLE_FAILED", error="STALE_HUB_SEARCH")
            return
        if reserved:
            inspection["hub_reserved"] = reserved
            if native_report is not None:
                native_report["hub_reserved"] = reserved
            if (scope == native_audience_scope(self._store, product, icps)
                    and self._hub_trial_clear(product.id, datetime.now(UTC))):
                _, released = release_hubs(
                    self._store, TELEGRAM_NATIVE_REPLENISH_NAMESPACE, self._registry, product.id, state,
                    now=checked_at, languages=search_languages(product),
                    restricted=self._publisher_access.restricted_handles(product.id),
                )
                if released:
                    inspection["hub_released"] = released
                    if native_report is not None:
                        native_report["hub_staged"] = released
            mark("STAGED_UNVERIFIED", "HUB_COMMUNITIES_STAGED", count=inspection.get("hub_released", 0))
        else:
            mark("COMPLETED", "HUB_POSTS_EMPTY" if requested else "HUB_SEED_UNAVAILABLE")

    def _hub_trial_clear(self, product_id, now):
        project = self._publisher_access.project_id(product_id)
        return not ab.assigned(self._store, str(product_id)) and (
            not project or ab.separate_probe_allowed(self._store, str(project), now)
        )

    async def replenish_native(
        self,
        product,
        icps,
        *,
        confirmed_count: int | None,
        language_coverage: dict[str, int] | None = None,
        surface_gaps: tuple[str, ...] = (),
        now: datetime | None = None,
        prospect_only: bool = False,
        allow_topic_fallback: bool = False,
        queue: TelegramDiscoveryStageQueue | None = None,
        native_report: dict | None = None,
        manual: ManualNativeAttempt | None = None,
        allow_hub_search: bool = True,
    ) -> list[PlatformCandidate]:
        """Run one bounded native query. A coverage-independent pass supplies no count."""
        hypothesis = None
        language = None
        languages = search_languages(product)
        inspection = {}
        manual_similar = manual is not None and manual.similar

        def mark(status, reason, *, query=None, count=0, due=None, error=None):
            if manual is not None:
                manual.mark(
                    status, reason, query=query, language=language, count=count, due=due,
                    inspection=inspection,
                )
            elif queue is not None:
                queue.mark(
                    "native", status, reason=reason, candidate_count=count, query=query,
                    next_attempt_at=due.isoformat() if due else None, error_type=error,
                    hypothesis=hypothesis if query else None,
                    query_language=language if query else None,
                    language_coverage=language_coverage if languages else None,
                    inspection=inspection,
                    source=("TELEGRAM_HUB_POST" if "hub_requested" in inspection
                            else "TELEGRAM_SIMILAR" if "recommendation_requested" in inspection
                            else "TELETHON_NATIVE"),
                    gate="COMMUNITY_FIT_AND_NATIVE_VERIFICATION",
                )

        self._product_id = getattr(product, "id", None)
        if self._product_id is None or not icps:
            mark("SKIPPED_NO_CANDIDATES", "NATIVE_QUERY_NOT_PLANNED")
            return []
        self._prepare_context(product, icps[0])
        # A missing count for a selected language is not a measured zero.
        measured = language_coverage if (
            languages and isinstance(language_coverage, dict)
            and all(type(language_coverage.get(code)) is int and language_coverage[code] >= 0
                    for code in languages)
        ) else None
        language_gap = measured is not None and any(
            measured[code] < TELEGRAM_NATIVE_MIN_CONFIRMED_COMMUNITIES for code in languages
        )
        # Only the registry or preflight can identify a missing enabled format.
        # A generic request for more targets is not sufficient evidence.
        surface_gaps = tuple(kind for kind in surface_gaps if kind in ("CHANNEL", "GROUP"))
        shortage = language_gap or (bool(surface_gaps) and (not languages or measured is not None))
        if (
            not surface_gaps and confirmed_count is not None
            and confirmed_count >= TELEGRAM_NATIVE_MIN_CONFIRMED_COMMUNITIES
            and (not languages or (measured is not None and not language_gap))
        ):
            mark("SKIPPED_SUFFICIENT", "VERIFIED_REGISTRY_COVERAGE")
            return []
        if not manual_similar and not callable(getattr(self._research_connector, "discover", None)):
            mark("SKIPPED_DISABLED", "NATIVE_RESEARCH_UNAVAILABLE")
            return []

        checked_at = now or datetime.now(UTC)
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=UTC)
        checked_at = checked_at.astimezone(UTC)
        pending = {} if prospect_only else self._pending_native_hints(product, checked_at)
        flood_until = research_flood_wait_until(self._store, now=checked_at)
        if flood_until is not None:
            mark("DEFERRED_RATE_LIMIT", "TELEGRAM_FLOOD_WAIT", due=flood_until)
            return []
        state_key = str(self._product_id)
        prior = self._store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, state_key)
        state = prior or {}
        scope = _query_scope(self._source_revision, self._source_audience_revision, icps, languages)
        last_attempt = self._replenishment_timestamp(state.get("last_attempt_at"))
        # Keep the full backoff on transport errors, interrupted workers,
        # settings changes and independent background prospecting.
        cooldown = TELEGRAM_NATIVE_REPLENISH_COOLDOWN
        if (
            shortage and not prospect_only and state.get("audience_scope") == scope
            and state.get("last_status") in _NATIVE_COMPLETED
        ):
            cooldown = TELEGRAM_NATIVE_SHORTAGE_COOLDOWN
        due = max(
            last_attempt + cooldown,
            self._replenishment_timestamp(state.get("next_attempt_at")),
        )
        hub_allowed = (
            allow_hub_search and manual is None and not prospect_only
            and shortage and bool(surface_gaps) and self._hub_trial_clear(product.id, checked_at)
        )
        # A reserve read has no new Telegram cost, but still consumes the
        # ordinary verification queue's bounded capacity. Do not transfer a
        # second batch if this run already staged linked communities.
        if (
            hub_allowed and state.get("hub_reserve") and state.get("audience_scope") == scope
            and state.get("last_status") in _NATIVE_COMPLETED
            and checked_at - self._replenishment_timestamp(state.get("last_hub_release_at"))
            >= TELEGRAM_NATIVE_SHORTAGE_COOLDOWN
        ):
            if scope != native_audience_scope(self._store, product, icps):
                raise ValueError("AUDIENCE_CHANGED_DURING_ANALYSIS")
            self._registry.apply_reviewed_corrections(product.id)
            if self._hub_trial_clear(product.id, datetime.now(UTC)):
                state, released = release_hubs(
                    self._store, TELEGRAM_NATIVE_REPLENISH_NAMESPACE, self._registry, product.id, state,
                    now=checked_at, languages=languages,
                    restricted=self._publisher_access.restricted_handles(product.id),
                )
                prior = state
                if released:
                    inspection.update(hub_requested=False, hub_released=released)
                    if native_report is not None:
                        native_report["hub_staged"] = released
                    mark("STAGED_UNVERIFIED", "HUB_COMMUNITIES_STAGED", count=released)
                    return []
        # Local release neither occupies a Telegram slot nor stands in for a due text search.
        if (
            manual is None and not prospect_only and shortage and "CHANNEL" in surface_gaps
            and state.get("similar_reserve") and state.get("audience_scope") == scope
            and state.get("last_status") in _NATIVE_COMPLETED
            and checked_at - max(
                self._replenishment_timestamp(state.get("last_similar_attempt_at")),
                self._replenishment_timestamp(state.get("last_similar_release_at")),
            ) >= TELEGRAM_NATIVE_SHORTAGE_COOLDOWN
            and not ab.assigned(self._store, state_key)
        ):
            if scope != native_audience_scope(self._store, product, icps):
                raise ValueError("AUDIENCE_CHANGED_DURING_ANALYSIS")
            self._registry.apply_reviewed_corrections(product.id)
            state, released = release_recommendations(
                self._store, TELEGRAM_NATIVE_REPLENISH_NAMESPACE, self._registry, product.id, state,
                now=checked_at, languages=languages,
                restricted=self._publisher_access.restricted_handles(product.id),
            )
            prior = state
            if released:
                inspection["similar_released"] = released
                if native_report is not None:
                    native_report["similar_staged"] = released
        if checked_at < due:
            mark("DEFERRED_COOLDOWN", "NATIVE_QUERY_ALREADY_ATTEMPTED", due=due)
            return []

        recent_queries: dict[str, str] = {}
        for digest, raw_timestamp in dict(state.get("recent_queries") or {}).items():
            timestamp = self._replenishment_timestamp(raw_timestamp)
            if timedelta(0) <= checked_at - timestamp < TELEGRAM_NATIVE_QUERY_CACHE_TTL:
                recent_queries[str(digest)] = str(raw_timestamp)

        hints = self._relevance_learning.filter_hints(product.id, pending.get("hints") or [])
        if hints:
            # A formerly queued hint can become the name of an already saved peer.
            known = {
                str(value or "").strip().casefold()
                for row in self._registry.list_for_product(product.id)
                for value in (row.get("title"), self._registry.hydrate_metadata(row).get("handle"))
            }
            hints = [hint for hint in hints if usable_hint(hint) and hint.strip().casefold() not in known]
        # Alternate when both ordinary and previously deferred adaptive searches
        # are eligible. A hinted pass is strict unless it may resolve a
        # writable-target deficit with an ordinary topic in the due language.
        pools = [[]]
        if self._adaptive_hints:
            pools = [hints] if hints else []
            if allow_topic_fallback:
                pools.append([])
        elif hints:
            pools = [[], hints] if state.get("last_query_hypothesis") else [hints, []]
        # An adaptive pass may know the language counts but still need more
        # writable targets. Use its measured gap before the hint language.
        # A manually enabled format is a selection, never evidence of a shortage.
        surfaces = manual.allowed if manual is not None else surface_gaps
        surface = preferred_surface(surfaces, state.get("last_query_surface"))
        last_language = state.get("last_query_language")
        equal_need = not language_gap or len({measured[code] for code in languages}) == 1
        if len(surfaces) > 1 and equal_need:
            # Avoid locking each format to a single language when both rotate.
            last_language = state.get(f"last_language_for_{surface}") or last_language
        due_languages = language_order(
            languages,
            measured if (language_gap or (confirmed_count is not None and not surface_gaps)) else None,
            last_language, TELEGRAM_NATIVE_MIN_CONFIRMED_COMMUNITIES,
            previous=state.get("previous_query_language"),
        ) if languages else [None]
        if language_gap and (
            surface_gaps or (
                confirmed_count is None and checked_at - last_attempt >= TELEGRAM_NATIVE_REPLENISH_COOLDOWN
            )
        ):
            # If the missing language has exhausted its terms, another selected
            # language can still yield a target of the missing format.
            due_languages.extend(code for code in languages if code not in due_languages)
        # One of the existing attempts may explore related audiences. Do not
        # consume a pending phrase, the periodic pass or an ordinary language cursor.
        last_similar = self._replenishment_timestamp(state.get("last_similar_attempt_at"))
        similar_ready = checked_at - last_similar >= TELEGRAM_NATIVE_REPLENISH_COOLDOWN
        if (
            hub_allowed and pools
            and state.get("last_query_kind") in {"TOPIC", "RELATED_TOPIC"}
            and not (
                surface == "CHANNEL" and state.get("similar_reserve") and state.get("audience_scope") == scope
            )
            and checked_at - self._replenishment_timestamp(state.get("last_hub_attempt_at"))
            >= TELEGRAM_NATIVE_REPLENISH_COOLDOWN
            and getattr(self._research_connector, "supports_channel_hubs", False) is True
        ):
            self._registry.apply_reviewed_corrections(product.id)
            restricted = self._publisher_access.restricted_handles(product.id)
            if not count_pending(self._registry, product.id, now=checked_at, restricted=restricted) and (
                state.get("audience_scope") != scope or not usable_hub_reserve_count(
                    self._registry, product.id, state, now=checked_at, languages=languages,
                    restricted=restricted,
                )
            ):
                seed = select_hub_seed(
                    self._registry, product.id, now=checked_at,
                    languages=due_languages[:1] if languages and not equal_need else languages,
                    restricted=restricted, recent=recent_queries, previous=state.get("last_hub_seed"),
                )
                if seed:
                    await self._replenish_hubs(
                        product, icps, seed, prior=prior, scope=scope, checked_at=checked_at,
                        last_attempt=last_attempt, recent_queries=recent_queries, mark=mark,
                        inspection=inspection, native_report=native_report,
                    )
                    return []
        if manual_similar and not similar_ready:
            mark(
                "DEFERRED_COOLDOWN", "SIMILAR_CHANNELS_COOLDOWN",
                due=last_similar + TELEGRAM_NATIVE_REPLENISH_COOLDOWN,
            )
            return []
        if manual_similar and state.get("last_query_kind") == "SIMILAR_CHANNELS":
            mark("SKIPPED_NO_CANDIDATES", "SIMILAR_NEEDS_TEXT_SEARCH")
            return []
        if manual_similar or (
            surface == "CHANNEL" and shortage and not prospect_only and pools
            and getattr(self._research_connector, "supports_channel_recommendations", False) is True
            and state.get("last_query_kind") not in {"SIMILAR_CHANNELS", "HUB_POSTS"}
            and similar_ready
        ):
            self._registry.apply_reviewed_corrections(product.id)
            seed = select_seed(
                self._registry, product.id, now=checked_at,
                languages=due_languages[:1] if languages and not equal_need else languages,
                restricted=self._publisher_access.restricted_handles(product.id),
                recent=recent_queries, previous=state.get("last_similar_seed"),
            )
            if seed is not None:
                await self._replenish_similar(
                    product, icps, seed, prior=prior, scope=scope, checked_at=checked_at,
                    last_attempt=last_attempt, recent_queries=recent_queries, mark=mark,
                    inspection=inspection, native_report=native_report, manual=manual,
                )
                return []
            if manual_similar:
                mark("SKIPPED_NO_CANDIDATES", "SIMILAR_NO_ELIGIBLE_SEED")
                return []
        checked_hashes = []
        best = None
        for language, pool in cartesian_product(due_languages, pools):
            plans = self._native_query_plan(product, icps, pool, language=language, surface=surface)
            order = list(plans)
            cursor_key = "last_hinted_query_hash" if pool else "last_base_query_hash"
            if language:
                cursor_key += f"_{language}"
            previous = state.get(cursor_key) or state.get("last_query_hash")
            if previous in plans:
                start = order.index(previous) + 1
                order = order[start:] + order[:start]
            if surface:
                # Stable within the ordinary cursor rotation. Keep the same language,
                # query history, single claim and cooldown across both formats.
                if len(surfaces) == 1:
                    order = [key for key in order if surface_rank(plans[key][0], surface) != 2]
                order.sort(key=lambda key: surface_rank(plans[key][0], surface))
            digest = next((key for key in order if key not in recent_queries), None)
            if digest is not None:
                rank = surface_rank(plans[digest][0], surface) if surface else 0
                if best is None or rank < best[0]:
                    best = rank, language, cursor_key, digest, plans[digest]
                if rank == 0 or (rank == 1 and not equal_need):
                    break
            checked_hashes.extend(order)
        if best is None:
            if checked_hashes:
                earliest = min(self._replenishment_timestamp(recent_queries[key]) for key in checked_hashes)
                mark(
                    "DEFERRED_COOLDOWN", "NATIVE_QUERY_HISTORY",
                    due=earliest + TELEGRAM_NATIVE_QUERY_CACHE_TTL,
                )
            else:
                mark("SKIPPED_NO_CANDIDATES", "NATIVE_QUERY_NOT_PLANNED")
            return []

        _, language, cursor_key, digest, (request, query, hypothesis) = best
        language = language or request.query_language
        if scope != native_audience_scope(self._store, product, icps):
            raise ValueError("AUDIENCE_CHANGED_DURING_ANALYSIS")
        saved = self._store.get("icp_generation", str(self._product_id)) or {}
        self._fit_icp = audience_summary(saved.get("icps") or icps)
        recent_queries[digest] = checked_at.isoformat()
        started = {
            **state,
            "last_attempt_at": checked_at.isoformat(),
            "last_query": query,
            "previous_query_language": state.get("last_query_language"),
            "last_query_language": language,
            "last_query_surface": surface,
            # The preferred format can fall back to a neutral title after
            # deduplication. Only the actual format may justify a web query.
            "last_explicit_surface": (
                surface if manual is None and surface and surface_rank(request, surface) == 0 else None
            ),
            "last_query_kind": "RELATED_TOPIC" if hypothesis else "TOPIC",
            "last_query_hash": digest,
            "last_query_hypothesis": hypothesis,
            cursor_key: digest,
            "recent_queries": recent_queries,
            "last_status": "STARTED",
            "audience_scope": scope,
            "last_candidate_count": 0,
            "source": "TELETHON_NATIVE",
        }
        if manual is not None:
            started.update(conclusive_no_fit=False, pending_candidate_count=0)
        if surface and language:
            started[f"last_language_for_{surface}"] = language
        if not self._reserve_native(state_key, prior, started, checked_at, last_attempt):
            mark("DEFERRED_COOLDOWN", "NATIVE_DAY_CLAIMED")
            return []
        state = dict(started)
        if hypothesis and hypothesis in pending.get("hints", []):
            remaining = [hint for hint in pending["hints"] if hint != hypothesis]
            self._store.compare_and_swap(
                TELEGRAM_NATIVE_HINT_NAMESPACE, state_key, pending, {**pending, "hints": remaining},
            )
        try:
            priority = {"search_surface": surface} if surface else {}
            if prospect_only:
                if manual is not None:
                    def check_current():
                        current = self._store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, state_key)
                        if current != started or scope != native_audience_scope(self._store, product, icps):
                            raise ValueError("STALE_NATIVE_QUERY")

                    priority.update(manual=manual, check_current=check_current)
                candidates = await self.enrich_candidates(
                    request, [], inspection, prospect_only=True, **priority,
                )
            else:
                assessed = await self.enrich_candidates(request, [], inspection, **priority)
                candidates = [
                    c for c in assessed
                    if c.metadata.get("community_fit_pass") is True
                    and c.metadata.get("publisher_target_eligible") is not False
                ]
        except Exception as exc:
            state["last_status"] = "RETRYABLE_FAILED"
            state["last_error_type"] = type(exc).__name__
            if isinstance(exc, TelegramFloodWaitError):
                blocked = record_research_flood_wait(self._store, exc.seconds, now=checked_at)
                state["next_attempt_at"] = blocked.isoformat()
                state["last_error_type"] = "TELEGRAM_FLOOD_WAIT"
                due = max(blocked, checked_at + TELEGRAM_NATIVE_REPLENISH_COOLDOWN) if manual else blocked
                mark("DEFERRED_RATE_LIMIT", "TELEGRAM_FLOOD_WAIT", query=query, due=due)
            else:
                mark(
                    "FAILED_RETRYABLE", state["last_error_type"], query=query,
                    error=state["last_error_type"], due=checked_at + TELEGRAM_NATIVE_REPLENISH_COOLDOWN,
                )
            # A failed Telegram query is not a completed search hypothesis.
            # The reservation still bounds repeated provider calls.
            state["recent_queries"] = {key: value for key, value in recent_queries.items() if key != digest}
            self._store.compare_and_swap(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, state_key, started, state)
            return []

        # Restrict attribution to new, retained candidates from this query.
        visible = candidates if prospect_only else assessed
        new_refs = inspection.get("candidate_refs", [])
        inspection["candidate_refs"] = [
            ref for item in (visible if new_refs else ())
            if (ref := public_candidate_ref(
                self._product_id, item.metadata.get("telegram_entity_id"),
                str(item.metadata.get("handle") or "").lower(), getattr(item, "url", None),
            )) and ref in new_refs
        ]
        if prospect_only:
            state["last_status"] = "STAGED_UNVERIFIED" if candidates else "NO_NEW_COMMUNITIES"
            mark("STAGED_UNVERIFIED" if candidates else "COMPLETED",
                 "NATIVE_LEADS_STAGED" if candidates else "NO_NEW_COMMUNITIES",
                 query=query, count=len(candidates))
        elif not candidates and assessed:
            # Rejected peers are already removed by enrich_candidates. Any surviving
            # lead here still has unresolved fit or lacks publisher access.
            state["last_status"] = "QUALIFICATION_PENDING"
            mark("COMPLETED", "NATIVE_QUALIFICATION_PENDING", query=query, count=len(assessed))
        else:
            state["last_status"] = "FOUND" if candidates else "NO_FIT_MATCH"
            mark("COMPLETED" if candidates else "NO_FIT",
                 "NATIVE_CANDIDATES_FOUND" if candidates else state["last_status"],
                 query=query, count=len(candidates))
        state["last_candidate_count"] = len(candidates)
        state["conclusive_no_fit"] = state["last_status"] == "NO_FIT_MATCH"
        state["pending_candidate_count"] = (
            len(assessed) if state["last_status"] == "QUALIFICATION_PENDING" else 0
        )
        state.pop("last_error_type", None)
        # A delayed worker must never rewind a newer reservation or its history.
        self._store.compare_and_swap(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, state_key, started, state)
        return candidates

    @staticmethod
    def _replenishment_timestamp(value: object) -> datetime:
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return datetime.min.replace(tzinfo=UTC)
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)

    def candidates(self, request: PlatformDiscoveryRequest, hits: list[SearchHit]) -> list[PlatformCandidate]:
        by_community: dict[str, PlatformCandidate] = {}
        for hit in hits:
            invite = self._invite_candidate(request, hit)
            if invite is not None:
                existing = by_community.get(invite.canonical_key)
                if existing is None:
                    by_community[invite.canonical_key] = invite
                else:
                    existing.hits.append(hit)
                continue
            normalized = self._normalize(hit.url, request.kind)
            if normalized is None:
                continue
            _, canonical_url, handle = normalized
            key = f"telegram:{handle.casefold()}:community"
            candidate = by_community.get(key)
            if candidate is None:
                candidate = PlatformCandidate(
                    platform=DistributionPlatform.TELEGRAM,
                    kind=request.kind,
                    canonical_key=key,
                    title=handle,
                    url=canonical_url,
                    metadata={
                        "handle": handle,
                        "surface_kind": "UNKNOWN",
                        "source_type": "UNKNOWN",
                        "discovery_query": request.discovery_query.query,
                        "native_research_status": "NOT_CHECKED",
                        "opportunity_scope": "COMMUNITY",
                        "actionability": "RESEARCH_ONLY",
                    },
                    hits=[],
                )
                by_community[key] = candidate
            candidate.hits.append(hit)
        return list(by_community.values())

    def _saved_metadata(self, candidate) -> dict:
        if self._product_id is None:
            return {}
        handle = str(candidate.metadata.get("handle") or "").lstrip("@").casefold()
        entity = candidate.metadata.get("telegram_entity_id")
        for row in self._registry.list_for_product(self._product_id):
            metadata = self._registry.hydrate_metadata(row)
            saved_entity = metadata.get("telegram_entity_id")
            if entity is not None and saved_entity is not None:
                if str(entity) == str(saved_entity):
                    return metadata
                if handle and handle == str(metadata.get("handle") or "").lstrip("@").casefold():
                    candidate.metadata["previous_telegram_entity_id"] = saved_entity
                continue
            if handle and handle == str(metadata.get("handle") or "").lstrip("@").casefold():
                return metadata
        return {}

    @staticmethod
    def _apply_semantic_decision(metadata, semantic, *, cached=False):
        if semantic.get("status") not in {"CACHED", "EVALUATED"}:
            return
        metadata["semantic_audience_fit"] = {
            key: semantic.get(key)
            for key in (
                "verdict",
                "confidence",
                "rationale",
                "evidence",
                "model",
                "checked_at",
                "prompt_version",
                "audience_segments_evaluated",
            )
        }
        confident = float(semantic.get("confidence") or 0) >= 0.85
        if semantic.get("direct_fit") is True and semantic.get("verdict") == "DIRECT" and confident:
            decision = "CONFIRMED"
            reason = "SEMANTIC_DIRECT_FIT_CACHED" if cached else "SEMANTIC_DIRECT_FIT"
        elif (
            semantic.get("rejected_fit") is True
            and confident
            and semantic.get("verdict") in {"UNRELATED", "ADJACENT"}
        ):
            decision, reason = "REJECTED", "SEMANTIC_" + str(semantic.get("verdict"))
        else:
            decision, reason = "UNKNOWN", "SEMANTIC_" + str(semantic.get("verdict"))
        metadata.update(
            {
                "audience_decision": decision,
                "community_fit_pass": decision == "CONFIRMED",
                "registry_confirmed": decision == "CONFIRMED",
                "community_fit_reason": reason,
                "community_fit_terms": list(semantic.get("evidence") or [])[:4],
            }
        )

    async def _writable_for_research(self, metadata, handle, *, check_target=False, checked_access=None):
        if self._product_id is None:
            return True
        project = self._publisher_access.project_id(self._product_id)
        if project is None:
            metadata.pop("publisher_community_access", None)
            return True
        account = self._publisher_access.restrictions.account_key(project)
        if checked_access is None or checked_access.get("publisher_account_key") != account or not account:
            result = await self._publisher_access.community(self._product_id, handle)
            if result is None:
                return True
            checked_access = {
                **result.public_dict(), "checked_at": datetime.now(UTC).isoformat(),
                "publisher_account_key": account,
            }
        metadata["publisher_community_access"] = checked_access
        status = checked_access["status"]
        if status == "READY" and check_target:
            result = await self._publisher_access.target(
                self._product_id,
                str(metadata.get("action_target_url") or ""),
                str(metadata.get("action_target_mode") or ""),
            )
            if result is None:
                return True
            status = result.status
        if status == "READY":
            metadata["publisher_target_eligible"] = True
            return True
        self._mark_publisher_blocked(metadata, status)
        return False

    @staticmethod
    def _mark_publisher_blocked(metadata, status):
        metadata["publisher_target_eligible"] = False
        # Availability belongs to this publisher, never to the audience-fit verdict.
        metadata.update(
            actionability="RESEARCH_ONLY",
            action_target_url=None,
            action_target_specific=False,
            community_only_reason="PUBLISHER_ACCESS_" + status,
        )
        metadata["surface_capabilities"] = {
            **(metadata.get("surface_capabilities") or {}),
            "comment": "UNAVAILABLE",
            "reply": "UNAVAILABLE",
            "standalone_post": "UNAVAILABLE",
            "publisher_permission_verified": False,
        }

    async def _assess_audience(
        self, metadata, title, handle, *, checked_access=None, allow_join_research=False,
    ):
        if self._fit_product is None or metadata.get("audience_decision") in {"CONFIRMED", "REJECTED"}:
            return
        if not await self._writable_for_research(
            metadata, handle, check_target=True, checked_access=checked_access
        ):
            if not (
                allow_join_research
                and (metadata.get("publisher_community_access") or {}).get("status") == "JOIN_REQUIRED"
                and metadata.get("surface_kind") in {TelegramSurfaceKind.GROUP, TelegramSurfaceKind.CHANNEL}
                and metadata.get("native_research_status") == "VERIFIED"
                and type(metadata.get("telegram_entity_id")) is int
                and metadata["telegram_entity_id"] > 0
                and not explicitly_prohibits_promotion(metadata.get("about"))
            ):
                return
            if metadata.get("surface_kind") == TelegramSurfaceKind.CHANNEL.value:
                target = latest_linked_comment_target(metadata, handle)
                linked = metadata.get("linked_discussion_id")
                access = metadata["publisher_community_access"]
                if not (
                    target and linked == access.get("linked_chat_id")
                    and self._may_research_before_join(
                        handle, f"https://t.me/{handle}", OpportunityKind.CHANNEL, access
                    )
                ):
                    return
                project = self._publisher_access.project_id(self._product_id)
                owner = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project)) or {}
                rules = metadata.get("community_commercial_rules") or {}
                if telegram_review_policy(owner) == "AUTOMATIC" and rules.get("status") != "VERIFIED_ALLOWED":
                    return
                check = await self._publisher_access.target(
                    self._product_id, target, "CHANNEL_COMMENT", require_latest=True
                )
                if check is None or check.status != "JOIN_REQUIRED" or check.linked_chat_id != linked:
                    return
        product = self._fit_product
        scope = self._source_audience_revision
        semantic = await self._semantic_fit.evaluate(
            product=product,
            icp=self._fit_icp,
            handle=handle,
            title=title,
            metadata=metadata,
        )
        if self._product_id != product.id:
            raise ValueError("DISCOVERY_CONTEXT_CHANGED")
        try:
            assert_source_current(self._store, product)
            if scope != audience_revision(self._store, product.id):
                raise ValueError("AUDIENCE_CHANGED_DURING_ASSESSMENT")
        except ValueError:
            metadata.update(
                {
                    "audience_decision": "UNKNOWN",
                    "community_fit_pass": False,
                    "registry_confirmed": False,
                    "community_fit_reason": "ASSESSMENT_CONTEXT_CHANGED",
                }
            )
            return
        self._apply_semantic_decision(metadata, semantic)

    async def enrich_candidates(
        self, request, candidates, inspection=None, *, prospect_only=False, paid_web_results=False,
        search_surface=None, manual=None, check_current=None,
    ):
        if self._product_id is not None:
            self._registry.apply_reviewed_corrections(self._product_id)
        pending, confirmed, blocked = [], [], []
        access_by_handle = {}
        for candidate in candidates:
            saved = self._saved_metadata(candidate)
            if saved.get("audience_decision") == "REJECTED":
                continue
            handle = str(candidate.metadata.get("handle") or saved.get("handle") or "").lstrip("@").casefold()
            if handle and not await self._writable_for_research(candidate.metadata, handle):
                access = candidate.metadata.get("publisher_community_access") or {}
                if not (
                    access.get("status") == "JOIN_REQUIRED"
                    and self._may_research_before_join(handle, candidate.url, candidate.kind, access)
                ):
                    if candidate.metadata.get("native_research_status") == "VERIFIED":
                        self._remember_community(candidate)
                    blocked.append(candidate)
                    continue
            if candidate.metadata.get("publisher_community_access"):
                access_by_handle[handle.casefold()] = candidate.metadata["publisher_community_access"]
            if saved.get("audience_decision") == "CONFIRMED":
                candidate.metadata.update(
                    {
                        key: saved[key]
                        for key in (
                            "audience_decision",
                            "registry_confirmed",
                            "community_fit_pass",
                            "community_fit_reason",
                            "community_fit_terms",
                        )
                        if key in saved
                    }
                )
                confirmed.append(candidate)
            else:
                # Search snippets and old false-positive flags are not decisions.
                candidate.metadata.update(
                    {"registry_confirmed": False, "community_fit_pass": False, "audience_decision": "UNKNOWN"}
                )
                pending.append(candidate)
        # Already inspected native replenishment results do not need a second search.
        native = [c for c in pending if c.metadata.get("native_research_status") == "VERIFIED"]
        unknown = [
            c for c in pending if c not in native and c.metadata.get("access_state") != "JOIN_REQUIRED"
        ]
        invites = [c for c in pending if c.metadata.get("access_state") == "JOIN_REQUIRED"]
        enriched = []
        incomplete = False
        if unknown or (not candidates and not paid_web_results):
            if isinstance(self._research_connector, TelegramResearchConnector):
                saved_peers = [
                    self._registry.hydrate_metadata(row)
                    for row in self._registry.list_for_product(self._product_id)
                ]
                now = datetime.now(UTC)
                settled = [
                    peer for peer in saved_peers
                    if prospect_only or peer.get("audience_decision") in {"CONFIRMED", "REJECTED"}
                    or self._defer_group(peer, now=now)
                ]
                # Settle decisions by peer ID, so a new owner of the handle is
                # still discoverable. Keep account write restrictions in force.
                excluded_handles = {
                    str(m.get("handle") or "").casefold() for m in settled
                    if m.get("telegram_entity_id") is None
                } | self._publisher_access.restricted_handles(self._product_id)
                excluded_ids = {
                    int(m["telegram_entity_id"]) for m in settled if m.get("telegram_entity_id") is not None
                }
                handles = [
                    str(c.metadata.get("handle") or "") for c in unknown
                    if str(c.metadata.get("handle") or "").casefold() not in excluded_handles
                ]
                if paid_web_results:
                    inspected = await self._research_connector.inspect_known(handles)
                    snapshots = [
                        row.snapshot for row in inspected
                        if row.status == "VERIFIED" and row.snapshot
                        and row.snapshot.entity_id not in excluded_ids
                        and row.snapshot.username.casefold() not in excluded_handles
                    ]
                else:
                    if manual is not None:
                        manual.attempted = True
                    window = ab.assigned(self._store, self._product_id)
                    snapshots = await self._research_connector.discover(
                        query=request.topic or request.discovery_query.query,
                        known_handles=handles,
                        excluded_handles=excluded_handles,
                        excluded_entity_ids=excluded_ids,
                        search_surface=search_surface,
                    )
                    if window:
                        ab.require_live(self._store, window)
                        ab.finish_request(self._store, window, "native", datetime.now(UTC))
                incomplete = isinstance(snapshots, PartialTelegramSnapshots)
                inspected_count = len(snapshots)
                if manual is not None:
                    check_current()
                    snapshots = [item for item in snapshots if manual.accepts(item.kind)]
                if inspection is not None and not paid_web_results:
                    # The connector already deduplicates by numeric peer. An unresolved
                    # registry lead can be checked again without counting as a new peer.
                    known = {str(peer.get("telegram_entity_id")) for peer in saved_peers}
                    aliases = {
                        str(peer.get("handle") or "").lstrip("@").casefold()
                        for peer in saved_peers if peer.get("telegram_entity_id") is None
                    }
                    unseen = [
                        item for item in snapshots if str(item.entity_id) not in known
                        and str(item.username or "").casefold() not in aliases
                    ]
                    inspection.update(
                        inspected_count=inspected_count, unseen_count=len(unseen),
                        candidate_refs=[
                            ref for item in unseen if (ref := public_candidate_ref(
                                self._product_id, item.entity_id, str(item.username or "").lower(), item.url,
                            ))
                        ],
                        inspection_partial=incomplete,
                    )
                enriched = self._merge_native_snapshots(request, unknown, snapshots)
            elif not paid_web_results:
                if manual is not None:
                    manual.attempted = True
                if ab.assigned(self._store, self._product_id):
                    raise ValueError("Unverified research connector")
                enriched = await TelegramDiscoveryAdapter.enrich_candidates(self, request, unknown)
                if manual is not None:
                    check_current()
                    enriched = [candidate for candidate in enriched if manual.accepts(candidate.kind)]
            else:
                enriched = unknown
        if prospect_only:
            staged = []
            if manual is not None:
                restricted = self._publisher_access.restricted_handles(self._product_id)
            for candidate in enriched:
                if manual is not None:
                    handle = str(candidate.metadata.get("handle") or "").casefold()
                    peer = candidate.metadata.get("telegram_entity_id")
                    if handle in restricted:
                        manual.rejected["RESTRICTED"] += 1
                        continue
                    if not operator_handle(handle) or not public_candidate_ref(
                        self._product_id, peer, handle, candidate.url,
                    ):
                        manual.rejected["BOT" if handle.endswith("bot") else "INVALID"] += 1
                        continue
                if candidate.metadata.get("native_research_status") != "VERIFIED":
                    if manual is not None:
                        manual.rejected["UNVERIFIED"] += 1
                    continue
                if self._looks_like_bot(candidate):
                    if manual is not None:
                        manual.rejected["BOT"] += 1
                    continue
                if self._saved_metadata(candidate):
                    if manual is not None:
                        manual.rejected["KNOWN"] += 1
                    continue
                candidate.metadata.update(
                    audience_decision="UNKNOWN", community_fit_pass=False, registry_confirmed=False,
                    actionability="RESEARCH_ONLY", action_target_url=None, action_target_specific=False,
                    community_only_reason="AUDIENCE_FIT_UNCONFIRMED",
                )
                self._remember_community(candidate)
                staged.append(candidate)
                if manual is not None:
                    manual.keep(handle)
            if incomplete and not staged:
                raise TelegramResearchUnavailableError("Telegram candidate inspection was incomplete")
            return staged
        inspector = getattr(self._research_connector, "inspect_latest_known", None)
        if confirmed and callable(inspector):
            observations = await inspector([str(c.metadata.get("handle")) for c in confirmed])
            snapshots = [
                item.snapshot for item in observations if item.status == "VERIFIED" and item.snapshot
            ]
            confirmed = self._merge_native_snapshots(request, confirmed, snapshots)
        result = list(blocked)
        for candidate in [*confirmed, *native, *enriched, *invites]:
            if self._looks_like_bot(candidate):
                continue
            metadata = candidate.metadata
            handle = str(metadata.get("handle") or "").casefold()
            if metadata.get("native_research_status") == "VERIFIED" and not self._screen_group(
                metadata, candidate.kind,
            ):
                self._remember_community(candidate)
                result.append(candidate)
                continue
            writable = await self._writable_for_research(
                metadata, handle, checked_access=access_by_handle.get(handle)
            )
            read_before_join = (
                not writable
                and (metadata.get("publisher_community_access") or {}).get("status") == "JOIN_REQUIRED"
                and self._may_research_before_join(
                    handle, candidate.url, candidate.kind, metadata["publisher_community_access"]
                )
            )
            if not writable and not read_before_join:
                if metadata.get("native_research_status") == "VERIFIED":
                    self._remember_community(candidate)
                result.append(candidate)
                continue
            if metadata.get("native_research_status") == "VERIFIED":
                metadata["source_type"] = str(metadata.get("surface_kind") or "UNKNOWN").upper()
                if metadata.get("telegram_entity_id") is not None:
                    candidate.canonical_key = f"telegram:{metadata['telegram_entity_id']}:community"
            saved = self._saved_metadata(candidate)
            if saved.get("audience_decision") == "REJECTED":
                continue
            if saved.get("audience_decision") == "CONFIRMED":
                metadata.update(
                    {
                        "registry_confirmed": True,
                        "community_fit_pass": True,
                        "audience_decision": "CONFIRMED",
                        "community_fit_reason": "REGISTRY_CONFIRMED",
                        "community_fit_terms": list(saved.get("community_fit_terms") or []),
                    }
                )
            else:
                passed, reason, terms = self._community_fit(request, candidate)
                metadata.update(
                    {
                        "community_fit_pass": passed,
                        "community_fit_reason": reason,
                        "community_fit_terms": terms,
                        "audience_decision": "UNKNOWN",
                    }
                )
                await self._assess_audience(
                    metadata, candidate.title, handle,
                    checked_access=metadata.get("publisher_community_access"),
                    allow_join_research=read_before_join,
                )
            metadata["opportunity_scope"] = "COMMUNITY"
            self._remember_community(candidate)
            if metadata.get("audience_decision") != "REJECTED":
                result.append(candidate)
        if incomplete and not result:
            raise TelegramResearchUnavailableError("Telegram candidate inspection was incomplete")
        return result

    def _native_metadata(self, request, snapshot) -> dict:
        metadata = TelegramDiscoveryAdapter._native_metadata(self, request, snapshot)
        metadata.update(
            {
                "opportunity_scope": "COMMUNITY",
                "source_type": snapshot.kind.value,
                "community_registry_key": f"telegram:{snapshot.entity_id}:community",
            }
        )
        target = select_telegram_participation_target(
            snapshot,
            blocked_urls=self._known_bad_targets(),
        )
        metadata.update(target.metadata())
        newest = max(snapshot.recent_context, key=lambda row: row.message_id, default=None)
        newest_text = str(getattr(newest, "text", "") or "")
        promotional = any(pattern.search(newest_text) for pattern in _PROMOTIONAL_PATTERNS)
        metadata["source_post_category"] = "PROMOTIONAL" if promotional else "OTHER"
        metadata["conversation_signals"] = ["PROMOTIONAL_POST"] if promotional else []
        return metadata

    def _community_fit(
        self, request: PlatformDiscoveryRequest, candidate: PlatformCandidate
    ) -> tuple[bool, str, list[str]]:
        metadata = candidate.metadata if isinstance(candidate.metadata, dict) else {}
        query_terms = self._semantic_terms(request.topic or request.discovery_query.query)
        native_text = " ".join(
            [
                str(candidate.title or ""),
                str(metadata.get("about") or ""),
                *[
                    str(item.get("text") or "")
                    for item in list(metadata.get("recent_context") or [])
                    if isinstance(item, dict)
                ],
            ]
        )
        native_overlap = sorted(query_terms & self._semantic_terms(native_text))
        if native_overlap and metadata.get("native_research_status") == "VERIFIED":
            return False, "SEMANTIC_REVIEW_REQUIRED", native_overlap
        source_text = " ".join(
            f"{hit.title} {hit.snippet}"
            for hit in candidate.hits
            if str(hit.metadata.get("evidence_type") or "") != "telegram_native"
        )
        source_overlap = sorted(query_terms & self._semantic_terms(source_text))
        if source_overlap:
            reason = (
                "INVITE_SOURCE_OVERLAP"
                if metadata.get("access_state") == "JOIN_REQUIRED"
                else "SOURCE_BOUND_COMMUNITY_OVERLAP"
            )
            return False, "SEMANTIC_REVIEW_REQUIRED_" + reason, source_overlap
        if metadata.get("native_research_status") == "VERIFIED":
            return False, "VERIFIED_BUT_NO_COMMUNITY_OVERLAP", []
        return False, "UNVERIFIED_COMMUNITY", []

    @staticmethod
    def _looks_like_bot(candidate: PlatformCandidate) -> bool:
        metadata = candidate.metadata if isinstance(candidate.metadata, dict) else {}
        handle = str(metadata.get("handle") or "").casefold()
        if handle.endswith("bot"):
            return True
        return any(
            str(hit.title or "").casefold().startswith("telegram: launch @")
            and "bot" in str(hit.title or "").casefold()
            for hit in candidate.hits
        )

    def _invite_candidate(
        self, request: PlatformDiscoveryRequest, hit: SearchHit
    ) -> PlatformCandidate | None:
        parts = urlsplit(str(hit.url or "").strip())
        if parts.netloc.casefold().removeprefix("www.") not in {"t.me", "telegram.me"}:
            return None
        segments = [unquote(item) for item in parts.path.split("/") if item]
        if not segments:
            return None
        if segments[0].startswith("+"):
            token = segments[0][1:]
        elif segments[0].casefold() == "joinchat" and len(segments) > 1:
            token = segments[1]
        else:
            return None
        token = token.strip()
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()[:20]
        url = f"https://t.me/+{token}"
        return PlatformCandidate(
            platform=DistributionPlatform.TELEGRAM,
            kind=request.kind,
            canonical_key=f"telegram:invite:{digest}:community",
            title=str(hit.title or "Telegram invite community")[:300],
            url=url,
            metadata={
                "invite_token_hash": digest,
                "invite_url": url,
                "access_state": "JOIN_REQUIRED",
                "source_type": "INVITE_COMMUNITY",
                "native_research_status": "INVITE_ONLY",
                "opportunity_scope": "COMMUNITY",
                "actionability": "JOIN_REQUIRED",
                "action_target_url": None,
                "action_target_specific": False,
                "action_target_resolution": "JOIN_REQUIRED",
                "discovery_query": request.discovery_query.query,
            },
            hits=[hit],
        )

    def _remember_community(self, candidate: PlatformCandidate) -> None:
        if self._product_id is None:
            return
        row = self._registry.upsert(
            product_id=self._product_id,
            canonical_key=candidate.canonical_key,
            title=candidate.title,
            url=candidate.url,
            kind=candidate.kind.value,
            metadata={
                **dict(candidate.metadata or {}),
                "product_revision_id": self._source_revision,
                "audience_revision_id": self._source_audience_revision,
            },
        )
        current = self._registry.hydrate_metadata(row)
        if current.get("audience_decision") == "REJECTED":
            candidate.metadata.update(
                audience_decision="REJECTED", community_fit_pass=False, registry_confirmed=False,
                community_fit_reason=current.get("community_fit_reason"),
                action_target_url=None, action_target_specific=False, actionability="RESEARCH_ONLY",
            )

    def _known_bad_targets(self) -> set[str]:
        if self._product_id is None:
            return set()
        project_ids = {
            str(row.get("id"))
            for row in self._store.list_namespace(CUSTOMER_PROJECT_NAMESPACE)
            if not row.get("deleted_at") and str(row.get("product_id") or "") == str(self._product_id)
        }
        return {
            self._normalize_url(str(row.get("url") or ""))
            for row in self._store.list_namespace(CUSTOMER_LIVE_OPPORTUNITY_NAMESPACE)
            if str(row.get("project_id") or "") in project_ids
            and str(row.get("publishability") or "").upper() == "NO_DISCUSSION"
        }

    @staticmethod
    def _semantic_terms(value: str) -> set[str]:
        return {
            word
            for word in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", str(value or "").casefold())
            if len(word) > 3 and not word.isdigit() and word not in _SEMANTIC_UTILITY_TERMS
        }

    @staticmethod
    def _normalize_url(value: str) -> str:
        return str(value or "").strip().rstrip("/").split("?", 1)[0]

    @staticmethod
    def _sort_date(value: object) -> datetime:
        if not isinstance(value, datetime):
            return datetime.min.replace(tzinfo=UTC)
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
