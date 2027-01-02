from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from itertools import zip_longest

from app import telegram_search_ab as ab
from app.audience_intelligence import AudienceIntelligenceEngine
from app.community_first_telegram_adapter import (
    TELEGRAM_NATIVE_MIN_CONFIRMED_COMMUNITIES,
    TELEGRAM_NATIVE_QUERY_CACHE_TTL,
    TELEGRAM_NATIVE_REPLENISH_NAMESPACE,
    CommunityFirstTelegramDiscoveryAdapter,
    native_audience_scope,
)
from app.config import get_settings
from app.discovery_intelligence import annotate_base_intelligence, propagate_surface_corroboration
from app.discovery_relevance_learning import (
    DiscoveryRelevanceLearningService,
    discovery_relevance_learning_service,
)
from app.distribution_types import DistributionPlatform
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.search import OpenAIWebSearchProvider, SearchProvider
from app.telegram_discovery_stage_queue import TelegramDiscoveryStageQueue
from app.telegram_discovery_strategy import ExpandedAudienceIntelligenceEngine
from app.telegram_legacy_registry_bootstrap import stage_legacy_telegram_communities
from app.telegram_linked_community_leads import scan_linked_communities
from app.telegram_paid_discovery_budget import (
    TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE as TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE,
)
from app.telegram_paid_discovery_budget import _PaidTelegramDiscoveryBudgetProvider
from app.telegram_search_languages import search_languages
from app.telegram_search_rotation import localized_requests, saved_language_coverage, surface_rank
from app.telegram_search_surfaces import previous_shortage, registry_gaps
from app.telegram_searxng import SearxngExpansion
from app.telegram_tgstat_catalog import (
    TGSTAT_CATALOG_RUN_NAMESPACE,
    TGStatCatalogExpansion,
    catalog_wait_evidence,
    recent_catalog_miss,
)

GROWTH_MANDATE_NAMESPACE = "growth_mandate"


