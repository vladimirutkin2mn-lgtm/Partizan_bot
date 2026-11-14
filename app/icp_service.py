from uuid import UUID, uuid4

from app.audience_revisions import ICP_NAMESPACE as ICP_NAMESPACE
from app.icp_agent import ICPEngine
from app.llm import get_llm_provider
from app.models import ProductProfileStatus
from app.product_revisions import assert_source_current, require_current_result
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import (
    DuplicateClusterView,
    ICPGenerationResponse,
    ICPScoreBreakdownView,
    ICPView,
    ProductProfileView,
)


class InMemoryICPService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()

    async def generate(
        self, product: ProductProfileView, *, refresh: bool = False,
    ) -> ICPGenerationResponse:
        revision = assert_source_current(self._store, product)
        if product.status != ProductProfileStatus.CONFIRMED:
            raise ValueError("ProductProfile must be CONFIRMED before ICP generation")
        key = str(product.id)
        baseline = self._store.get(ICP_NAMESPACE, key)
        if not refresh and baseline is not None:
            try:
                return self._current(product.id, baseline)
            except KeyError:
                pass
        audience_revision_id = uuid4()

        engine = ICPEngine(get_llm_provider())
        result = await engine.generate(product.model_dump(mode="json"))
        icps = [
            ICPView(
                id=uuid4(),
                product_id=product.id,
                audience_revision_id=audience_revision_id,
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
            audience_revision_id=audience_revision_id,
            selected_icp_ids=[item.id for item in icps if item.duplicate_of is None][:3],
            selection_reason=(
                "Highest-ranked distinct hypotheses, ordered by the existing weighted score. "
                "See each selected segment's score explanation and rationale."
            ),
            generated_count=result.generated_count,
            ranked_count=len(icps),
            icps=icps,
            duplicate_clusters=[
                DuplicateClusterView(canonical=canonical, duplicates=duplicates)
                for canonical, duplicates in result.duplicate_clusters.items()
            ],
        )
        assert_source_current(self._store, product)
        payload = response.model_dump(mode="json")
        saved = (
            self._store.put_if_absent(ICP_NAMESPACE, key, payload)
            if baseline is None
            else self._store.compare_and_swap(ICP_NAMESPACE, key, baseline, payload)
        )
        assert_source_current(self._store, product)
        if saved:
            return response
        # A concurrent generation already published a selection. Use it only if
        # its inputs are current. Do not replace it with a late result.
        try:
            return self.get(product.id)
        except KeyError as exc:
            raise ValueError("AUDIENCE_CHANGED_DURING_GENERATION") from exc

    def get(self, product_id: UUID) -> ICPGenerationResponse:
        payload = self._store.get(ICP_NAMESPACE, str(product_id))
        if payload is None:
            raise KeyError(product_id)
        return self._current(product_id, payload)

    def _current(self, product_id: UUID, payload: dict) -> ICPGenerationResponse:
        result = ICPGenerationResponse.model_validate(payload)
        if result.product_id != product_id:
            raise KeyError("AUDIENCE_PRODUCT_MISMATCH")
        require_current_result(self._store, product_id, result.product_revision_id)
        return result

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(ICP_NAMESPACE)


icp_service = InMemoryICPService()
