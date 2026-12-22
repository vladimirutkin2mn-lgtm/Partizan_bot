from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

from app import customer_live_opportunities as _customer_live_opportunities
from app.community_first_audience_engine import (
    CommunityFirstAudienceIntelligenceEngine as AudienceIntelligenceEngine,
)
from app.community_first_live_opportunities import sync_community_first_live_opportunities
from app.community_first_telegram_adapter import COMMUNITY_FIRST_TELEGRAM_QUERY_BUDGET
from app.discovery_persistence_propagation import recompute_persisted_discovery_signals
from app.distribution_schemas import (
    AudienceDistributionMapView,
    DistributionOpportunityView,
)
from app.openai_usage import openai_usage_context
from app.product_revisions import assert_source_current, require_current_result
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import ICPGenerationResponse, ProductProfileView
from app.search import get_search_provider
from app.telegram_discovery_strategy import (
    MAX_ADAPTIVE_DISCOVERY_ROUNDS,
    TARGET_READY_TELEGRAM_OPPORTUNITIES,
)
from app.telegram_opportunity_identity import coalesce_communities
from app.telegram_participant_research import telegram_participant_research_service

customer_live_opportunity_service = (
    _customer_live_opportunities.customer_live_opportunity_service
)

AUDIENCE_MAP_NAMESPACE = "audience_distribution_map"
AUDIENCE_OPPORTUNITY_NAMESPACE = "audience_distribution_opportunity"


