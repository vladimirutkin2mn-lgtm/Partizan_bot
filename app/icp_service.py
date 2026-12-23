import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.audience_privacy import audience_capture_enabled
from app.icp_agent import ICPEngine
from app.llm import get_llm_provider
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
        self._results: dict[UUID, ICPGenerationResponse] = {}

    async def generate(self, product: ProductProfileView) -> ICPGenerationResponse:
        revision = assert_source_current(self._store, product)
        if product.status != ProductProfileStatus.CONFIRMED:
            raise ValueError("ProductProfile must be CONFIRMED before ICP generation")

        engine = ICPEngine(get_llm_provider())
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
        assert_source_current(self._store, product)
        self._store.put(ICP_NAMESPACE, str(product.id), payload)
        self._results[product.id] = response
        return response

    def get(self, product_id: UUID) -> ICPGenerationResponse:
        cached = self._results.get(product_id)
        if cached is not None:
            require_current_result(self._store, product_id, cached.product_revision_id)
            return cached
        payload = self._store.get(ICP_NAMESPACE, str(product_id))
        if payload is None:
            raise KeyError(product_id)
        result = ICPGenerationResponse.model_validate(payload)
        require_current_result(self._store, product_id, result.product_revision_id)
        self._results[product_id] = result
        return result

    def reset(self) -> None:
        self._results.clear()
        if self._store.ephemeral:
            self._store.clear_namespace(ICP_NAMESPACE)


icp_service = InMemoryICPService()
