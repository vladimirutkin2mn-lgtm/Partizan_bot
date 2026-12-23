from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.audience_intelligence_service import audience_intelligence_service
from app.audience_privacy import audience_capture_enabled
from app.broad_research import (
    BroadResearchService,
    BroadResearchUnavailableError,
    PreviewResearchUnavailableError,
)
from app.config import get_settings
from app.customer_schemas import (
    CustomerClarificationAnswerRequest,
    CustomerClarificationView,
    CustomerDirectionView,
    CustomerFreeOpportunityView,
    CustomerICPView,
    CustomerOpportunityView,
    CustomerPreviewConfirmationResponse,
    CustomerPreviewConfirmRequest,
    CustomerPreviewRequest,
    CustomerPreviewResponse,
    CustomerProductClarificationView,
    CustomerProductUnderstandingView,
    CustomerProjectView,
    CustomerResearchEvidenceView,
    CustomerResearchResponse,
    MaskedOpportunityView,
)
from app.icp_service import icp_service
from app.models import ProductProfileStatus
from app.openai_usage import capture_audience_usage
from app.preview_progress import PreviewRun, preview_run
from app.product_agent import GAP_RULES
from app.product_intake import product_intake_service
from app.product_revisions import (
    assert_source_current,
    cleared_research_preview,
    require_current_result,
    starting_move_result_current,
)
from app.product_source import (
    ProductSourceContext,
    ProductSourceType,
    description_source_context,
    detect_product_source_type,
    normalize_product_link,
    product_analysis_brief,
    read_public_product_source,
)
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import ClarificationAnswerRequest, ProductCreateRequest
from app.telegram_preview_evidence import restore_cached_reasons
from app.voice_profiles import VoiceProfileService, voice_source_readiness_issues

CUSTOMER_PROJECT_NAMESPACE = "customer_acquisition_projects"
CUSTOMER_TOKEN_HEADER = "X-Partizan-Customer-Token"


class CustomerProjectNotFoundError(KeyError):
    pass


class CustomerProjectAccessError(PermissionError):
    pass


class CustomerPaymentRequiredError(PermissionError):
    pass