class InMemoryAudienceIntelligenceService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()
        self._results: dict[UUID, AudienceDistributionMapView] = {}
        self._opportunities: dict[UUID, DistributionOpportunityView] = {}

    async def discover(
        self,
        product: ProductProfileView,
        icp_result: ICPGenerationResponse,
        top_icp_count: int | None = None,
        *,
        prepare_telegram_groups: Callable[[], Awaitable[set[str]]] | None = None,
    ) -> AudienceDistributionMapView:
        """Run discovery only on platforms enabled by the product's active mandate."""
        engine = self._build_engine(get_search_provider())
        return await self._discover_with_engine(
            product,
            icp_result,
            engine=engine,
            top_icp_count=top_icp_count,
            merge_existing=False,
            prepare_telegram_groups=prepare_telegram_groups,
        )

    async def discover_with_hints(
        self,
        product: ProductProfileView,
        icp_result: ICPGenerationResponse,
        *,
        telegram_hints: list[str],
        top_icp_count: int | None = None,
        merge_existing: bool = True,
        telegram_surface_gaps: tuple[str, ...] | None = None,
        prepare_telegram_groups: Callable[[], Awaitable[set[str]]] | None = None,
    ) -> AudienceDistributionMapView:
        """Run a Telegram-only adaptive pass and merge it into the current map.

        Hints come from observed growth outcomes and prior preflight failures. They alter
        search hypotheses only; they do not bypass publisher preflight, mandate, approval
        or execution controls.
        """
        engine = self._build_engine(
            get_search_provider(),
            telegram_hints=telegram_hints,
            telegram_only=True,
        )
        engine.telegram_surface_gaps = telegram_surface_gaps
        return await self._discover_with_engine(
            product,
            icp_result,
            engine=engine,
            top_icp_count=top_icp_count,
            merge_existing=merge_existing,
            prepare_telegram_groups=prepare_telegram_groups,
        )

    async def prospect_telegram(
        self, product: ProductProfileView, icp_result: ICPGenerationResponse,
        *, telegram_surface_gaps: tuple[str, ...] | None = None,
    ) -> None:
        """Stage new Telegram research leads when a scheduled run has no adaptive search pass."""
        assert_source_current(self._store, product)
        require_current_result(self._store, product.id, getattr(icp_result, "product_revision_id", None))
        engine = self._build_engine(get_search_provider())
        engine.native_search_icps = list(icp_result.icps)
        engine.telegram_surface_gaps = telegram_surface_gaps
        await engine.prospect_telegram(product, icp_result.icps[:3])

    def _build_engine(self, provider, **kwargs):
        try:
            return AudienceIntelligenceEngine(provider, store=self._store, **kwargs)
        except TypeError as exc:
            # A small compatibility seam for tests/custom engines written before the
            # runtime-store dependency was introduced. The production engine accepts store.
            if "unexpected keyword argument 'store'" not in str(exc):
                raise
            return AudienceIntelligenceEngine(provider, **kwargs)

    async def _discover_with_engine(
        self,
        product: ProductProfileView,
        icp_result: ICPGenerationResponse,
        *,
        engine: AudienceIntelligenceEngine,
        top_icp_count: int | None,
        merge_existing: bool,
        prepare_telegram_groups: Callable[[], Awaitable[set[str]]] | None = None,
    ) -> AudienceDistributionMapView:
        revision = assert_source_current(self._store, product)
        require_current_result(self._store, product.id, getattr(icp_result, "product_revision_id", None))
        top_icps = icp_result.icps[:3 if top_icp_count is None else top_icp_count]
        # Wider native query rotation does not expand the paid or cross-platform plan.
        engine.native_search_icps = list(icp_result.icps if top_icp_count is None else top_icps)
        if not top_icps:
            raise ValueError("ICP generation must contain at least one segment")

        # Only the recurring worker supplies a scoped callback for opted-in
        # memberships. Ordinary discovery and background prospecting stay read-only.
        options = {"prepare_telegram_groups": prepare_telegram_groups} if prepare_telegram_groups else {}
        with openai_usage_context("audience_discovery", product.id):
            seeds = await engine.discover(product=product, icps=top_icps, **options)
        discovered = [
            DistributionOpportunityView(id=uuid4(), **seed.model_dump())
            for seed in seeds
        ]
        discovered = await telegram_participant_research_service.enrich(
            discovered,
            top_icps,
        )
        diagnostics = self._diagnostics(engine)

        opportunities = discovered
        if merge_existing:
            existing = self._existing_map(product.id)
            if existing is not None:
                opportunities = self._merge_opportunities(
                    list(existing.opportunities),
                    discovered,
                )
                diagnostics = self._merge_diagnostics(
                    existing.diagnostics,
                    diagnostics,
                    merged_opportunity_count=len(opportunities),
                )

        opportunities = recompute_persisted_discovery_signals(opportunities)

        response = AudienceDistributionMapView(
            product_id=product.id,
            product_revision_id=revision,
            top_icp_count=len(top_icps),
            opportunity_count=len(opportunities),
            opportunities=opportunities,
            diagnostics=diagnostics,
        )
        assert_source_current(self._store, product)
        self._results[product.id] = response
        self._persist_map(response)
        for opportunity in opportunities:
            self._opportunities[opportunity.id] = opportunity
            self._persist_opportunity(opportunity)

        response = self.reconcile_telegram_communities(product.id)
        opportunities = response.opportunities

        # Community-first Telegram discovery keeps one community record and resolves the
        # newest currently usable participation surface inside it. Source-post age is useful
        # context, but is no longer a hard reason to discard an otherwise valid community.
        sync_community_first_live_opportunities(
            product.id,
            list(opportunities),
            store=self._store,
        )
        return response

    def _existing_map(self, product_id: UUID) -> AudienceDistributionMapView | None:
        try:
            return self.get(product_id)
        except KeyError:
            return None

    @staticmethod
    def _opportunity_key(
        opportunity: DistributionOpportunityView,
    ) -> tuple[str, str, str]:
        platform = getattr(opportunity.platform, "value", str(opportunity.platform))
        return (
            str(opportunity.icp_id),
            str(platform),
            str(opportunity.canonical_key),
        )

    def _merge_opportunities(
        self,
        existing: list[DistributionOpportunityView],
        discovered: list[DistributionOpportunityView],
    ) -> list[DistributionOpportunityView]:
        merged = {self._opportunity_key(item): item for item in existing}
        order = [self._opportunity_key(item) for item in existing]

        for incoming in discovered:
            key = self._opportunity_key(incoming)
            current = merged.get(key)
            if current is None:
                merged[key] = incoming
                order.append(key)
                continue

            current_score = current.relevance_score or 0
            incoming_score = incoming.relevance_score or 0
            preferred = incoming if incoming_score >= current_score else current

            evidence = list(current.evidence)
            seen_evidence = {
                (str(item.get("url") or ""), str(item.get("title") or ""))
                for item in evidence
            }
            for item in incoming.evidence:
                evidence_key = (
                    str(item.get("url") or ""),
                    str(item.get("title") or ""),
                )
                if evidence_key in seen_evidence:
                    continue
                seen_evidence.add(evidence_key)
                evidence.append(item)

            metadata = dict(current.metadata)
            if incoming.platform == "TELEGRAM" and "action_target_url" in incoming.metadata:
                # An explicit empty target and an empty native message list
                # supersede prior evidence. Never transfer an old preflight
                # to a replaced post, even when the older score wins.
                for field in (
                    "action_target_mode", "action_target_url", "action_target_specific",
                    "publisher_participation_preflight", "publisher_comment_preflight",
                    "autonomous_join_recoverable", "surface_capabilities", "target_published_at",
                    "recent_context",
                ):
                    metadata.pop(field, None)
            for field, value in incoming.metadata.items():
                if value not in (None, "", [], {}):
                    metadata[field] = value

            merged[key] = preferred.model_copy(
                update={
                    "id": current.id,
                    "metadata": metadata,
                    "evidence": evidence,
                }
            )

        values = [merged[key] for key in order]
        values.sort(
            key=lambda item: (-(item.relevance_score or 0), item.canonical_key)
        )
        return values

    @staticmethod
    def _merge_diagnostics(
        existing: dict,
        current: dict,
        *,
        merged_opportunity_count: int,
    ) -> dict:
        previous_rounds = int(existing.get("adaptive_round_count") or 0)
        return {
            **current,
            "adaptive_round_count": previous_rounds + 1,
            "merged_opportunity_count": merged_opportunity_count,
            "previous_query_count": int(existing.get("query_count") or 0),
        }

    @staticmethod
    def _diagnostics(engine: AudienceIntelligenceEngine) -> dict:
        attempts = engine.last_attempts
        by_platform: dict[str, dict[str, int]] = {}
        for attempt in attempts:
            key = attempt.platform.value
            bucket = by_platform.setdefault(
                key,
                {
                    "queries": 0,
                    "search_hits": 0,
                    "normalized_candidates": 0,
                    "enriched_candidates": 0,
                    "search_errors": 0,
                    "enrichment_errors": 0,
                },
            )
            bucket["queries"] += 1
            bucket["search_hits"] += attempt.search_hit_count
            bucket["normalized_candidates"] += attempt.normalized_candidate_count
            bucket["enriched_candidates"] += attempt.enriched_candidate_count
            if attempt.search_error_type is not None:
                bucket["search_errors"] += 1
            if attempt.enrichment_error_type is not None:
                bucket["enrichment_errors"] += 1

        search_error_types = sorted(
            {
                attempt.search_error_type
                for attempt in attempts
                if attempt.search_error_type is not None
            }
        )
        enrichment_error_types = sorted(
            {
                attempt.enrichment_error_type
                for attempt in attempts
                if attempt.enrichment_error_type is not None
            }
        )
        queue = getattr(engine, "last_telegram_stage_queue", None) or {}
        native_stage = next(
            (stage for stage in queue.get("stages", []) if stage.get("stage") == "native"), {},
        )
        return {
            "query_count": len(attempts),
            "search_hit_count": sum(item.search_hit_count for item in attempts),
            "normalized_candidate_count": sum(
                item.normalized_candidate_count for item in attempts
            ),
            "enriched_candidate_count": sum(
                item.enriched_candidate_count for item in attempts
            ),
            "search_error_count": sum(
                item.search_error_type is not None for item in attempts
            ),
            "enrichment_error_count": sum(
                item.enrichment_error_type is not None for item in attempts
            ),
            "search_error_types": search_error_types,
            "enrichment_error_types": enrichment_error_types,
            "platforms": by_platform,
            "telegram_discovery": {
                "query_budget_per_icp": COMMUNITY_FIRST_TELEGRAM_QUERY_BUDGET,
                "target_ready_opportunities": TARGET_READY_TELEGRAM_OPPORTUNITIES,
                "max_adaptive_rounds": MAX_ADAPTIVE_DISCOVERY_ROUNDS,
                "native_hypothesis_attempted": native_stage.get("hypothesis"),
                "community_first": True,
                "dedupe_by_community": True,
                "freshness_is_hard_gate": False,
                "invite_links_retained": True,
            },
        }

    def get(self, product_id: UUID) -> AudienceDistributionMapView:
        cached = self._results.get(product_id)
        if cached is not None:
            require_current_result(self._store, product_id, cached.product_revision_id)
            return cached
        payload = self._store.get(AUDIENCE_MAP_NAMESPACE, str(product_id))
        if payload is None:
            raise KeyError(product_id)
        result = AudienceDistributionMapView.model_validate(payload)
        require_current_result(self._store, product_id, result.product_revision_id)
        self._results[product_id] = result
        for opportunity in result.opportunities:
            self._opportunities[opportunity.id] = opportunity
        return result

    def find_opportunity(
        self,
        opportunity_id: UUID | str,
    ) -> DistributionOpportunityView:
        try:
            normalized_id = (
                opportunity_id
                if isinstance(opportunity_id, UUID)
                else UUID(str(opportunity_id))
            )
        except (TypeError, ValueError) as exc:
            raise KeyError(opportunity_id) from exc

        cached = self._opportunities.get(normalized_id)
        if cached is not None:
            return cached
        payload = self._store.get(
            AUDIENCE_OPPORTUNITY_NAMESPACE,
            str(normalized_id),
        )
        if payload is None:
            raise KeyError(normalized_id)
        opportunity = DistributionOpportunityView.model_validate(payload)
        self._opportunities[normalized_id] = opportunity
        return opportunity

    def update_opportunity(
        self,
        opportunity: DistributionOpportunityView,
    ) -> DistributionOpportunityView:
        self._opportunities[opportunity.id] = opportunity
        self._persist_opportunity(opportunity)

        updated_map = None
        for product_map in self._all_maps():
            if not any(item.id == opportunity.id for item in product_map.opportunities):
                continue
            opportunities = [
                opportunity if item.id == opportunity.id else item
                for item in product_map.opportunities
            ]
            updated_map = product_map.model_copy(update={"opportunities": opportunities})
            self._results[product_map.product_id] = updated_map
            self._persist_map(updated_map)
            break
        if updated_map is None:
            raise KeyError(opportunity.id)
        return opportunity

    def reconcile_telegram_communities(
        self, product_id: UUID, *, entity_id: int | None = None,
    ) -> AudienceDistributionMapView:
        """Collapse active duplicates with a CAS; retain every old ID for history.

        Never redirect historical action IDs or delete an opportunity snapshot.
        Archive originals before committing the smaller active map. Failed CAS
        attempts may leave harmless historical snapshots but never a stale map.
        """
        for _ in range(3):
            raw = self._store.get(AUDIENCE_MAP_NAMESPACE, str(product_id))
            if raw is None:
                raise KeyError(product_id)
            mapping = AudienceDistributionMapView.model_validate(raw)
            require_current_result(self._store, product_id, mapping.product_revision_id)
            rows, aliases = coalesce_communities(mapping.opportunities, entity_id=entity_id)
            if rows == mapping.opportunities:
                self._results[product_id] = mapping
                for row in mapping.opportunities:
                    self._opportunities[row.id] = row
                return mapping
            for alias in aliases:
                self._store.put_if_absent(
                    AUDIENCE_OPPORTUNITY_NAMESPACE, str(alias.id), alias.model_dump(mode="json"),
                )
            updated = AudienceDistributionMapView.model_validate(mapping.model_copy(update={
                "opportunities": rows, "opportunity_count": len(rows),
            }).model_dump(mode="json"))
            if not self._store.compare_and_swap(
                AUDIENCE_MAP_NAMESPACE, str(product_id), raw, updated.model_dump(mode="json"),
            ):
                continue
            self._results[product_id] = updated
            for row in rows:
                self._opportunities[row.id] = row
                self._persist_opportunity(row)
            return updated
        raise RuntimeError("TELEGRAM_OPPORTUNITY_RECONCILIATION_CONFLICT")

    def _all_maps(self) -> list[AudienceDistributionMapView]:
        maps = dict(self._results)
        for payload in self._store.list_namespace(AUDIENCE_MAP_NAMESPACE):
            product_map = AudienceDistributionMapView.model_validate(payload)
            maps[product_map.product_id] = product_map
        return list(maps.values())

    def _persist_map(self, product_map: AudienceDistributionMapView) -> None:
        self._store.put(
            AUDIENCE_MAP_NAMESPACE,
            str(product_map.product_id),
            product_map.model_dump(mode="json"),
        )

    def _persist_opportunity(self, opportunity: DistributionOpportunityView) -> None:
        self._store.put(
            AUDIENCE_OPPORTUNITY_NAMESPACE,
            str(opportunity.id),
            opportunity.model_dump(mode="json"),
        )

    def reset(self) -> None:
        self._results.clear()
        self._opportunities.clear()
        if self._store.ephemeral:
            self._store.clear_namespace(AUDIENCE_MAP_NAMESPACE)
            self._store.clear_namespace(AUDIENCE_OPPORTUNITY_NAMESPACE)


audience_intelligence_service = InMemoryAudienceIntelligenceService()