class CommunityFirstAudienceIntelligenceEngine(ExpandedAudienceIntelligenceEngine):
    """Respect enabled platforms and keep one Telegram opportunity per community."""

    def __init__(
        self,
        provider: SearchProvider,
        max_concurrency: int = 4,
        *,
        telegram_hints: list[str] | tuple[str, ...] | None = None,
        telegram_only: bool = False,
        relevance_learning_service: DiscoveryRelevanceLearningService | None = None,
        store: RuntimeStateStore | None = None,
        catalog_expansion: TGStatCatalogExpansion | None = None,
        searxng: SearxngExpansion | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._telegram_only = telegram_only
        self.native_search_icps = None
        self.telegram_surface_gaps: tuple[str, ...] | None = None
        self._writable_deficit = telegram_only and bool(telegram_hints)
        self._catalog_expansion = catalog_expansion or TGStatCatalogExpansion(
            self._store,
            enabled=bool(getattr(get_settings(), "telegram_catalog_discovery_enabled", False)),
        )
        self._searxng = searxng or SearxngExpansion(
            self._store, enabled=getattr(get_settings(), "telegram_searxng_enabled", False) is True,
        )
        self.last_catalog_status = "NOT_ATTEMPTED"
        self.last_paid_fallback_gate = "NOT_APPLICABLE"
        self._paid_scope = None
        self._paid_query_language: str | None = None
        self.last_telegram_stage_queue: dict | None = None
        # Adaptive hints change the native query plan, not the permission to bypass
        # saved communities and issue new paid web searches.
        self._prefer_registered_telegram = True
        relevance_service = relevance_learning_service or discovery_relevance_learning_service
        super().__init__(
            provider,
            max_concurrency=max_concurrency,
            telegram_hints=telegram_hints,
            telegram_only=False,
            relevance_learning_service=relevance_service,
        )
        self._relevance_learning = relevance_service
        self._all_adapters = [
            CommunityFirstTelegramDiscoveryAdapter(
                adaptive_hints=telegram_hints,
                relevance_learning_service=relevance_service,
                store=self._store,
            )
            if adapter.platform == DistributionPlatform.TELEGRAM
            else adapter
            for adapter in self._adapters
        ]
        self._adapters = list(self._all_adapters)

    def _plan_jobs(self, product, icps):
        jobs = super()._plan_jobs(product, icps)
        if not isinstance(self._provider, _PaidTelegramDiscoveryBudgetProvider):
            return jobs
        other_jobs = []
        telegram_by_icp = {}
        # A single native miss must never unlock paid research in another
        # language. Keep all three angles for the eligible language only.
        languages = search_languages(product)
        attempted_language = None
        native = {}
        if any(job[2].platform == DistributionPlatform.TELEGRAM for job in jobs):
            native = self._store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id)) or {}
            if self._native_no_fit_confirmed(product, self.native_search_icps or icps, state=native):
                attempted_language = native.get("last_query_language")
        for job in jobs:
            icp, adapter, request = job
            if request.platform == DistributionPlatform.TELEGRAM:
                if not languages and (not attempted_language or request.query_language == attempted_language):
                    telegram_by_icp.setdefault(icp.id, []).append(job)
                elif attempted_language in languages and icp.id not in telegram_by_icp:
                    telegram_by_icp[icp.id] = [
                        (icp, adapter, item)
                        for item, _ in localized_requests(product, icp, attempted_language)
                    ]
            else:
                other_jobs.append(job)
        if self._paid_scope:
            surface, expected_hash, language = self._paid_scope
            if (attempted_language != language or native.get("last_query_hash") != expected_hash
                    or native.get("last_explicit_surface") != surface):
                self.last_paid_fallback_gate = "NATIVE_FORMAT_NOT_CONFIRMED"
                return other_jobs
            telegram_by_icp = {
                key: [job for job in group if job[2].query_language == language
                      and job[2].kind == surface and surface_rank(job[2], surface) == 0]
                for key, group in telegram_by_icp.items()
            }
        query_jobs = {}
        for across_icps in zip_longest(*telegram_by_icp.values()):
            for job in across_icps:
                if job is not None:
                    query_jobs.setdefault(job[2].discovery_query.query, job)
        query = self._provider.select_query(list(query_jobs))
        if not query_jobs and self.last_paid_fallback_gate == "NATIVE_NO_FIT_CONFIRMED":
            self.last_paid_fallback_gate = "NO_ELIGIBLE_WEB_QUERY"
        self._paid_query_language = attempted_language if query else None
        return [query_jobs[query], *other_jobs] if query is not None else other_jobs

    async def _enrich_job(self, adapter, request, candidates):
        if (
            isinstance(self._provider, _PaidTelegramDiscoveryBudgetProvider)
            and isinstance(adapter, CommunityFirstTelegramDiscoveryAdapter)
        ):
            return await adapter.enrich_candidates(request, candidates, paid_web_results=True)
        return await super()._enrich_job(adapter, request, candidates)

    async def discover(
        self,
        product,
        icps,
        per_query_limit: int = 5,
        max_opportunities: int = 80,
        *,
        prepare_telegram_groups: Callable[[], Awaitable[set[str]]] | None = None,
    ):
        allowed = self._allowed_platforms(getattr(product, "id", None))
        eligible = [
            adapter
            for adapter in self._all_adapters
            if adapter.platform in allowed
            and (not self._telegram_only or adapter.platform == DistributionPlatform.TELEGRAM)
        ]

        registry_raw = []
        telegram_adapter = next(
            (
                adapter
                for adapter in eligible
                if isinstance(adapter, CommunityFirstTelegramDiscoveryAdapter)
            ),
            None,
        )
        self.last_catalog_status = "NOT_APPLICABLE"
        self.last_paid_fallback_gate = "NOT_APPLICABLE"
        self.last_telegram_stage_queue = None
        self._paid_query_language = None
        self._paid_scope = None
        self.last_legacy_reuse: dict | None = None
        queue = (
            TelegramDiscoveryStageQueue(self._store, product.id)
            if telegram_adapter is not None and getattr(product, "id", None) is not None
            else None
        )
        if queue is not None:
            queue.start()
        catalog_result = {"status": "NOT_APPLICABLE", "staged_count": 0}
        if self._prefer_registered_telegram and telegram_adapter is not None:
            # Historical paid research predated the canonical Telegram registry.
            # Stage only public handles, never legacy scores as native fit.
            legacy_reuse = stage_legacy_telegram_communities(self._store, product.id)
            self.last_legacy_reuse = legacy_reuse
            # Stage references before the observed post can be replaced by a fresh native snapshot.
            linked_handles = self._stage_telegram_links(product.id, queue)
            batch_report = {}
            registered = await telegram_adapter.refresh_registered(
                product, icps, batch_report=batch_report, linked_handles=linked_handles,
            )
            if queue is not None:
                self._record_registry_stage(queue, registered, batch_report)
            confirmed = [
                candidate for candidate in registered
                if candidate.metadata.get("community_fit_pass") is True
                and candidate.metadata.get("group_suitability") in (None, "ELIGIBLE")
                and candidate.metadata.get("native_research_status") == "VERIFIED"
                and candidate.metadata.get("access_state") != "JOIN_REQUIRED"
                and candidate.metadata.get("publisher_target_eligible") is not False
            ]
            confirmed_count = len(confirmed)
            languages = search_languages(product)
            coverage = saved_language_coverage(languages, confirmed) if languages else None
            # A hinted worker pass follows an observed shortfall in writable targets.
            # Verified audience size alone cannot satisfy that request.
            registry_coverage = None if self._writable_deficit else confirmed_count
            # An adaptive pass already knows exactly which targets the current
            # plan can use. On the first pass estimate this from saved evidence.
            gaps = self.telegram_surface_gaps
            if gaps is None:
                gaps = registry_gaps(
                    self._store, product.id, confirmed, languages, telegram_adapter._publisher_access,
                )
            # Rejected or unavailable saved peers can produce zero refreshed candidates.
            # That is still an existing registry, not a first search.
            saved = bool(registered) or bool(gaps and telegram_adapter._registry.list_for_product(product.id))
            new_communities, catalog_result = await self._free_telegram_sources(
                telegram_adapter, product, icps, queue, confirmed_count=registry_coverage,
                staged_legacy=bool(legacy_reuse["staged_research_only"]), linked_count=len(linked_handles),
                language_coverage=coverage, surface_gaps=gaps,
            )
            registry_raw = [
                self._candidate_to_seed(icp, candidate)
                for candidate in [*registered, *new_communities]
                if candidate.metadata.get("group_suitability") in (None, "ELIGIBLE")
                if not candidate.metadata.get("legacy_audience_map_lead")
                or (
                    candidate.metadata.get("native_research_status") == "VERIFIED"
                    and candidate.metadata.get("community_fit_pass") is True
                )
                for icp in icps
            ]
            if (self._writable_deficit or saved or new_communities
                    or catalog_result["staged_count"] or catalog_result.get("linked_count")
                    or catalog_result.get("similar_count") or catalog_result.get("hub_count")
                    or catalog_result.get("hub_reserved") or catalog_result.get("searxng")):
                # Saved communities alone do not prove a writable format is available.
                # Reuse the same daily/monthly budget provider only for a verified deficit.
                self.last_paid_fallback_gate = self._registry_web_gate(
                    product, icps, telegram_adapter, queue, gaps, catalog_result, new_communities,
                )
                if self.last_paid_fallback_gate != "NATIVE_NO_FIT_CONFIRMED":
                    eligible = [
                        adapter
                        for adapter in eligible
                        if adapter.platform != DistributionPlatform.TELEGRAM
                    ]
            elif isinstance(self._provider, OpenAIWebSearchProvider):
                # A native transport failure, FloodWait or skipped/cooldown
                # attempt must never be interpreted as an empty result set.
                # Paid fallback is only a last resort for an actually completed
                # recent native query that returned no qualifying communities.
                native_completed_empty = self._native_no_fit_confirmed(
                    product, self.native_search_icps or icps,
                )
                settings = get_settings()
                if not native_completed_empty:
                    self.last_paid_fallback_gate = "NATIVE_SEARCH_NOT_COMPLETED"
                elif catalog_result["status"] not in {"DISABLED", "NO_CATEGORY", "NO_NEW_COMMUNITIES"}:
                    self.last_paid_fallback_gate = "CATALOG_NOT_EXHAUSTED"
                elif not settings.telegram_paid_discovery_enabled:
                    self.last_paid_fallback_gate = "PAID_SEARCH_DISABLED"
                else:
                    self.last_paid_fallback_gate = "NATIVE_NO_FIT_CONFIRMED"
                if self.last_paid_fallback_gate != "NATIVE_NO_FIT_CONFIRMED":
                    eligible = [
                        adapter
                        for adapter in eligible
                        if adapter.platform != DistributionPlatform.TELEGRAM
                    ]

        if ab.assigned(self._store, getattr(product, "id", None)):
            # Both arms use the same free sources. No paid discovery fallback.
            eligible = []
            self.last_paid_fallback_gate = "PAID_SEARCH_DISABLED"
        self._adapters = eligible
        web_provider = self._provider
        paid_provider = None
        if isinstance(web_provider, OpenAIWebSearchProvider):
            settings = get_settings()
            paid_provider = _PaidTelegramDiscoveryBudgetProvider(
                web_provider,
                self._store,
                getattr(product, "id", ""),
                pilot_project_id=getattr(settings, "telegram_paid_discovery_project_id", None),
                monthly_budget_usd=getattr(
                    settings, "telegram_paid_discovery_monthly_budget_usd", None
                ),
                query_reservation_usd=getattr(
                    settings, "telegram_paid_discovery_query_reservation_usd", None
                ),
            )
            self._provider = paid_provider
        try:
            if self._adapters:
                collection_limit = max(
                    max_opportunities, max_opportunities * max(1, len(self._adapters))
                )
                web_raw = await AudienceIntelligenceEngine.discover(
                    self,
                    product,
                    icps,
                    per_query_limit=per_query_limit,
                    max_opportunities=collection_limit,
                )
            else:
                self._last_attempts = []
                self._last_failures = []
                web_raw = []
        finally:
            self._provider = web_provider
            if queue is not None:
                self._record_paid_stage(queue, paid_provider)
                self.last_telegram_stage_queue = queue.snapshot()

        raw = [
            *registry_raw,
            *(item for item in web_raw if item.platform != DistributionPlatform.TELEGRAM
              or (item.metadata or {}).get("group_suitability") in (None, "ELIGIBLE")),
        ]
        if telegram_adapter is not None and prepare_telegram_groups is not None:
            # A new public group awaiting membership may be absent from raw.
            # Check the qualified registry before planning, then use only the
            # fresh post-join observation for those peers. No new search query.
            joined = await prepare_telegram_groups()
            if joined:
                refreshed = await telegram_adapter.refresh_registered(product, icps, joined_only=joined)
                raw = [
                    item for item in raw
                    if item.platform != DistributionPlatform.TELEGRAM
                    or str((item.metadata or {}).get("handle") or "").casefold() not in joined
                ]
                raw.extend(
                    self._candidate_to_seed(icp, candidate)
                    for candidate in refreshed
                    if candidate.metadata.get("registry_refresh_status") == "VERIFIED"
                    and candidate.metadata.get("group_suitability") == "ELIGIBLE"
                    and candidate.metadata.get("publisher_target_eligible") is True
                    and candidate.metadata.get("community_fit_pass") is True
                    for icp in icps
                )
        if not raw:
            self._last_relevance_rejections = []
            return []
        scored = annotate_base_intelligence(raw)
        accepted, rejected = self._relevance_learning.filter(
            product=product,
            opportunities=scored,
        )
        accepted_keys = {
            (str(item.icp_id), item.platform, str(item.canonical_key)) for item in accepted
        }
        rescued = []
        for item in scored:
            metadata = item.metadata if isinstance(item.metadata, dict) else {}
            key = (str(item.icp_id), item.platform, str(item.canonical_key))
            if (
                item.platform != DistributionPlatform.TELEGRAM
                or metadata.get("community_fit_pass") is not True
                or key in accepted_keys
            ):
                continue
            rejection = next(
                (
                    row
                    for row in rejected
                    if str(row.get("canonical_key") or "") == str(item.canonical_key)
                    and str(row.get("icp_id") or "") in {"", str(item.icp_id)}
                ),
                None,
            )
            reason = str((rejection or {}).get("reason") or "")
            if reason and reason != "INSUFFICIENT_SEMANTIC_EVIDENCE":
                continue
            metadata = dict(metadata)
            metadata["relevance_guard"] = {
                "accepted": True,
                "reason": "COMMUNITY_FIRST_FIT",
                "rescued_from": reason or "UNRECORDED_REJECTION",
            }
            item.metadata = metadata
            rescued.append(item)
            accepted_keys.add(key)

        final_accepted = [*accepted, *rescued]
        final_rejections = self._relevance_learning.learn_final_rejections(
            product=product,
            icps=icps,
            accepted=final_accepted,
            rejections=rejected,
        )
        self._last_relevance_rejections = final_rejections
        propagated = propagate_surface_corroboration(final_accepted)
        collapsed = collapse_telegram_communities(propagated)
        return self._coverage_first_limit(collapsed, max_opportunities)

    @staticmethod
    def _record_registry_stage(
        queue: TelegramDiscoveryStageQueue, registered: list, batch_report: dict,
    ) -> None:
        attempted = [
            item for item in registered
            if item.metadata.get("registry_refresh_attempted") is True
        ]
        statuses = {
            str(item.metadata.get("registry_refresh_status") or "")
            for item in registered
        }
        batch = batch_report.get("registry_batch")
        if batch:
            if batch["retry"]:
                status, reason = "FAILED_RETRYABLE", "NATIVE_PEER_INSPECTION_FAILED"
            else:
                status, reason = "COMPLETED", "PEER_INSPECTION_COMPLETED"
        elif not registered:
            status, reason = "SKIPPED_NO_CANDIDATES", "EMPTY_REGISTRY"
        elif "DEFERRED_FLOOD_WAIT" in statuses:
            status, reason = "DEFERRED_RATE_LIMIT", "TELEGRAM_FLOOD_WAIT"
        elif any(s in statuses for s in ("RETRYABLE_FAILED", "INSPECTION_UNAVAILABLE")):
            status, reason = "FAILED_RETRYABLE", "NATIVE_PEER_INSPECTION_FAILED"
        elif attempted:
            status, reason = "COMPLETED", "PEER_INSPECTION_COMPLETED"
        else:
            status, reason = "SKIPPED_NO_CANDIDATES", "NO_ELIGIBLE_REFRESH_BATCH"
        next_attempt = next(
            (
                str(item.metadata["native_resume_after"])
                for item in registered
                if item.metadata.get("native_resume_after")
            ),
            None,
        )
        queue.mark(
            "registry", status, reason=reason,
            candidate_count=len(registered), next_attempt_at=next_attempt,
            inspection=batch_report,
            source="REGISTRY_NATIVE_REFRESH", gate="PUBLIC_HANDLES_ONLY",
        )

    async def prospect_telegram(self, product, icps):
        """Check free sources for new communities without reprocessing the current map."""
        if not icps or DistributionPlatform.TELEGRAM not in self._allowed_platforms(product.id):
            return
        adapter = next(
            item for item in self._all_adapters if isinstance(item, CommunityFirstTelegramDiscoveryAdapter)
        )
        queue = TelegramDiscoveryStageQueue(self._store, product.id, supplemental=True)
        queue.mark("registry", "SKIPPED_OTHER_SOURCE", reason="PERIODIC_PROSPECTING",
                   source="REGISTRY_NATIVE_REFRESH")
        await self._free_telegram_sources(adapter, product, icps, queue, confirmed_count=None,
                                          prospect_only=True, surface_gaps=self.telegram_surface_gaps or ())
        queue.mark("paid", "NOT_APPLICABLE", reason="PERIODIC_PROSPECTING", source="OPENAI_WEB")
        self.last_telegram_stage_queue = queue.snapshot()

    def _stage_telegram_links(self, product_id, queue) -> tuple[str, ...]:
        # Record this local scan before a network refresh can fail or replace the source post.
        scan = scan_linked_communities(self._store, product_id)
        if queue is not None:
            queue.record_linked_leads(len(scan.handles), diagnostics=scan.diagnostics)
        return scan.handles

    async def _free_telegram_sources(
        self, adapter, product, icps, queue, *, confirmed_count, staged_legacy=False,
        prospect_only=False, linked_count=None, language_coverage=None, surface_gaps=(),
    ):
        if linked_count is None:
            linked_count = len(self._stage_telegram_links(product.id, queue))
        # Favor addresses already collected for the current web context.
        # A stale reserve must not indefinitely block an optional new source.
        web_pending = (
            not prospect_only and not linked_count
            and self._searxng.has_current_reserve(product, surface_gaps=surface_gaps)
        )
        native_report = {}
        if staged_legacy and confirmed_count is not None:
            candidates = []
            if queue is not None:
                queue.mark("native", "SKIPPED_OTHER_SOURCE", reason="LEGACY_REGISTRY_LEADS_STAGED",
                           source="TELETHON_NATIVE")
        else:
            candidates = await adapter.replenish_native(
                product, self.native_search_icps or icps, confirmed_count=confirmed_count,
                queue=queue, prospect_only=prospect_only, language_coverage=language_coverage,
                allow_topic_fallback=self._writable_deficit, surface_gaps=surface_gaps,
                native_report=native_report,
                allow_hub_search=(
                    not linked_count and not web_pending
                ),
            )
        enough = confirmed_count is not None and confirmed_count >= TELEGRAM_NATIVE_MIN_CONFIRMED_COMMUNITIES
        # A native result of the other type must not consume the missing
        # format's chance to use the ordinary free catalog slot.
        remaining = tuple(kind for kind in surface_gaps if not any(c.kind == kind for c in candidates))
        # Read the independent queue for the paid gate only. A manual discovery
        # or an adaptive round cannot consume a web slot or claim a second attempt.
        web = self._searxng.pipeline_status(product, surface_gaps=remaining)
        if native_report.get("hub_staged") or native_report.get("hub_reserved"):
            catalog = {"status": "HUB_COMMUNITIES_STAGED", "staged_count": 0}
        elif native_report.get("similar_staged"):
            catalog = {"status": "SIMILAR_CHANNELS_STAGED", "staged_count": 0}
        elif linked_count:
            catalog = {"status": "LINKED_COMMUNITIES_STAGED", "staged_count": 0}
        elif not remaining and (enough or candidates):
            reason = "NATIVE_LEADS_STAGED" if prospect_only and candidates else "NATIVE_COVERAGE"
            catalog = {"status": reason, "staged_count": 0}
        else:
            options = {"surface_gaps": remaining} if remaining else {}
            if remaining and getattr(self._catalog_expansion, "enabled", False):
                options.update(
                    project_id=adapter._publisher_access.project_id(product.id),
                    audience_scope=native_audience_scope(
                        self._store, product, self.native_search_icps or icps,
                    ),
                )
            catalog = await self._catalog_expansion.replenish(
                product, icps, confirmed_count=confirmed_count, **options,
            )
        self.last_catalog_status = str(catalog["status"])
        if queue is not None:
            self._record_catalog_stage(queue, catalog)
        return candidates, {
            **catalog, "linked_count": linked_count, "similar_count": native_report.get("similar_staged", 0),
            "hub_count": native_report.get("hub_staged", 0),
            "hub_reserved": native_report.get("hub_reserved", 0),
            **({"searxng": web} if web else {}),
        }

    def _record_catalog_stage(
        self, queue: TelegramDiscoveryStageQueue, result: dict
    ) -> None:
        source_status = str(result.get("status") or "NOT_APPLICABLE")
        status = {
            "STAGED_UNVERIFIED": "STAGED_UNVERIFIED",
            "NOT_DUE": "DEFERRED_COOLDOWN",
            "RECENT_CATALOG_NO_NEW_COMMUNITIES": "DEFERRED_COOLDOWN",
            "ALREADY_CLAIMED": "DEFERRED_COOLDOWN",
            "SOURCE_THROTTLED": "DEFERRED_RATE_LIMIT",
            "TGSTAT_HTTP_403": "BLOCKED",
            "TGSTAT_HTTP_429": "DEFERRED_RATE_LIMIT",
            "TGSTAT_HTTP_503": "FAILED_RETRYABLE",
            "RETRYABLE_FAILED": "FAILED_RETRYABLE",
            "FORMAT_UNKNOWN": "FAILED_RETRYABLE",
            "SOURCE_UNAVAILABLE": "FAILED_RETRYABLE",
            "RESPONSE_TOO_LARGE": "FAILED_RETRYABLE",
            "SOURCE_HTTP_ERROR": "FAILED_RETRYABLE",
            "NO_VALID_COMMUNITIES": "FAILED_RETRYABLE",
            "DISABLED": "SKIPPED_DISABLED",
            "NATIVE_COVERAGE": "SKIPPED_SUFFICIENT",
            "NATIVE_LEADS_STAGED": "SKIPPED_OTHER_SOURCE",
            "SIMILAR_CHANNELS_STAGED": "SKIPPED_OTHER_SOURCE",
            "HUB_COMMUNITIES_STAGED": "SKIPPED_OTHER_SOURCE",
            "LINKED_COMMUNITIES_STAGED": "SKIPPED_OTHER_SOURCE",
            "SUFFICIENT_REGISTRY": "SKIPPED_SUFFICIENT",
            "NO_CATEGORY": "SKIPPED_NO_CANDIDATES",
            "NO_NEW_COMMUNITIES": "SKIPPED_NO_CANDIDATES",
        }.get(source_status, "NOT_APPLICABLE")
        source_state = self._store.get(TGSTAT_CATALOG_RUN_NAMESPACE, queue.product_id) or {}
        waiting = status in {"DEFERRED_COOLDOWN", "DEFERRED_RATE_LIMIT", "FAILED_RETRYABLE", "BLOCKED"}
        queue.mark(
            "catalog", status, reason=source_status,
            candidate_count=int(result.get("staged_count") or 0),
            source="TGSTAT_PUBLIC",
            query=(
                f"{source_state.get('category') or ''}:{source_state.get('surface') or ''}"
                if source_state.get("category")
                and (source_status in {"NO_NEW_COMMUNITIES", "RECENT_CATALOG_NO_NEW_COMMUNITIES"}
                     or status in {"STAGED_UNVERIFIED", "DEFERRED_RATE_LIMIT", "FAILED_RETRYABLE", "BLOCKED"})
                else None
            ),
            gate="CATALOG_UNVERIFIED_REQUIRES_NATIVE",
            inspection=(catalog_wait_evidence(source_state, queue.product_id, source_status)
                        if waiting else None),
            next_attempt_at=(
                str(source_state["next_attempt_at"])
                if waiting and source_state.get("next_attempt_at")
                else None
            ),
            error_type=(
                str(source_state.get("error_type"))
                if status == "FAILED_RETRYABLE" and source_state.get("error_type")
                else None
            ),
        )

    def _record_paid_stage(
        self, queue: TelegramDiscoveryStageQueue, paid_provider
    ) -> None:
        result = str(paid_provider.last_paid_status) if paid_provider is not None else "NOT_ATTEMPTED"
        if result == "NOT_ATTEMPTED":
            result = self.last_paid_fallback_gate
        status = {
            "COMPLETED_BILLING_UNKNOWN": "COMPLETED",
            "PROVIDER_FAILED_CHARGE_UNKNOWN": "FAILED_RETRYABLE",
            "DAILY_QUERY_LIMIT": "DEFERRED_COOLDOWN",
            "MONTHLY_BUDGET_EXHAUSTED": "BUDGET_EXHAUSTED",
            "MONTHLY_BUDGET_INSUFFICIENT": "BUDGET_EXHAUSTED",
            "COST_ENVELOPE_NOT_CONFIGURED": "BLOCKED",
            "PAID_SEARCH_DISABLED": "SKIPPED_DISABLED",
            "PAID_PROJECT_NOT_ALLOWED": "BLOCKED",
            "WEB_PROVIDER_UNAVAILABLE": "SKIPPED_DISABLED",
            "ADAPTIVE_FREE_ONLY": "SKIPPED_OTHER_SOURCE",
            "FREE_LEADS_PENDING": "SKIPPED_OTHER_SOURCE",
            "NATIVE_FORMAT_NOT_CONFIRMED": "BLOCKED",
            "SHORTAGE_UNCONFIRMED": "BLOCKED",
            "NO_ELIGIBLE_WEB_QUERY": "BLOCKED",
            "NATIVE_SEARCH_NOT_COMPLETED": "BLOCKED",
            "SEARXNG_NOT_COMPLETED": "BLOCKED",
            "CATALOG_NOT_EXHAUSTED": "BLOCKED",
        }.get(result, "NOT_APPLICABLE")
        paid_day = self._store.get(
            TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE,
            f"{queue.product_id}:{datetime.now(UTC).date().isoformat()}",
        ) or {}
        queue.mark(
            "paid", status, reason=result, source="OPENAI_WEB",
            query=paid_day.get("query") if status in {"COMPLETED", "FAILED_RETRYABLE"} else None,
            gate="OPERATOR_OPT_IN_AND_MONTHLY_ENVELOPE",
            query_language=self._paid_query_language,
        )

    def _registry_web_gate(self, product, icps, adapter, queue, gaps, catalog, candidates) -> str:
        """A saved-registry search cannot spend on hints, cooldowns or estimated shortages alone."""
        if self._writable_deficit:
            return "ADAPTIVE_FREE_ONLY"
        if not gaps:
            return "NOT_APPLICABLE"
        if candidates or any(catalog.get(key) for key in (
            "staged_count", "linked_count", "similar_count", "hub_count", "hub_reserved",
        )):
            return "FREE_LEADS_PENDING"
        web = catalog.get("searxng")
        if web and (web.get("staged_count") or web.get("status") == "FREE_LEADS_PENDING"):
            return "FREE_LEADS_PENDING"
        if getattr(get_settings(), "telegram_paid_discovery_enabled", False) is not True:
            return "PAID_SEARCH_DISABLED"
        if web and web.get("status") not in {"NO_NEW_COMMUNITIES", "NO_PUBLIC_LINKS"}:
            return "SEARXNG_NOT_COMPLETED"
        if not isinstance(self._provider, OpenAIWebSearchProvider):
            return "WEB_PROVIDER_UNAVAILABLE"
        native = self._store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id)) or {}
        surface = native.get("last_explicit_surface")
        language = native.get("last_query_language")
        digest = native.get("last_query_hash")
        observed = next((row for row in queue.snapshot()["stages"] if row["stage"] == "native"), {})
        if (not self._native_no_fit_confirmed(product, self.native_search_icps or icps, state=native)
                or observed.get("status") != "NO_FIT" or observed.get("query") != native.get("last_query")
                or surface not in gaps or not digest or language not in {"ru", "en"}
                or language != observed.get("query_language")):
            return "NATIVE_FORMAT_NOT_CONFIRMED"
        project_id = adapter._publisher_access.project_id(product.id)
        if not previous_shortage(self._store, product.id, project_id, surface):
            return "SHORTAGE_UNCONFIRMED"
        # Catalog and Telegram clocks run independently. Only TGStat may supply
        # a cached duplicate-only page. The native miss must be from this run.
        if catalog["status"] not in {"NO_NEW_COMMUNITIES", "NOT_DUE"} or not recent_catalog_miss(
            self._store, product, icps, project_id=project_id,
            audience_scope=native.get("audience_scope"), surface=surface,
        ):
            return "CATALOG_NOT_EXHAUSTED"
        if catalog["status"] == "NOT_DUE":
            self._record_catalog_stage(queue, {"status": "RECENT_CATALOG_NO_NEW_COMMUNITIES"})
        self._paid_scope = (surface, digest, language)
        return "NATIVE_NO_FIT_CONFIRMED"

    def _native_no_fit_confirmed(self, product, icps, *, state=None) -> bool:
        if state is None:
            state = self._store.get(TELEGRAM_NATIVE_REPLENISH_NAMESPACE, str(product.id)) or {}
        if state.get("last_status") != "NO_FIT_MATCH" or state.get("conclusive_no_fit") is not True:
            return False
        languages = search_languages(product)
        if languages and state.get("last_query_language") not in languages:
            return False
        if state.get("audience_scope") != native_audience_scope(self._store, product, icps):
            return False
        try:
            completed = datetime.fromisoformat(str(state.get("last_attempt_at") or ""))
        except ValueError:
            return False
        completed = (
            completed.replace(tzinfo=UTC)
            if completed.tzinfo is None
            else completed.astimezone(UTC)
        )
        age = datetime.now(UTC) - completed
        return timedelta(0) <= age <= TELEGRAM_NATIVE_QUERY_CACHE_TTL

    def _allowed_platforms(self, product_id: object) -> set[DistributionPlatform]:
        if product_id is None:
            return {adapter.platform for adapter in self._all_adapters}
        payload = self._store.get(GROWTH_MANDATE_NAMESPACE, str(product_id))
        if not isinstance(payload, dict):
            return {adapter.platform for adapter in self._all_adapters}
        if str(payload.get("status") or "ACTIVE").upper() != "ACTIVE":
            return set()
        configured = payload.get("allowed_platforms")
        if configured is None:
            return {adapter.platform for adapter in self._all_adapters}
        result: set[DistributionPlatform] = set()
        for raw in list(configured or []):
            try:
                result.add(DistributionPlatform(str(getattr(raw, "value", raw)).upper()))
            except ValueError:
                continue
        return result


