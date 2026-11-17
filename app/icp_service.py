import hashlib
import json
from uuid import UUID, uuid4

from app.icp_agent import PORTRAIT_VERSION, ICPEngine
from app.llm import get_llm_provider
from app.models import ProductProfileStatus
from app.product_revisions import assert_source_current, require_current_result
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import (
    DuplicateClusterView,
    ICPGenerationResponse,
    ICPView,
    ProductProfileView,
)

ICP_NAMESPACE = "icp_generation"
ICP_HISTORY_NAMESPACE = "icp_generation_history"


class InMemoryICPService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()
        self._results: dict[UUID, ICPGenerationResponse] = {}

    async def generate(self, product: ProductProfileView) -> ICPGenerationResponse:
        revision = assert_source_current(self._store, product)
        if product.status != ProductProfileStatus.CONFIRMED:
            raise ValueError("ProductProfile must be CONFIRMED before ICP generation")

        previous = self._store.get(ICP_NAMESPACE, str(product.id))
        engine = ICPEngine(get_llm_provider())
        result = await engine.generate(product.model_dump(mode="json"))
        icps = []
        for index, item in enumerate(result.ranked, start=1):
            candidate = item.candidate
            hypothesis = next(iter(candidate.communication_hypotheses), None)
            # Keep flat communication fields for existing API consumers. Telegram uses
            # the audience-only projection instead of these compatibility fields.
            icps.append(ICPView(
                id=uuid4(),
                product_id=product.id,
                rank=index,
                title=item.candidate.title,
                description=item.candidate.description,
                pain=hypothesis.pain if hypothesis else (product.problem_or_desire or ""),
                desired_outcome=(
                    hypothesis.desired_outcome if hypothesis else (product.value_proposition or "")
                ),
                trigger=hypothesis.trigger if hypothesis else "",
                willingness_to_pay=hypothesis.willingness_to_pay if hypothesis else "",
                alternatives=hypothesis.alternatives if hypothesis else [],
                message_hook=hypothesis.message_hook if hypothesis else (product.value_proposition or ""),
                score=item.total_score,
                score_breakdown=candidate.dimensions,
                score_explanation=item.score_explanation,
                rationale=item.candidate.rationale,
                duplicate_of=item.duplicate_of,
                portrait_version=PORTRAIT_VERSION,
                audience_terms=candidate.audience_terms,
                communication_hypotheses=candidate.communication_hypotheses,
            ))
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
            portrait_version=PORTRAIT_VERSION,
            generation_source=result.generation_source,
        )
        assert_source_current(self._store, product)
        if previous is not None:
            digest = hashlib.sha256(json.dumps(previous, sort_keys=True).encode()).hexdigest()
            self._store.put_if_absent(ICP_HISTORY_NAMESPACE, f"{product.id}:{digest}", previous)
        payload = response.model_dump(mode="json")
        saved = (
            self._store.put_if_absent(ICP_NAMESPACE, str(product.id), payload)
            if previous is None
            else self._store.compare_and_swap(ICP_NAMESPACE, str(product.id), previous, payload)
        )
        if not saved:
            raise ValueError("Audience changed during generation. Retrieve the current result and retry.")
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
            self._store.clear_namespace(ICP_HISTORY_NAMESPACE)


icp_service = InMemoryICPService()
