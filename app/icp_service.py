import logging
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.audience_privacy import audience_capture_enabled
from app.database_advisory_lock import runtime_advisory_lock
from app.icp_agent import ICPEngine
from app.llm import get_llm_provider, local_template_mode
from app.models import ProductProfileStatus
from app.openai_usage import capture_audience_usage
from app.product_revisions import assert_source_current, require_current_result
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import (
    DuplicateClusterView,
    ICPGenerationResponse,
    ICPScoreBreakdownView,
    ICPView,
    ProductProfileView,
)

ICP_NAMESPACE = "icp_generation"


class InMemoryICPService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()

    async def get_or_generate(
        self, product: ProductProfileView, *, preview: bool = False,
    ) -> ICPGenerationResponse:
        """Share work between preview, full research and the scheduled worker."""
        assert_source_current(self._store, product)
        try:
            return self.get(product.id)
        except KeyError:
            pass
        with runtime_advisory_lock(self._store, "icp_generation_inflight", str(product.id)) as acquired:
            if not acquired:
                raise ValueError("AUDIENCE_GENERATION_IN_PROGRESS")
            assert_source_current(self._store, product)
            try:
                return self.get(product.id)
            except KeyError:
                pass
            return await self.generate(product, preview=preview)

    async def generate(
        self, product: ProductProfileView, *, preview: bool = False,
    ) -> ICPGenerationResponse:
        key = str(product.id)
        source = self._store.get("product_intake", key)
        previous = self._store.get(ICP_NAMESPACE, key)
        revision = assert_source_current(self._store, product)
        if product.status != ProductProfileStatus.CONFIRMED:
            raise ValueError("ProductProfile must be CONFIRMED before ICP generation")

        provider = get_llm_provider()
        engine = ICPEngine(provider)
        engine.preview = preview
        revised = bool((source or {}).get("starting_move_legacy_invalidated"))
        if revised and not local_template_mode(provider):
            # A provider outage must not replace an existing product's audience with test data.
            engine.allow_fallback = False
        profile = product.model_dump(mode="json")
        diagnostics = {}
        if audience_capture_enabled(self._store, product.id):
            started = time.perf_counter()
            with capture_audience_usage("icp_generation", product.id) as calls:
                result = await engine.generate(profile, diagnostics=diagnostics)
            diagnostics.update(
                duration_ms=round((time.perf_counter() - started) * 1000),
                created_at=datetime.now(UTC).isoformat(),
                calls=calls,
            )
        else:
            result = await engine.generate(profile)
        icps = [
            ICPView(
                id=uuid4(),
                product_id=product.id,
                rank=index,
                title=item.candidate.title,
                description=item.candidate.description,
                pain=item.candidate.pain,
                desired_outcome=item.candidate.desired_outcome,
                trigger=item.candidate.trigger,
                willingness_to_pay=item.candidate.willingness_to_pay_hypothesis,
                alternatives=item.candidate.alternatives,
                message_hook=item.candidate.message_hook,
                score=item.total_score,
                score_breakdown=ICPScoreBreakdownView(
                    **item.candidate.dimensions.model_dump()
                ),
                score_explanation=item.score_explanation,
                rationale=item.candidate.rationale,
                duplicate_of=item.duplicate_of,
            )
            for index, item in enumerate(result.ranked, start=1)
        ]
        response = ICPGenerationResponse(
            product_id=product.id,
            product_revision_id=revision,
            generated_count=result.generated_count,
            ranked_count=len(icps),
            icps=icps,
            duplicate_clusters=[
                DuplicateClusterView(canonical=canonical, duplicates=duplicates)
                for canonical, duplicates in result.duplicate_clusters.items()
            ],
        )
        payload = response.model_dump(mode="json")
        # Recheck the owner after the provider call. Keep the trace in the
        # same snapshot as the ranking, never in the public response or cache.
        if diagnostics and audience_capture_enabled(self._store, product.id):
            payload["generation_diagnostics"] = diagnostics
        elif preview and provider is not None:
            # Reconstruct the right template if audit is enabled later. No prompt or usage data.
            payload["preview_prompt"] = True
        assert_source_current(self._store, product)
        changes = [(ICP_NAMESPACE, key, previous, payload)]
        if source is not None:
            changes.append(("product_intake", key, source, source))
        if not self._store.replace_snapshots(changes):
            raise ValueError("PRODUCT_CHANGED_DURING_ANALYSIS")
        if revised:
            from app.telegram_fit_reuse import carry_forward_confirmations

            try:
                carry_forward_confirmations(self._store, product.id)
            except Exception:
                # A malformed historical record cannot authorize reuse or invalidate a fresh ranking.
                logging.getLogger(__name__).warning("Skipped Telegram audience confirmation reuse")
        return response

    def get(self, product_id: UUID) -> ICPGenerationResponse:
        payload = self._store.get(ICP_NAMESPACE, str(product_id))
        if payload is None:
            raise KeyError(product_id)
        result = ICPGenerationResponse.model_validate(payload)
        require_current_result(self._store, product_id, result.product_revision_id)
        if result.product_id != product_id or any(item.product_id != product_id for item in result.icps):
            raise KeyError("PRODUCT_DEPENDENCY_STALE")
        return result

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(ICP_NAMESPACE)


icp_service = InMemoryICPService()