def collapse_telegram_communities(opportunities: list) -> list:
    merged: dict[tuple[str, str], object] = {}
    order: list[tuple[str, str]] = []
    for item in opportunities:
        if item.platform != DistributionPlatform.TELEGRAM:
            key = (str(item.platform), f"{item.icp_id}:{item.canonical_key}")
        else:
            metadata = item.metadata if isinstance(item.metadata, dict) else {}
            entity_id = metadata.get("telegram_entity_id")
            handle = str(metadata.get("handle") or "").casefold()
            invite_hash = str(metadata.get("invite_token_hash") or "")
            identity = (
                f"entity:{entity_id}"
                if entity_id is not None
                else f"handle:{handle}"
                if handle
                else f"invite:{invite_hash}"
                if invite_hash
                else str(item.canonical_key)
            )
            key = (DistributionPlatform.TELEGRAM.value, identity)
        current = merged.get(key)
        if current is None:
            metadata = dict(item.metadata) if isinstance(item.metadata, dict) else {}
            metadata["matched_icp_ids"] = [str(item.icp_id)]
            item.metadata = metadata
            merged[key] = item
            order.append(key)
            continue
        preferred = (
            item
            if (item.relevance_score or 0) > (current.relevance_score or 0)
            else current
        )
        other = current if preferred is item else item
        metadata = dict(preferred.metadata) if isinstance(preferred.metadata, dict) else {}
        ids = list(metadata.get("matched_icp_ids") or [str(preferred.icp_id)])
        matched_icp_values = [
            str(other.icp_id),
            *list(getattr(other, "metadata", {}).get("matched_icp_ids") or []),
        ]
        for value in matched_icp_values:
            if value not in ids:
                ids.append(value)
        metadata["matched_icp_ids"] = ids
        evidence = list(preferred.evidence)
        seen = {_canonical_url(row.get("url")) for row in evidence if isinstance(row, dict)}
        for row in other.evidence:
            url = _canonical_url(row.get("url")) if isinstance(row, dict) else ""
            if url and url in seen:
                continue
            if url:
                seen.add(url)
            evidence.append(row)
        preferred.metadata = metadata
        preferred.evidence = evidence
        merged[key] = preferred
    return [merged[key] for key in order]


def _canonical_url(value: object) -> str:
    return str(value or "").strip().split("?", 1)[0].rstrip("/")