class CustomerFunnelService:
    """Public customer funnel with real research before acquisition spend.

    The public start flow reads the product and attempts evidence-backed public-web
    research before any acquisition funding. A full market map is a separate research
    upgrade, or an included benefit after a concrete paid move funds the workspace.
    Execution permissions remain separate from both research and money.
    """

    def __init__(
        self,
        store: RuntimeStateStore | None = None,
        broad_research: BroadResearchService | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._broad_research = broad_research or BroadResearchService(self._store)

    async def create_smart_preview(
        self,
        payload: CustomerPreviewRequest,
    ) -> CustomerPreviewResponse:
        """Understand the founder's product before asking for goal or budget."""
        project_id = uuid4()
        customer_token = secrets.token_urlsafe(32)
        founder_brief = (payload.brief or "").strip()
        product_link = (payload.product_link or "").strip()

        source = (
            await read_public_product_source(product_link)
            if product_link
            else description_source_context(founder_brief)
        )
        reference_links = [source.link] if source.link else []
        intake = await product_intake_service.create_draft(
            ProductCreateRequest(
                brief=product_analysis_brief(source, founder_brief),
                reference_links=reference_links,
            )
        )
        understanding = self._understanding(intake.product)
        clarification = self._preview_clarification(
            intake.product.id,
            intake.clarifications,
            source,
        )
        settings = get_settings()
        legacy_website_url = (
            source.link if source.source_type == ProductSourceType.WEBSITE else None
        )
        project = {
            "id": str(project_id),
            "customer_token_hash": self._hash_token(customer_token),
            "brief": intake.product.description,
            "product_link": source.link,
            "source_type": source.source_type.value,
            "source_label": source.source_label,
            "source_needs_founder_context": source.needs_founder_context,
            "source_clarification_question": source.clarification_question,
            "website_url": legacy_website_url,
            "market": understanding.market,
            "goal": payload.goal or "Get first users",
            "budget_usd": payload.budget_usd or 10,
            "status": "PREVIEW",
            "launch_unlocked": False,
            "research_state": "NOT_STARTED",
            "product_id": str(intake.product.id),
            "stripe_checkout_session_id": None,
            "stripe_customer_id": None,
            "understanding_confirmed": False,
            "created_at": datetime.now(UTC).isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
            "preview": {
                "understanding": understanding.model_dump(mode="json"),
                "product_clarification": (
                    clarification.model_dump(mode="json") if clarification else None
                ),
                "directions": [],
                "free_research_status": "NOT_RUN",
                "free_research_message": "",
                "free_opportunity": None,
            },
        }
        self._store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), project)
        from app.customer_product_sources import record_original_source

        record_original_source(
            self._store, project_id, description=payload.brief,
            product_link=payload.product_link, website_url=payload.website_url,
        )
        return CustomerPreviewResponse(
            project_id=project_id,
            customer_token=customer_token,
            source_type=source.source_type.value,
            source_label=source.source_label,
            product_link=source.link,
            clarification=clarification,
            understanding=understanding,
            launch_price_usd=settings.partizan_launch_price_usd,
            managed_spend_fee_pct=settings.partizan_managed_spend_fee_pct,
        )

    async def answer_product_clarification(
        self,
        project_id: UUID,
        customer_token: str,
        answer: str,
    ) -> CustomerPreviewResponse:
        """Apply one high-value clarification and continue product understanding."""
        project = self._authorized_project(project_id, customer_token)
        preview = project.get("preview") or {}
        clarification_payload = preview.get("product_clarification")
        if not isinstance(clarification_payload, dict):
            raise ValueError("No product clarification is currently required.")
        product_id_raw = project.get("product_id")
        if not product_id_raw:
            raise CustomerProjectNotFoundError("Product analysis is missing")
        product_id = UUID(str(product_id_raw))
        clarification = CustomerProductClarificationView.model_validate(clarification_payload)
        intake = await product_intake_service.apply_context_answer(
            product_id,
            field_name=clarification.field_name,
            question=clarification.question,
            answer=answer.strip(),
        )
        source = self._stored_source_context(project)
        next_clarification = self._preview_clarification(
            product_id,
            intake.clarifications,
            source,
        )
        understanding = self._understanding(intake.product)
        preview["understanding"] = understanding.model_dump(mode="json")
        preview["product_clarification"] = (
            next_clarification.model_dump(mode="json") if next_clarification else None
        )
        project["preview"] = preview
        project["brief"] = intake.product.description
        project["market"] = understanding.market
        self._persist(project)
        settings = get_settings()
        return CustomerPreviewResponse(
            project_id=project_id,
            customer_token=customer_token,
            source_type=project.get("source_type") or ProductSourceType.DESCRIPTION.value,
            source_label=project.get("source_label") or "Product description",
            product_link=project.get("product_link"),
            clarification=next_clarification,
            understanding=understanding,
            launch_price_usd=settings.partizan_launch_price_usd,
            managed_spend_fee_pct=settings.partizan_managed_spend_fee_pct,
        )

    def apply_product_context(
        self,
        project_id: UUID,
        customer_token: str,
        *,
        product: str,
        what_it_does: str,
        likely_customer: str,
        business_model: str | None = None,
        market: str | None = None,
    ) -> CustomerPreviewResponse:
        """Accept the founder's missing product basics and continue to review."""
        project = self._authorized_project(project_id, customer_token)
        preview = project.get("preview") or {}
        if not isinstance(preview.get("product_clarification"), dict):
            raise ValueError("No product clarification is currently required.")
        product_id_raw = project.get("product_id")
        if not product_id_raw:
            raise CustomerProjectNotFoundError("Product analysis is missing")
        product_id = UUID(str(product_id_raw))
        intake = product_intake_service.apply_founder_context(
            product_id,
            name=product,
            what_it_does=what_it_does,
            likely_customer=likely_customer,
            business_model=business_model,
            market=market,
        )
        understanding = self._understanding(intake.product)
        preview["understanding"] = understanding.model_dump(mode="json")
        preview["product_clarification"] = None
        project["preview"] = preview
        project["brief"] = intake.product.description
        project["market"] = understanding.market
        project["source_needs_founder_context"] = False
        project["source_clarification_question"] = None
        self._persist(project)
        settings = get_settings()
        return CustomerPreviewResponse(
            project_id=project_id,
            customer_token=customer_token,
            source_type=project.get("source_type") or ProductSourceType.DESCRIPTION.value,
            source_label=project.get("source_label") or "Product description",
            product_link=project.get("product_link"),
            clarification=None,
            understanding=understanding,
            launch_price_usd=settings.partizan_launch_price_usd,
            managed_spend_fee_pct=settings.partizan_managed_spend_fee_pct,
        )

    async def confirm_preview(
        self,
        project_id: UUID,
        customer_token: str,
        payload: CustomerPreviewConfirmRequest,
    ) -> CustomerPreviewConfirmationResponse:
        """Confirm product understanding, then spend a bounded call on one real opportunity."""
        project = self._authorized_project(project_id, customer_token)
        with preview_run(self._store, project_id) as run:
            return await self._confirm_preview(project_id, project, payload, run)

    async def _confirm_preview(
        self,
        project_id: UUID,
        project: dict,
        payload: CustomerPreviewConfirmRequest,
        run: PreviewRun,
    ) -> CustomerPreviewConfirmationResponse:
        product_id_raw = project.get("product_id")
        if not product_id_raw:
            raise CustomerProjectNotFoundError("Product analysis is missing")
        product_id = UUID(str(product_id_raw))
        intake = product_intake_service.confirm_preview(
            product_id,
            name=payload.product,
            for_whom=payload.for_whom,
            likely_customer=payload.likely_customer,
            likely_first_audiences=payload.likely_first_audiences,
            market=payload.market,
            goal=payload.goal,
            budget=float(payload.budget_usd),
        )
        product = intake.product
        # Confirmation can itself invalidate old project research.
        baseline = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
        if not baseline or baseline.get("deleted_at") or baseline.get("product_id") != str(product_id):
            raise ValueError("PROJECT_CHANGED_DURING_RESEARCH")
        project = dict(baseline)
        research_status, research_message, free_opportunity, web_metrics = await self._preview_search(
            project, product, run,
        )
        revision = assert_source_current(self._store, product)
        direction_payload = CustomerPreviewRequest(
            brief=product.description[:6000],
            product_link=project.get("product_link"),
            market=payload.market,
            goal=payload.goal,
            budget_usd=payload.budget_usd,
        )
        directions = self._directions(direction_payload)
        understanding = CustomerProductUnderstandingView(
            product=payload.product.strip(),
            for_whom=payload.for_whom.strip(),
            likely_customer=payload.likely_customer.strip(),
            likely_first_audiences=payload.likely_first_audiences,
            market=payload.market.strip(),
            product_type=product.product_type,
            business_model=product.business_model,
            language=product.language,
        )
        project["brief"] = product.description
        project["market"] = payload.market.strip()
        project["goal"] = payload.goal.strip()
        project["budget_usd"] = payload.budget_usd
        project["understanding_confirmed"] = True
        project["preview"] = {
            "understanding": understanding.model_dump(mode="json"),
            "channel_count": len(directions),
            "fastest_signal": directions[0].name,
            "directions": [item.model_dump(mode="json") for item in directions],
            "research_product_revision_id": revision,
            **({"web_measurements": web_metrics} if web_metrics else {}),
            "free_research_status": research_status,
            "free_research_message": research_message,
            "free_opportunity": (
                free_opportunity.model_dump(mode="json")
                if free_opportunity is not None
                else None
            ),
        }
        # Reserving the voice job is unpaid and idempotent; an independently
        # budgeted one-shot worker is required before any actual LLM call.
        settings = get_settings()
        if settings.voice_initial_reservation_enabled and not voice_source_readiness_issues(
            product.model_dump(mode="json")
        ):
            try:
                job = VoiceProfileService(self._store).reserve_initial(
                    project_id=project_id, product_id=product_id,
                    product_data=product.model_dump(mode="json"),
                )
                project["voice_initial_status"] = job.status
                project["voice_initial_job_id"] = job.id
            except ValueError as exc:
                project["voice_initial_status"] = "VOICE_UNAVAILABLE"
                project["voice_initial_error_code"] = str(exc)[:100]
        elif settings.voice_initial_reservation_enabled:
            project["voice_initial_status"] = "PRODUCT_UNDERSTANDING_INSUFFICIENT"
        self._persist_preview_research(baseline, project)
        return CustomerPreviewConfirmationResponse(
            project_id=project_id,
            product_id=product_id,
            understanding=understanding,
            directions=directions,
            research_status=research_status,
            research_message=research_message,
            free_opportunity=free_opportunity,
            launch_price_usd=settings.partizan_launch_price_usd,
            managed_spend_fee_pct=settings.partizan_managed_spend_fee_pct,
        )

    async def continue_preview_research(
        self,
        project_id: UUID,
        customer_token: str,
    ) -> CustomerPreviewConfirmationResponse:
        """Retry evidence-backed preview research without requiring acquisition funding."""
        project = self._authorized_project(project_id, customer_token)
        with preview_run(self._store, project_id) as run:
            return await self._continue_preview_research(project_id, project, run)

    async def _continue_preview_research(
        self,
        project_id: UUID,
        project: dict,
        run: PreviewRun,
    ) -> CustomerPreviewConfirmationResponse:
        if project.get("understanding_confirmed") is False:
            raise ValueError(
                "Confirm the product understanding before continuing research."
            )

        product_id_raw = project.get("product_id")
        if product_id_raw:
            product_id = UUID(str(product_id_raw))
            product = product_intake_service.get_product(product_id)
            if project.get("understanding_confirmed") is not True:
                # Projects from the intermediate legacy flow already have a confirmed
                # ProductProfile but predate the project-level confirmation boolean.
                if product.status != ProductProfileStatus.CONFIRMED:
                    raise ValueError(
                        "Confirm the product understanding before continuing research."
                    )
                project["understanding_confirmed"] = True
                project["understanding_confirmed_backfilled_at"] = datetime.now(UTC).isoformat()
                self._persist(project)
        else:
            # The oldest customer projects predate ProductProfile snapshots entirely.
            # They still contain the founder-authored brief that powered the original
            # product analysis. Rehydrate that explicit founder context into the current
            # ProductProfile model instead of pretending the project itself is missing.
            if "understanding_confirmed" in project:
                raise ValueError(
                    "Confirm the product understanding before continuing research."
                )
            legacy_brief = str(project.get("brief") or "").strip()
            if len(legacy_brief) < 20:
                raise ValueError(
                    "Review the product understanding before continuing research."
                )
            preview = project.get("preview") or {}
            stored_understanding = (
                preview.get("understanding")
                if isinstance(preview.get("understanding"), dict)
                else {}
            )

            def legacy_value(key: str, fallback: str = "") -> str:
                value = str(stored_understanding.get(key) or fallback).strip()
                return "" if value.casefold() in {"not determined yet", "unknown"} else value

            product_name = legacy_value("product", legacy_brief.splitlines()[0][:300])
            for_whom = legacy_value("for_whom", legacy_brief)
            likely_customer = legacy_value("likely_customer")
            market = legacy_value("market", str(project.get("market") or ""))
            product_link = str(
                project.get("product_link") or project.get("website_url") or ""
            ).strip()
            intake = await product_intake_service.create_draft(
                ProductCreateRequest(
                    brief=legacy_brief,
                    reference_links=[product_link] if product_link else [],
                )
            )
            confirmed = product_intake_service.confirm_preview(
                intake.product.id,
                name=product_name,
                for_whom=for_whom,
                likely_customer=likely_customer,
                market=market,
                goal=str(project.get("goal") or "Get first users"),
                budget=float(project.get("budget_usd") or 10),
            )
            product_id = confirmed.product.id
            product = confirmed.product
            project["product_id"] = str(product_id)
            project["understanding_confirmed"] = True
            project["understanding_confirmed_backfilled_at"] = datetime.now(UTC).isoformat()
            project["legacy_product_migrated_at"] = datetime.now(UTC).isoformat()
            project["legacy_product_migration_source"] = "FOUNDER_BRIEF"
            preview["understanding"] = self._understanding(product).model_dump(mode="json")
            project["preview"] = preview
            self._persist(project)
        baseline = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
        if not baseline or baseline.get("deleted_at") or baseline.get("product_id") != str(product_id):
            raise ValueError("PROJECT_CHANGED_DURING_RESEARCH")
        project = dict(baseline)
        assert_source_current(self._store, product)
        preview = dict(project.get("preview") or {})
        understanding = CustomerProductUnderstandingView.model_validate(
            preview.get("understanding") or self._understanding(product).model_dump(mode="json")
        )
        directions = [
            CustomerDirectionView.model_validate(item)
            for item in preview.get("directions", [])
            if isinstance(item, dict)
        ]
        if not directions:
            directions = self._directions(
                CustomerPreviewRequest(
                    brief=product.description[:6000],
                    product_link=project.get("product_link"),
                    market=project.get("market") or understanding.market,
                    goal=project.get("goal") or "Get first users",
                    budget_usd=int(project.get("budget_usd") or 10),
                )
            )

        research_status, research_message, free_opportunity, web_metrics = await self._preview_search(
            project, product, run,
        )
        if not self._saved_free_opportunity(project):
            preview.pop("web_measurements", None)
            if web_metrics:
                preview["web_measurements"] = web_metrics
            preview.update(
                research_product_revision_id=assert_source_current(self._store, product),
                free_research_status=research_status, free_research_message=research_message,
                free_opportunity=free_opportunity.model_dump(mode="json") if free_opportunity else None,
            )
            project["preview"] = preview
            self._persist_preview_research(baseline, project)

        settings = get_settings()
        return CustomerPreviewConfirmationResponse(
            project_id=project_id,
            product_id=product_id,
            understanding=understanding,
            directions=directions,
            research_status=research_status,
            research_message=research_message,
            free_opportunity=free_opportunity,
            launch_price_usd=settings.partizan_launch_price_usd,
            managed_spend_fee_pct=settings.partizan_managed_spend_fee_pct,
        )

    def create_preview(
        self, payload: CustomerPreviewRequest, *, submitted_brief: str | None = None
    ) -> CustomerPreviewResponse:
        project_id = uuid4()
        customer_token = secrets.token_urlsafe(32)
        preview_brief = self._preview_brief(payload)
        directions = self._directions(payload)
        scope_estimate = self._scope_estimate(payload)
        understanding = CustomerProductUnderstandingView(
            product=(payload.brief or "Product").strip().splitlines()[0][:300] or "Product",
            for_whom=(payload.brief or self._preview_brief(payload))[:1200],
            likely_customer="Not determined yet",
            likely_first_audiences=[],
            market=(payload.market or "Not determined yet")[:300],
        )
        settings = get_settings()
        project = {
            "id": str(project_id),
            "customer_token_hash": self._hash_token(customer_token),
            "brief": preview_brief,
            "product_link": payload.product_link,
            "source_type": (
                detect_product_source_type(normalize_product_link(payload.product_link)).value
                if payload.product_link
                else ProductSourceType.DESCRIPTION.value
            ),
            "source_label": "Product link" if payload.product_link else "Product description",
            "website_url": str(payload.website_url) if payload.website_url else None,
            "market": payload.market,
            "goal": payload.goal or "Get first users",
            "budget_usd": payload.budget_usd or 10,
            "status": "PREVIEW",
            "launch_unlocked": False,
            "research_state": "NOT_STARTED",
            "product_id": None,
            "stripe_checkout_session_id": None,
            "stripe_customer_id": None,
            "created_at": datetime.now(UTC).isoformat(),
            "updated_at": datetime.now(UTC).isoformat(),
            "preview": {
                "understanding": understanding.model_dump(mode="json"),
                "channel_count": len(directions),
                "opportunity_scope_estimate": scope_estimate,
                "fastest_signal": directions[0].name,
                "directions": [item.model_dump(mode="json") for item in directions],
            },
        }
        self._store.put(CUSTOMER_PROJECT_NAMESPACE, str(project_id), project)
        from app.customer_product_sources import record_original_source

        record_original_source(
            self._store, project_id,
            description=payload.brief if submitted_brief is None else submitted_brief,
            product_link=payload.product_link, website_url=payload.website_url,
        )
        return CustomerPreviewResponse(
            project_id=project_id,
            customer_token=customer_token,
            source_type=project["source_type"],
            source_label=project["source_label"],
            product_link=project.get("product_link"),
            understanding=understanding,
            channel_count=len(directions),
            opportunity_scope_estimate=scope_estimate,
            fastest_signal=directions[0].name,
            directions=directions,
            masked_opportunities=self._masked_opportunities(directions),
            launch_price_usd=settings.partizan_launch_price_usd,
            managed_spend_fee_pct=settings.partizan_managed_spend_fee_pct,
        )

    def get_project(self, project_id: UUID, customer_token: str) -> CustomerProjectView:
        project = self._authorized_project(project_id, customer_token)
        return self._project_view(project)

    def get_project_payload(self, project_id: UUID, customer_token: str) -> dict:
        return self._authorized_project(project_id, customer_token)

    def mark_checkout_pending(self, project_id: UUID, customer_token: str, session_id: str) -> None:
        project = self._authorized_project(project_id, customer_token)
        if project["launch_unlocked"]:
            return
        project["stripe_checkout_session_id"] = session_id
        project["status"] = "CHECKOUT_PENDING"
        self._persist(project)

    def unlock_launch(
        self,
        project_id: UUID,
        *,
        stripe_checkout_session_id: str,
        stripe_customer_id: str | None,
    ) -> bool:
        project = self._load(project_id)
        if project is None:
            return False
        expected_session = project.get("stripe_checkout_session_id")
        if expected_session != stripe_checkout_session_id:
            return False
        project["stripe_checkout_session_id"] = stripe_checkout_session_id
        project["stripe_customer_id"] = stripe_customer_id
        project["launch_unlocked"] = True
        project["status"] = "UNLOCKED"
        project["launch_entitlement_source"] = "ACQUISITION_PLAN"
        project["launch_unlocked_at"] = datetime.now(UTC).isoformat()
        self._persist(project)
        return True

    def unlock_from_growth_balance(
        self,
        project_id: UUID,
        *,
        stripe_customer_id: str | None = None,
    ) -> bool:
        project = self._load(project_id)
        if project is None:
            return False
        if stripe_customer_id:
            project["stripe_customer_id"] = stripe_customer_id
        if not project.get("launch_unlocked"):
            project["launch_unlocked"] = True
            project["launch_entitlement_source"] = "GROWTH_BALANCE"
            project["launch_unlocked_at"] = datetime.now(UTC).isoformat()
            if project.get("status") in {"PREVIEW", "CHECKOUT_PENDING"}:
                project["status"] = "UNLOCKED"
        self._persist(project)
        return True

    def current_research_clarifications(
        self,
        project_id: UUID,
        customer_token: str,
    ) -> list[CustomerClarificationView]:
        project = self._authorized_project(project_id, customer_token)
        if str(project.get("research_state") or "") != "NEEDS_INPUT":
            return []
        product_id_raw = project.get("product_id")
        if not product_id_raw:
            return []
        try:
            state = product_intake_service.get_state(UUID(str(product_id_raw)))
        except (KeyError, TypeError, ValueError):
            return []

        canonical_rules = {rule.field_name: rule for rule in GAP_RULES}
        result: list[CustomerClarificationView] = []
        for item in state.questions:
            rule = canonical_rules.get(str(item.field_name))
            result.append(
                CustomerClarificationView(
                    question_id=item.id,
                    question=rule.question if rule is not None else item.question,
                    rationale=rule.rationale if rule is not None else item.rationale,
                )
            )
        return result

    async def repair_stale_research(
        self,
        project_id: UUID,
    ) -> CustomerResearchResponse:
        """Resume a paid project stranded after its final clarification was accepted.

        This is an internal maintenance path, not a customer authorization shortcut.
        It only resumes projects that are already launch-entitled, still marked
        NEEDS_INPUT, have a confirmed ProductProfile, and have no unanswered product
        questions left.
        """
        project = self._load(project_id)
        if project is None:
            raise CustomerProjectNotFoundError(project_id)
        self._require_launch_entitlement(project)
        if project.get("research_state") == "READY":
            return self._cached_research(project)
        if project.get("research_state") != "NEEDS_INPUT":
            raise ValueError("Project is not stranded in NEEDS_INPUT")

        product_id_raw = project.get("product_id")
        if not product_id_raw:
            raise CustomerProjectNotFoundError("Deep research product is missing")
        product_id = UUID(str(product_id_raw))
        state = product_intake_service.get_state(product_id)
        if state.questions:
            raise ValueError("Project still has unanswered research clarifications")
        if state.product.status != ProductProfileStatus.CONFIRMED:
            raise ValueError("Product must already be confirmed before stale research repair")

        return await self._finish_research(project, product_id)

    async def start_deep_research(
        self,
        project_id: UUID,
        customer_token: str,
    ) -> CustomerResearchResponse:
        project = self._authorized_project(project_id, customer_token)
        self._require_launch_entitlement(project)
        if project.get("understanding_confirmed") is False:
            raise ValueError("Review and save the product card before starting research.")
        if project.get("research_state") == "READY":
            return self._cached_research(project)

        product_id_raw = project.get("product_id")
        if product_id_raw:
            product_id = UUID(str(product_id_raw))
            try:
                state = product_intake_service.get_state(product_id)
            except KeyError:
                project["product_id"] = None
                project["research_state"] = "NOT_STARTED"
                self._persist(project)
            else:
                if state.questions:
                    return self._needs_input(project, state.product.id, state.questions)
                return await self._finish_research(project, state.product.id)

        product_link = str(project.get("product_link") or project.get("website_url") or "").strip()
        enriched_brief_parts = [
            project["brief"],
            f"Market: {project['market']}",
            f"Test budget: ${project['budget_usd']}",
            f"Business goal: {project['goal']}",
        ]
        if product_link:
            enriched_brief_parts.append(f"Product link: {product_link}")
        enriched_brief = "\n\n".join(enriched_brief_parts)
        intake = await product_intake_service.create_draft(
            ProductCreateRequest(
                brief=enriched_brief,
                reference_links=[product_link] if product_link else [],
            )
        )
        project["product_id"] = str(intake.product.id)
        if intake.clarifications:
            project["research_state"] = "NEEDS_INPUT"
            self._persist(project)
            return self._needs_input(project, intake.product.id, intake.clarifications)

        product_intake_service.confirm(intake.product.id)
        self._persist(project)
        return await self._finish_research(project, intake.product.id)

    async def answer_clarification(
        self,
        project_id: UUID,
        customer_token: str,
        payload: CustomerClarificationAnswerRequest,
    ) -> CustomerResearchResponse:
        project = self._authorized_project(project_id, customer_token)
        self._require_launch_entitlement(project)
        product_id_raw = project.get("product_id")
        if not product_id_raw:
            raise CustomerProjectNotFoundError("Deep research has not started")
        product_id = UUID(str(product_id_raw))
        intake = await product_intake_service.apply_answer(
            product_id,
            ClarificationAnswerRequest(
                question_id=payload.question_id,
                answer=payload.answer,
            ),
        )
        if intake.clarifications:
            project["research_state"] = "NEEDS_INPUT"
            self._persist(project)
            return self._needs_input(project, product_id, intake.clarifications)

        product_intake_service.confirm(product_id)
        return await self._finish_research(project, product_id)

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(CUSTOMER_PROJECT_NAMESPACE)
            self._store.clear_namespace("customer_product_original_sources")
            self._broad_research.reset()

    async def _finish_research(self, project: dict, product_id: UUID) -> CustomerResearchResponse:
        baseline = self._store.get(CUSTOMER_PROJECT_NAMESPACE, project["id"])
        product = product_intake_service.get_product(product_id)
        icp_result = await icp_service.get_or_generate(product)
        try:
            distribution = audience_intelligence_service.get(product_id)
        except KeyError:
            distribution = await audience_intelligence_service.discover(product, icp_result)

        broad = self._broad_research.get(product_id)
        if broad is None:
            try:
                broad = await self._broad_research.discover(product, icp_result)
            except BroadResearchUnavailableError:
                if baseline and baseline.get("research_state") in {"NEEDS_INPUT", "READY"}:
                    retry = {
                        **baseline, "research_state": "NOT_STARTED",
                        "updated_at": datetime.now(UTC).isoformat(),
                    }
                    if retry.get("status") == "RESEARCH_READY":
                        retry["status"] = "UNLOCKED"
                    retry.pop("research", None)
                    retry.pop("research_product_revision_id", None)
                    self._store.compare_and_swap(CUSTOMER_PROJECT_NAMESPACE, project["id"], baseline, retry)
                raise

        icps = [
            CustomerICPView(
                title=item.title,
                description=item.description,
                score=item.score,
                message_hook=item.message_hook,
            )
            for item in icp_result.icps[:5]
        ]
        execution_opportunities = [
            CustomerOpportunityView(
                platform=item.platform.value,
                kind=item.kind.value,
                title=item.title,
                url=item.url,
                rationale=item.rationale,
                relevance_score=item.relevance_score,
                surface="EXECUTION_PLATFORM",
                execution_status="PARTIZAN_CONTROL_PLANE",
                execution_requirement=(
                    "Partizan has an execution-domain path for this platform, but actual execution "
                    "still requires an enabled channel, the required integration/identity/permission, "
                    "and all existing safety checks."
                ),
                provenance=self._distribution_evidence(item.evidence, fallback_title=item.title),
            )
            for item in distribution.opportunities[:12]
        ]
        broad_opportunities = [
            CustomerOpportunityView(
                platform=None,
                kind=item.kind,
                title=item.title,
                url=item.url,
                rationale=item.rationale,
                relevance_score=item.relevance_score,
                surface=item.surface.value,
                execution_status=item.execution_status.value,
                execution_requirement=item.execution_requirement,
                provenance=[
                    CustomerResearchEvidenceView(
                        query=evidence.query,
                        title=evidence.title,
                        url=evidence.url,
                        snippet=evidence.snippet,
                    )
                    for evidence in item.provenance
                ],
            )
            for item in broad.opportunities[:24]
        ]
        opportunities = execution_opportunities + broad_opportunities
        opportunities.sort(
            key=lambda item: (-(item.relevance_score or 0), item.surface, item.title.casefold())
        )
        if (
            project.get("market") == "Auto-detect from product and website"
            and product.market
        ):
            project["market"] = product.market
        project["research_state"] = "READY"
        project["research_product_revision_id"] = assert_source_current(
            self._store, product.model_dump(mode="json"),
        )
        project["status"] = "RESEARCH_READY"
        project["research"] = {
            "icps": [item.model_dump(mode="json") for item in icps],
            "opportunities": [item.model_dump(mode="json") for item in opportunities],
        }
        project["updated_at"] = datetime.now(UTC).isoformat()
        if not self._store.compare_and_swap(CUSTOMER_PROJECT_NAMESPACE, project["id"], baseline, project):
            raise ValueError("PROJECT_CHANGED_DURING_RESEARCH")
        return CustomerResearchResponse(
            project_id=UUID(project["id"]),
            state="READY",
            message="Acquisition research is ready.",
            product_id=product_id,
            icps=icps,
            opportunities=opportunities,
        )

    @staticmethod
    def _distribution_evidence(
        rows: list[dict],
        *,
        fallback_title: str,
    ) -> list[CustomerResearchEvidenceView]:
        evidence: list[CustomerResearchEvidenceView] = []
        for row in rows:
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            evidence.append(
                CustomerResearchEvidenceView(
                    query=str(row.get("query") or "distribution research")[:800],
                    title=str(row.get("title") or fallback_title)[:500],
                    url=url,
                    snippet=str(row.get("snippet") or "")[:1200],
                )
            )
        return evidence

    def _cached_research(self, project: dict) -> CustomerResearchResponse:
        require_current_result(
            self._store, project["product_id"], project.get("research_product_revision_id"),
        )
        research = project.get("research", {})
        return CustomerResearchResponse(
            project_id=UUID(project["id"]),
            state="READY",
            message="Acquisition research is ready.",
            product_id=UUID(project["product_id"]),
            icps=[CustomerICPView.model_validate(item) for item in research.get("icps", [])],
            opportunities=[
                CustomerOpportunityView.model_validate(item)
                for item in research.get("opportunities", [])
            ],
        )

    def _needs_input(self, project: dict, product_id: UUID, questions: list) -> CustomerResearchResponse:
        clarifications = [
            CustomerClarificationView(
                question_id=item.id,
                question=item.question,
                rationale=item.rationale,
            )
            for item in questions
        ]
        return CustomerResearchResponse(
            project_id=UUID(project["id"]),
            state="NEEDS_INPUT",
            message="One detail is needed before deep research can continue.",
            product_id=product_id,
            clarifications=clarifications,
        )

    def _authorized_project(self, project_id: UUID, customer_token: str) -> dict:
        project = self._load(project_id)
        if project is None:
            raise CustomerProjectNotFoundError(project_id)
        expected = str(project.get("customer_token_hash", ""))
        actual = self._hash_token(customer_token)
        if not expected or not hmac.compare_digest(expected, actual):
            raise CustomerProjectAccessError(project_id)
        return project

    def _load(self, project_id: UUID) -> dict | None:
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
        if project and project.get("product_id") and project.get("research_state") == "READY":
            try:
                require_current_result(
                    self._store, project["product_id"], project.get("research_product_revision_id"),
                )
            except KeyError:
                project = {**project, "research_state": "NOT_STARTED", "research_requires_refresh": True}
                project.pop("research", None)
            else:
                research = project.get("research") or {}
                if research.get("opportunities") == [] and self._broad_research.get(
                    UUID(str(project["product_id"]))
                ) is None:
                    project = {**project, "research_state": "NOT_STARTED", "status": "UNLOCKED"}
        preview = (project or {}).get("preview") or {}
        if preview.get("free_opportunity") and not starting_move_result_current(
            self._store, project, preview.get("research_product_revision_id"),
        ):
            project = {**project, "preview": cleared_research_preview(preview)}
        return project

    def _persist_preview_research(self, baseline: dict, project: dict) -> None:
        project["updated_at"] = datetime.now(UTC).isoformat()
        if not self._store.compare_and_swap(CUSTOMER_PROJECT_NAMESPACE, project["id"], baseline, project):
            raise ValueError("PROJECT_CHANGED_DURING_RESEARCH")

    def _persist(self, project: dict) -> None:
        project["updated_at"] = datetime.now(UTC).isoformat()
        self._store.put(CUSTOMER_PROJECT_NAMESPACE, project["id"], project)

    def _project_view(self, project: dict) -> CustomerProjectView:
        settings = get_settings()
        return CustomerProjectView(
            project_id=UUID(project["id"]),
            understanding_confirmed=project.get("understanding_confirmed"),
            status=project["status"],
            brief=project["brief"],
            product_link=project.get("product_link") or project.get("website_url"),
            source_type=(
                project.get("source_type")
                or (
                    ProductSourceType.WEBSITE.value
                    if project.get("website_url")
                    else ProductSourceType.DESCRIPTION.value
                )
            ),
            website_url=project.get("website_url"),
            market=project["market"],
            goal=project["goal"],
            budget_usd=int(project["budget_usd"]),
            launch_unlocked=bool(project["launch_unlocked"]),
            research_state=project["research_state"],
            product_id=UUID(project["product_id"]) if project.get("product_id") else None,
            launch_price_usd=settings.partizan_launch_price_usd,
            managed_spend_fee_pct=settings.partizan_managed_spend_fee_pct,
        )

    @staticmethod
    def _require_launch_entitlement(project: dict) -> None:
        if not project.get("launch_unlocked"):
            raise CustomerPaymentRequiredError(project["id"])

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    @staticmethod
    def _stored_source_context(project: dict) -> ProductSourceContext:
        source_type_raw = project.get("source_type")
        if not source_type_raw:
            source_type_raw = (
                ProductSourceType.WEBSITE.value
                if project.get("website_url")
                else ProductSourceType.DESCRIPTION.value
            )
        try:
            source_type = ProductSourceType(str(source_type_raw))
        except ValueError:
            source_type = ProductSourceType.OTHER_PUBLIC_URL
        return ProductSourceContext(
            source_type=source_type,
            source_label=str(project.get("source_label") or "Product source"),
            link=project.get("product_link") or project.get("website_url"),
            title="",
            description="",
            text="",
            needs_founder_context=bool(project.get("source_needs_founder_context")),
            clarification_question=project.get("source_clarification_question"),
        )

    @staticmethod
    def _preview_clarification(
        product_id: UUID,
        questions: list,
        source: ProductSourceContext,
    ) -> CustomerProductClarificationView | None:
        state = product_intake_service.get_state(product_id)
        answered = state.answered_fields
        if (
            source.needs_founder_context
            and "problem_or_desire" not in answered
            and source.clarification_question
        ):
            return CustomerProductClarificationView(
                field_name="problem_or_desire",
                question=source.clarification_question,
                rationale="The public source does not explain the product well enough yet.",
            )

        excluded = {"goal", "market", "budget", "max_cac", "allowed_channels"}
        for item in questions:
            if item.field_name in answered or item.field_name in excluded:
                continue
            if item.field_name == "problem_or_desire":
                question = source.clarification_question or "What does this product help users do?"
                return CustomerProductClarificationView(
                    field_name=item.field_name,
                    question=question,
                    rationale="This changes how Partizan understands the product and its likely users.",
                )
            if item.field_name.startswith("contradiction_") or item.priority >= 5:
                return CustomerProductClarificationView(
                    field_name=item.field_name,
                    question=item.question,
                    rationale=item.rationale,
                )
        return None

    @staticmethod
    def _understanding(product) -> CustomerProductUnderstandingView:
        what_it_does = (
            product.problem_or_desire
            or product.value_proposition
            or product.description
            or "Not determined yet"
        )
        audiences = list(product.customer_hypotheses or product.known_audience)
        if not audiences and product.known_audience:
            audiences = list(product.known_audience)
        likely_customer = audiences[0] if audiences else "Not determined yet"
        return CustomerProductUnderstandingView(
            product=product.name or "Product",
            for_whom=str(what_it_does)[:1200],
            likely_customer=str(likely_customer)[:600],
            likely_first_audiences=[str(item)[:300] for item in audiences[:5]],
            market=str(product.market or "Not determined yet")[:300],
            product_type=(str(product.product_type)[:160] if product.product_type else None),
            business_model=(str(product.business_model)[:160] if product.business_model else None),
            language=(str(product.language)[:80] if product.language else None),
        )

    def _saved_free_opportunity(self, project: dict) -> CustomerFreeOpportunityView | None:
        preview = project.get("preview") or {}
        free = preview.get("free_opportunity")
        if isinstance(free, dict) and starting_move_result_current(
            self._store, project, preview.get("research_product_revision_id"),
        ):
            return CustomerFreeOpportunityView.model_validate(free)
        return None

    async def _preview_search(
        self, project, product, run: PreviewRun,
    ) -> tuple[str, str, CustomerFreeOpportunityView | None, dict | None]:
        existing = self._saved_free_opportunity(project)
        if existing is not None:
            return (
                "FOUND", "Partizan already found a concrete public-web opportunity with evidence.", existing,
                (project.get("preview") or {}).get("web_measurements"),
            )
        icp_result = await icp_service.get_or_generate(product, preview=True)
        run.searching()
        if not audience_capture_enabled(self._store, product.id):
            return (*await self._run_free_research(product, icp_result), None)

        # Time the existing call only. The web result and its measurements
        # are committed together by the caller's project compare-and-swap.
        attempts = []
        started = time.perf_counter()
        with capture_audience_usage("preview_scan", product.id) as calls:
            result = await self._run_free_research(product, icp_result, attempts=attempts)
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        metrics = None
        if audience_capture_enabled(self._store, product.id):
            preview = project.get("preview") or {}
            if attempts and preview.get("research_product_revision_id") == assert_source_current(
                self._store, product,
            ):
                restore_cached_reasons(attempts, preview.get("web_measurements"))
            metrics = {"duration_ms": elapsed_ms, "calls": calls, "attempts": attempts}
        return (*result, metrics)

    async def _run_free_research(
        self,
        product,
        icp_result,
        *,
        attempts: list[dict] | None = None,
    ) -> tuple[str, str, CustomerFreeOpportunityView | None]:
        try:
            if attempts is None:
                opportunity = await self._broad_research.discover_preview(product, icp_result)
            else:
                opportunity = await self._broad_research.discover_preview(
                    product, icp_result, attempts=attempts,
                )
        except PreviewResearchUnavailableError:
            return (
                "UNAVAILABLE",
                (
                    "Public-web research is temporarily unavailable. Partizan will not invent "
                    "an opportunity; retry the research without adding acquisition funds."
                ),
                None,
            )
        if opportunity is None:
            return (
                "NEEDS_MORE_RESEARCH",
                (
                    "We found starting hypotheses, but not enough public evidence yet to recommend "
                    "a specific opportunity. Keep researching without adding acquisition funds."
                ),
                None,
            )
        return (
            "FOUND",
            "Partizan found a concrete public-web opportunity with supporting evidence.",
            self._free_opportunity(opportunity),
        )

    @staticmethod
    def _free_opportunity(opportunity) -> CustomerFreeOpportunityView:
        action = {
            "COMMUNITY": (
                "Review the community rules, then join one relevant current discussion "
                "with a useful, non-promotional contribution. Add a tracked link only when appropriate."
            ),
            "DIRECTORY": (
                "Review the listing requirements and prepare a concise submission. "
                "Do not pay a listing fee unless the directory quotes one and you approve it."
            ),
            "CREATOR": (
                "Prepare a short creator outreach brief and contact the creator only through "
                "their public business channel."
            ),
            "MEDIA": (
                "Prepare a concise editorial or podcast pitch using the public contact path. "
                "Sending still requires the normal outreach review and permissions."
            ),
            "PARTNERSHIP": (
                "Prepare a partnership hypothesis and a short outreach note for the public "
                "business contact. No commercial commitment is implied."
            ),
            "SEARCH": (
                "Turn this evidence into one narrow search/content test brief before spending "
                "anything on paid search."
            ),
        }[opportunity.surface.value]
        signal = {
            "COMMUNITY": "Relevant replies, tracked visits, signups or direct product questions.",
            "DIRECTORY": "Listing acceptance, qualified referral visits, signups or product inquiries.",
            "CREATOR": "A reply, request for more information, qualified referral visits or signups.",
            "MEDIA": "A reply, editorial interest, qualified referral visits or signups.",
            "PARTNERSHIP": "A reply, request for details, referral opportunity or qualified introduction.",
            "SEARCH": "Search impressions, qualified organic visits, signups or direct product questions.",
        }[opportunity.surface.value]
        return CustomerFreeOpportunityView(
            surface=opportunity.surface.value,
            title=opportunity.title,
            url=opportunity.url,
            rationale=opportunity.rationale,
            relevance_score=opportunity.relevance_score,
            execution_status=opportunity.execution_status.value,
            execution_requirement=opportunity.execution_requirement,
            provenance=[
                CustomerResearchEvidenceView(
                    query=item.query,
                    title=item.title,
                    url=item.url,
                    snippet=item.snippet,
                )
                for item in opportunity.provenance
            ],
            recommended_action=action,
            estimated_cost_min_usd=0,
            estimated_cost_max_usd=0,
            signal_to_watch=signal,
        )

    @staticmethod
    def _preview_brief(payload: CustomerPreviewRequest) -> str:
        brief = (payload.brief or "").strip()
        if brief:
            return brief
        product_link = str(payload.product_link or payload.website_url or "").strip()
        return (
            f"Product link: {product_link}. This is source context only; "
            "Partizan must not invent product facts that were not actually extracted."
        )

    @staticmethod
    def _scope_estimate(payload: CustomerPreviewRequest) -> int:
        seed = f"{CustomerFunnelService._preview_brief(payload)}|{payload.market}|{payload.goal}".encode()
        return 18 + int(hashlib.sha256(seed).hexdigest()[:4], 16) % 25

    @staticmethod
    def _directions(payload: CustomerPreviewRequest) -> list[CustomerDirectionView]:
        text = f"{CustomerFunnelService._preview_brief(payload)} {payload.goal}".lower()
        b2b = any(
            token in text
            for token in ("b2b", "saas", "business", "company", "companies", "founder", "teams")
        )
        commerce = any(
            token in text
            for token in ("shop", "store", "ecommerce", "e-commerce", "fashion", "beauty", "consumer")
        )
        if b2b:
            return [
                CustomerDirectionView(
                    name="Direct outreach",
                    potential="HIGH",
                    rationale="The buyer can often be identified and contacted directly.",
                ),
                CustomerDirectionView(
                    name="Niche communities",
                    potential="HIGH",
                    rationale="High-intent professional conversations can validate the offer quickly.",
                ),
                CustomerDirectionView(
                    name="Expert / creator partnerships",
                    potential="MEDIUM",
                    rationale="Trusted niche voices can compress the path to credibility.",
                ),
                CustomerDirectionView(
                    name="Paid acquisition",
                    potential="MEDIUM",
                    rationale="Useful once the message and audience hypothesis are sharp enough to test.",
                ),
            ]
        if commerce:
            return [
                CustomerDirectionView(
                    name="Creators",
                    potential="HIGH",
                    rationale="Product demonstration and social proof can create a fast buying signal.",
                ),
                CustomerDirectionView(
                    name="Paid acquisition",
                    potential="HIGH",
                    rationale="Visual offers can be tested against multiple audiences with bounded spend.",
                ),
                CustomerDirectionView(
                    name="Niche communities",
                    potential="MEDIUM",
                    rationale="Communities can reveal objections and high-intent product conversations.",
                ),
                CustomerDirectionView(
                    name="Partnerships",
                    potential="MEDIUM",
                    rationale="Adjacent brands and publishers can provide concentrated distribution.",
                ),
            ]
        return [
            CustomerDirectionView(
                name="Niche communities",
                potential="HIGH",
                rationale="High-intent conversations are usually the fastest low-cost signal.",
            ),
            CustomerDirectionView(
                name="Creators",
                potential="HIGH",
                rationale="Relevant creators can provide trust and concentrated audience access.",
            ),
            CustomerDirectionView(
                name="Paid acquisition",
                potential="MEDIUM",
                rationale="Bounded paid tests can validate audience and message combinations.",
            ),
            CustomerDirectionView(
                name="Direct outreach",
                potential="MEDIUM",
                rationale="Direct conversations can validate demand before scaling spend.",
            ),
        ]

    @staticmethod
    def _masked_opportunities(
        directions: list[CustomerDirectionView],
    ) -> list[MaskedOpportunityView]:
        masks = {
            "Niche communities": "Community ••••••••",
            "Creators": "Creator @••••••••",
            "Expert / creator partnerships": "Expert @••••••••",
            "Paid acquisition": "Audience ••••••••",
            "Direct outreach": "Prospect cluster ••••••••",
            "Partnerships": "Partner ••••••••",
        }
        return [
            MaskedOpportunityView(category=item.name, label=masks.get(item.name, "Opportunity ••••••••"))
            for item in directions[:4]
        ]


customer_funnel_service = CustomerFunnelService()
