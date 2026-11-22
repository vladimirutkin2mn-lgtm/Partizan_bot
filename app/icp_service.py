import hashlib
import json
from uuid import UUID, uuid4

from app.config import get_settings
from app.icp_agent import GENERATOR_PROMPT_VERSION, MAX_OUTPUT_TOKENS, PORTRAIT_VERSION, ICPEngine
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

    async def generate(self, product: ProductProfileView) -> ICPGenerationResponse:
        revision = assert_source_current(self._store, product)
        if product.status != ProductProfileStatus.CONFIRMED:
            raise ValueError("ProductProfile must be CONFIRMED before ICP generation")

        previous = self._store.get(ICP_NAMESPACE, str(product.id))
        engine = ICPEngine(get_llm_provider(max_output_tokens=MAX_OUTPUT_TOKENS, max_retries=0))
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
                generation_source=result.generation_source,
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
            generator_prompt_version=GENERATOR_PROMPT_VERSION,
            audience_expansions=result.audience_expansions,
            expansion_summary=result.expansion_summary,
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
        await self._prepare_voices(product)
        return response

    async def _prepare_voices(self, product):
        if not get_settings().voice_initial_reservation_enabled:
            return
        from app.voice_initial_worker import VoiceInitialGenerationWorker
        from app.voice_profiles import VoiceProfileService, voice_source_readiness_issues

        profiles = VoiceProfileService(self._store)
        for project in self._store.list_namespace("customer_acquisition_projects"):
            if (project.get("deleted_at") or not project.get("understanding_confirmed")
                    or str(project.get("product_id")) != str(product.id)):
                continue
            source = profiles.source_snapshot(product.model_dump(mode="json"), product_id=product.id)
            if voice_source_readiness_issues(source):
                continue
            try:
                job = profiles.reserve_initial(
                    project_id=UUID(str(project["id"])), product_id=product.id,
                    product_data=product.model_dump(mode="json"),
                )
            except ValueError as exc:
                if str(exc) == "VOICE_ALREADY_ACTIVE":
                    continue
                raise
            result = await VoiceInitialGenerationWorker(store=self._store).run_once(expected_job_id=job.id)
            updated = {**project, "voice_initial_job_id": job.id,
                       "voice_initial_status": result["status"]}
            self._store.compare_and_swap(
                "customer_acquisition_projects", str(project["id"]), project, updated,
            )

    def get(self, product_id: UUID) -> ICPGenerationResponse:
        payload = self._store.get(ICP_NAMESPACE, str(product_id))
        if payload is None:
            raise KeyError(product_id)
        result = ICPGenerationResponse.model_validate(payload)
        require_current_result(self._store, product_id, result.product_revision_id)
        return result

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(ICP_NAMESPACE)
            self._store.clear_namespace(ICP_HISTORY_NAMESPACE)


icp_service = InMemoryICPService()
