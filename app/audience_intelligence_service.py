from uuid import UUID, uuid4

from pydantic import ValidationError

from app import customer_live_opportunities as _customer_live_opportunities
from app.audience_revisions import assert_current_selection, require_current_audience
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
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import ICPGenerationResponse, ProductProfileView
from app.search import get_search_provider
from app.telegram_discovery_strategy import (
    MAX_ADAPTIVE_DISCOVERY_ROUNDS,
    TARGET_READY_TELEGRAM_OPPORTUNITIES,
)
from app.telegram_participant_research import telegram_participant_research_service

customer_live_opportunity_service = (
    _customer_live_opportunities.customer_live_opportunity_service
)

AUDIENCE_MAP_NAMESPACE = "audience_distribution_map"
AUDIENCE_OPPORTUNITY_NAMESPACE = "audience_distribution_opportunity"


class InMemoryAudienceIntelligenceService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()

    async def discover(
        self,
        product: ProductProfileView,
        icp_result: ICPGenerationResponse,
        top_icp_count: int = 3,
    ) -> AudienceDistributionMapView:
        """Run discovery only on platforms enabled by the product's active mandate."""
        engine = self._build_engine(get_search_provider())
        return await self._discover_with_engine(
            product,
            icp_result,
            engine=engine,
            top_icp_count=top_icp_count,
            merge_existing=False,
        )

    async def discover_with_hints(
        self,
        product: ProductProfileView,
        icp_result: ICPGenerationResponse,
        *,
        telegram_hints: list[str],
        top_icp_count: int = 3,
        merge_existing: bool = True,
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
        return await self._discover_with_engine(
            product,
            icp_result,
            engine=engine,
            top_icp_count=top_icp_count,
            merge_existing=merge_existing,
        )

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
        top_icp_count: int,
        merge_existing: bool,
    ) -> AudienceDistributionMapView:
        revision = assert_current_selection(self._store, product, icp_result)
        key = str(product.id)
        top_icps = icp_result.prioritized_icps[:top_icp_count]
        if not top_icps:
            raise ValueError("ICP generation must contain at least one segment")
        selected_ids = {item.id for item in top_icps}

        with openai_usage_context("audience_discovery", product.id):
            seeds = await engine.discover(product=product, icps=top_icps)
        assert_current_selection(self._store, product, icp_result)
        discovered = [
            DistributionOpportunityView(
                id=uuid4(),
                product_id=product.id,
                product_revision_id=revision,
                audience_revision_id=icp_result.audience_revision_id,
                **seed.model_dump(),
            )
            for seed in seeds
            if seed.icp_id in selected_ids
        ]
        discovered = await telegram_participant_research_service.enrich(
            discovered,
            top_icps,
        )
        diagnostics = self._diagnostics(engine)

        baseline = self._store.get(AUDIENCE_MAP_NAMESPACE, key)
        opportunities = discovered
        if merge_existing and baseline is not None:
            try:
                existing = AudienceDistributionMapView.model_validate(baseline)
            except ValidationError:
                existing = None
            if (
                existing is not None
                and existing.product_revision_id == revision
                and existing.audience_revision_id == icp_result.audience_revision_id
            ):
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
            audience_revision_id=icp_result.audience_revision_id,
            top_icp_count=len(top_icps),
            opportunity_count=len(opportunities),
            opportunities=opportunities,
            diagnostics=diagnostics,
        )
        assert_current_selection(self._store, product, icp_result)
        payload = response.model_dump(mode="json")
        saved = (
            self._store.put_if_absent(AUDIENCE_MAP_NAMESPACE, key, payload)
            if baseline is None
            else self._store.compare_and_swap(AUDIENCE_MAP_NAMESPACE, key, baseline, payload)
        )
        if not saved:
            raise ValueError("AUDIENCE_MAP_CHANGED_DURING_DISCOVERY")
        for opportunity in opportunities:
            self._persist_opportunity(opportunity)
        assert_current_selection(self._store, product, icp_result)

        # Community-first Telegram discovery keeps one community record and resolves the
        # newest currently usable participation surface inside it. Source-post age is useful
        # context, but is no longer a hard reason to discard an otherwise valid community.
        sync_community_first_live_opportunities(
            product.id,
            list(opportunities),
            store=self._store,
        )
        return response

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
                "community_first": True,
                "dedupe_by_community": True,
                "freshness_is_hard_gate": False,
                "invite_links_retained": True,
            },
        }

    def get(self, product_id: UUID) -> AudienceDistributionMapView:
        payload = self._store.get(AUDIENCE_MAP_NAMESPACE, str(product_id))
        if payload is None:
            raise KeyError(product_id)
        result = AudienceDistributionMapView.model_validate(payload)
        require_current_audience(
            self._store, product_id, result.product_revision_id, result.audience_revision_id,
        )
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

        payload = self._store.get(
            AUDIENCE_OPPORTUNITY_NAMESPACE,
            str(normalized_id),
        )
        if payload is not None:
            opportunity = DistributionOpportunityView.model_validate(payload)
            if opportunity.product_id is not None:
                require_current_audience(
                    self._store, opportunity.product_id, opportunity.product_revision_id,
                    opportunity.audience_revision_id, icp_id=opportunity.icp_id,
                )
                return opportunity
        # Older opportunity rows inherit their source only from the map that contains them.
        for row in self._store.list_namespace(AUDIENCE_MAP_NAMESPACE):
            for item in row.get("opportunities", []):
                if str(item.get("id")) == str(normalized_id):
                    require_current_audience(
                        self._store, row["product_id"], row.get("product_revision_id"),
                        row.get("audience_revision_id"), icp_id=item["icp_id"],
                    )
                    return DistributionOpportunityView.model_validate({
                        **item,
                        "product_id": row["product_id"],
                        "product_revision_id": row.get("product_revision_id"),
                        "audience_revision_id": row.get("audience_revision_id"),
                    })
        if payload is not None:
            # Retain standalone historical records without a source map.
            return DistributionOpportunityView.model_validate(payload)
        raise KeyError(normalized_id)

    def update_opportunity(
        self,
        opportunity: DistributionOpportunityView,
    ) -> DistributionOpportunityView:
        baselines = (
            [self._store.get(AUDIENCE_MAP_NAMESPACE, str(opportunity.product_id))]
            if opportunity.product_id is not None
            else self._store.list_namespace(AUDIENCE_MAP_NAMESPACE)
        )
        for baseline in baselines:
            if baseline is None:
                continue
            try:
                product_map = AudienceDistributionMapView.model_validate(baseline)
            except ValidationError:
                continue
            prior = next((item for item in product_map.opportunities if item.id == opportunity.id), None)
            if prior is None:
                continue
            if (
                opportunity.icp_id != prior.icp_id
                or opportunity.audience_revision_id != product_map.audience_revision_id
            ):
                raise KeyError("AUDIENCE_DEPENDENCY_STALE")
            require_current_audience(
                self._store, product_map.product_id, product_map.product_revision_id,
                product_map.audience_revision_id, icp_id=opportunity.icp_id,
            )
            opportunity = opportunity.model_copy(update={
                "product_id": product_map.product_id,
                "product_revision_id": product_map.product_revision_id,
            })
            updated_map = product_map.model_copy(update={
                "opportunities": [
                    opportunity if item.id == opportunity.id else item
                    for item in product_map.opportunities
                ],
            })
            if not self._store.compare_and_swap(
                AUDIENCE_MAP_NAMESPACE, str(product_map.product_id), baseline,
                updated_map.model_dump(mode="json"),
            ):
                raise KeyError("AUDIENCE_MAP_CHANGED_DURING_UPDATE")
            self._persist_opportunity(opportunity)
            return opportunity
        raise KeyError(opportunity.id)

    def _persist_opportunity(self, opportunity: DistributionOpportunityView) -> None:
        self._store.put(
            AUDIENCE_OPPORTUNITY_NAMESPACE,
            str(opportunity.id),
            opportunity.model_dump(mode="json"),
        )

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(AUDIENCE_MAP_NAMESPACE)
            self._store.clear_namespace(AUDIENCE_OPPORTUNITY_NAMESPACE)


audience_intelligence_service = InMemoryAudienceIntelligenceService()
