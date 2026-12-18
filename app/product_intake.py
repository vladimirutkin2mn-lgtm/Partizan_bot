from copy import deepcopy
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from app.llm import get_llm_provider
from app.models import ProductProfileStatus
from app.product_agent import ProductAnalysis, ProductIntakeAgent
from app.product_revisions import (
    carry_forward_product_change,
    invalidate_project_results,
    product_revision,
    record_revision,
)
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import (
    ClarificationAnswerRequest,
    ClarificationQuestionView,
    ProductCreateRequest,
    ProductIntakeResponse,
    ProductProfileView,
)

PRODUCT_INTAKE_NAMESPACE = "product_intake"


@dataclass(slots=True)
class ProductIntakeState:
    product: ProductProfileView
    brief: str
    reference_links: list[str]
    questions: list[ClarificationQuestionView] = field(default_factory=list)
    answers: list[tuple[str, str, str]] = field(default_factory=list)
    answered_fields: set[str] = field(default_factory=set)
    baseline: dict | None = None


class InMemoryProductIntakeService:
    """Product intake service with a local cache backed by RuntimeStateStore.

    The historic class name is intentionally preserved while the migration is staged.
    In memory mode this behaves exactly like the previous service. In database mode,
    cache misses hydrate from durable snapshots so a process restart does not lose the
    confirmed ProductProfile or clarification context.
    """

    def __init__(
        self,
        agent: ProductIntakeAgent,
        store: RuntimeStateStore | None = None,
    ) -> None:
        self._agent = agent
        self._store = store or get_runtime_store()
        self._states: dict[UUID, ProductIntakeState] = {}

    async def create_draft(self, payload: ProductCreateRequest) -> ProductIntakeResponse:
        reference_links = [str(link) for link in payload.reference_links]
        analysis = await self._agent.analyze(
            brief=payload.brief,
            reference_links=reference_links,
        )
        product_id = uuid4()
        questions = self._build_questions(analysis)
        status = ProductProfileStatus.NEEDS_CLARIFICATION if questions else ProductProfileStatus.DRAFT
        product = self._build_profile(
            product_id=product_id,
            brief=payload.brief,
            reference_links=reference_links,
            analysis=analysis,
            status=status,
        )
        state = ProductIntakeState(
            product=product,
            brief=payload.brief,
            reference_links=reference_links,
            questions=questions,
        )
        self._states[product_id] = state
        self._persist_state(state)
        return self._response(state)

    def get_product(self, product_id: UUID) -> ProductProfileView:
        return self._load_state(product_id).product

    def get_state(self, product_id: UUID) -> ProductIntakeState:
        return self._load_state(product_id)

    async def apply_answer(
        self,
        product_id: UUID,
        payload: ClarificationAnswerRequest,
    ) -> ProductIntakeResponse:
        state = deepcopy(self._load_state(product_id))
        question = next(
            (item for item in state.questions if item.id == payload.question_id),
            None,
        )
        if question is None:
            raise KeyError(payload.question_id)

        state.answers.append((question.field_name, question.question, payload.answer))
        state.answered_fields.add(question.field_name)

        analysis = await self._agent.analyze(
            brief=state.brief,
            reference_links=state.reference_links,
            answers=state.answers,
            answered_fields=state.answered_fields,
        )
        state.questions = self._build_questions(analysis)
        status = ProductProfileStatus.NEEDS_CLARIFICATION if state.questions else ProductProfileStatus.DRAFT
        state.product = self._build_profile(
            product_id=product_id,
            brief=state.brief,
            reference_links=state.reference_links,
            analysis=analysis,
            status=status,
        )
        self._persist_state(state)
        return self._response(state)

    async def apply_context_answer(
        self,
        product_id: UUID,
        *,
        field_name: str,
        question: str,
        answer: str,
    ) -> ProductIntakeResponse:
        """Add one progressive founder clarification without requiring a prebuilt form question."""
        state = deepcopy(self._load_state(product_id))
        state.answers.append((field_name, question, answer))
        state.answered_fields.add(field_name)
        analysis = await self._agent.analyze(
            brief=state.brief,
            reference_links=state.reference_links,
            answers=state.answers,
            answered_fields=state.answered_fields,
        )
        state.questions = self._build_questions(analysis)
        status = ProductProfileStatus.NEEDS_CLARIFICATION if state.questions else ProductProfileStatus.DRAFT
        state.product = self._build_profile(
            product_id=product_id,
            brief=state.brief,
            reference_links=state.reference_links,
            analysis=analysis,
            status=status,
        )
        self._persist_state(state)
        return self._response(state)

    def apply_founder_context(
        self,
        product_id: UUID,
        *,
        name: str,
        what_it_does: str,
        likely_customer: str,
        business_model: str | None = None,
        market: str | None = None,
    ) -> ProductIntakeResponse:
        """Apply explicit founder facts without another inference round.

        This is the deterministic fallback for sparse public sources. Once the founder
        supplies the product basics, those facts are authoritative until the review
        screen where they can be edited again.
        """
        state = self._load_state(product_id)
        name_value = name.strip()
        what_value = what_it_does.strip()
        customer_value = likely_customer.strip()
        business_value = (business_model or "").strip()
        market_value = (market or "").strip()

        updates = {
            "name": name_value or state.product.name,
            "description": what_value,
            "problem_or_desire": what_value,
            "value_proposition": what_value,
            "known_audience": [customer_value],
            "customer_hypotheses": [customer_value],
            "status": ProductProfileStatus.DRAFT,
        }
        if business_value:
            updates["business_model"] = business_value
        if market_value:
            updates["market"] = market_value

        state.product = state.product.model_copy(update=updates)
        founder_answers = (
            ("name", "What is the product?", name_value),
            ("problem_or_desire", "What does it help people do?", what_value),
            ("known_audience", "Who is it for?", customer_value),
        )
        state.answers.extend(founder_answers)
        state.answered_fields.update(field_name for field_name, _question, _answer in founder_answers)
        if business_value:
            state.answers.append(("business_model", "How does the product make money?", business_value))
            state.answered_fields.add("business_model")
        if market_value:
            state.answers.append(("market", "What is the primary market?", market_value))
            state.answered_fields.add("market")

        # The next screen is an explicit founder review of Product Understanding.
        # Do not trap the user in another clarification loop after they filled the form.
        state.questions = []
        self._persist_state(state)
        return self._response(state)

    def confirm(self, product_id: UUID) -> ProductIntakeResponse:
        state = self._load_state(product_id)
        if state.questions:
            raise ValueError("Open clarification questions must be answered first")
        state.product = state.product.model_copy(update={"status": ProductProfileStatus.CONFIRMED})
        self._persist_state(state)
        return self._response(state)

    def confirm_preview(
        self,
        product_id: UUID,
        *,
        name: str,
        for_whom: str,
        likely_customer: str,
        likely_first_audiences: list[str] | None = None,
        market: str,
        goal: str,
        budget: float,
    ) -> ProductIntakeResponse:
        """Confirm the founder-reviewed free-scan understanding.

        The founder's explicit confirmation is authoritative for the fields exposed in
        the preview. Any intake clarifications about those fields are therefore resolved
        by the confirmation rather than being carried into the paid/full research path.
        """
        state = self._load_state(product_id)
        audience = [likely_customer.strip()] if likely_customer.strip() else []
        for item in likely_first_audiences or []:
            value = item.strip()
            if value and value not in audience:
                audience.append(value)
        state.product = state.product.model_copy(
            update={
                "name": name.strip() or state.product.name,
                "value_proposition": for_whom.strip() or state.product.value_proposition,
                "known_audience": audience or state.product.known_audience,
                "customer_hypotheses": audience or state.product.customer_hypotheses,
                "market": market.strip() or state.product.market,
                "goal": goal.strip(),
                "budget": float(budget),
                "status": ProductProfileStatus.CONFIRMED,
            }
        )
        state.questions = []
        self._persist_state(state)
        return self._response(state)

    def reset(self) -> None:
        self._states.clear()
        if self._store.ephemeral:
            self._store.clear_namespace(PRODUCT_INTAKE_NAMESPACE)

    def _load_state(self, product_id: UUID) -> ProductIntakeState:
        cached = self._states.get(product_id)
        payload = self._store.get(PRODUCT_INTAKE_NAMESPACE, str(product_id))
        if payload is None:
            raise KeyError(product_id)
        if cached is not None and cached.baseline == payload:
            return cached
        state = ProductIntakeState(
            product=ProductProfileView.model_validate(payload["product"]),
            brief=str(payload["brief"]),
            reference_links=list(payload.get("reference_links", [])),
            questions=[
                ClarificationQuestionView.model_validate(item) for item in payload.get("questions", [])
            ],
            answers=[tuple(item) for item in payload.get("answers", [])],
            answered_fields=set(payload.get("answered_fields", [])),
            baseline=deepcopy(payload),
        )
        self._states[product_id] = state
        return state

    def _persist_state(self, state: ProductIntakeState) -> None:
        # A clarification rebuilds the profile. Keep owner choices out of model inference.
        previous_product = (state.baseline or {}).get("product", {})
        owner_fields = {}
        if preferences := previous_product.get("telegram_search_languages"):
            owner_fields["telegram_search_languages"] = list(preferences)
        bot_url = previous_product.get("telegram_bot_url")
        if bot_url and bot_url in state.product.reference_links:
            owner_fields["telegram_bot_url"] = bot_url
        if owner_fields:
            state.product = state.product.model_copy(update=owner_fields)
        if state.product.status == ProductProfileStatus.CONFIRMED:
            state.product = state.product.model_copy(
                update={
                    "revision_id": product_revision(state.product.model_dump(mode="json")),
                }
            )
        payload = {
            "product": state.product.model_dump(mode="json"),
            "brief": state.brief,
            "reference_links": list(state.reference_links),
            "questions": [item.model_dump(mode="json") for item in state.questions],
            "answers": [list(item) for item in state.answers],
            "answered_fields": sorted(state.answered_fields),
        }
        previous = state.baseline
        carry_forward_product_change(previous, payload)
        if previous is None:
            changed = self._store.put_if_absent(PRODUCT_INTAKE_NAMESPACE, str(state.product.id), payload)
        else:
            changed = self._store.compare_and_swap(
                PRODUCT_INTAKE_NAMESPACE,
                str(state.product.id),
                previous,
                payload,
            )
        if not changed:
            self._states.pop(state.product.id, None)
            raise ValueError("PRODUCT_CHANGED_DURING_ANALYSIS")
        record_revision(self._store, payload["product"])
        invalidate_project_results(
            self._store,
            state.product.id,
            previous.get("product") if previous else None,
            payload["product"],
        )
        state.baseline = deepcopy(payload)
        self._states[state.product.id] = state

    def _build_questions(
        self,
        analysis: ProductAnalysis,
    ) -> list[ClarificationQuestionView]:
        return [
            ClarificationQuestionView(
                id=uuid4(),
                field_name=item.field_name,
                question=item.question,
                rationale=item.rationale,
                priority=item.priority,
            )
            for item in analysis.clarifications
        ]

    def _build_profile(
        self,
        product_id: UUID,
        brief: str,
        reference_links: list[str],
        analysis: ProductAnalysis,
        status: ProductProfileStatus,
    ) -> ProductProfileView:
        return ProductProfileView(
            id=product_id,
            input_brief=brief,
            name=analysis.name or "Product",
            description=analysis.description or brief,
            problem_or_desire=analysis.problem_or_desire,
            value_proposition=analysis.value_proposition,
            usp=analysis.usp,
            use_cases=analysis.use_cases,
            market=analysis.market,
            language=analysis.language,
            price=analysis.price,
            pricing_model=analysis.pricing_model,
            goal=analysis.goal,
            budget=analysis.budget,
            max_cac=analysis.max_cac,
            allowed_channels=analysis.allowed_channels,
            constraints=analysis.constraints,
            known_audience=analysis.known_audience,
            known_competitors=analysis.known_competitors,
            reference_links=reference_links,
            assumptions=analysis.assumptions,
            contradictions=analysis.contradictions,
            product_type=analysis.product_type,
            business_model=analysis.business_model,
            customer_hypotheses=analysis.customer_hypotheses,
            confidence=analysis.confidence,
            missing_information=analysis.missing_information,
            status=status,
        )

    def _response(self, state: ProductIntakeState) -> ProductIntakeResponse:
        if state.product.status == ProductProfileStatus.CONFIRMED:
            next_action = "start_growth"
        elif state.questions:
            next_action = "answer_clarifications"
        else:
            next_action = "confirm"
        return ProductIntakeResponse(
            product=state.product,
            clarifications=state.questions,
            next_action=next_action,
        )


product_intake_service = InMemoryProductIntakeService(ProductIntakeAgent(get_llm_provider()))
