from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.customer_channel_schemas import (
    CustomerStartingMoveDraftView,
    CustomerStartingMoveSetupView,
)
from app.customer_execution_request_schemas import CustomerExecutionRequestView
from app.distribution_execution_schemas import (
    DistributionExecutionPlanView,
    DistributionExperimentStatus,
)
from app.distribution_play_schemas import DistributionPlayStatus, DistributionPlayView
from app.distribution_schemas import DistributionOpportunityView
from app.distribution_types import DistributionActionStatus
from app.product_revisions import starting_move_result_current, starting_move_scope
from app.runtime_store import RuntimeStateStore, get_runtime_store

CUSTOMER_EXECUTION_REQUEST_NAMESPACE = "customer_execution_request"


class CustomerExecutionRequestService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()

    def view(
        self,
        *,
        project: dict,
        draft: CustomerStartingMoveDraftView | None,
    ) -> CustomerExecutionRequestView | None:
        if draft is None or draft.review_status != "ACCEPTED":
            return None
        scope = starting_move_scope(self._store, project)
        if not scope.matches(draft.product_revision_id):
            return None
        rows = [
            row
            for row in self.list_requests()
            if row.project_id == UUID(str(project["id"]))
            and str(row.product_id) == str(project.get("product_id"))
            and scope.matches(row.product_revision_id)
            and row.platform == draft.platform
            and str(row.source_url) == str(draft.source_url)
            and row.draft_title == draft.title
            and row.context_text == draft.context_text
            and row.content_text == draft.content_text
        ]
        if not rows:
            return None
        return max(rows, key=lambda row: row.requested_at)

    def request(
        self,
        *,
        project: dict,
        draft: CustomerStartingMoveDraftView | None,
        setup: CustomerStartingMoveSetupView | None,
    ) -> CustomerExecutionRequestView:
        if draft is None or draft.review_status != "ACCEPTED":
            raise ValueError("Accept the starting-move draft before requesting preparation.")
        if not starting_move_result_current(self._store, project, draft.product_revision_id):
            raise ValueError("The product changed. Review the current draft before requesting preparation.")
        if setup is None or setup.platform != draft.platform:
            raise ValueError("Review execution setup before requesting preparation.")
        if setup.state != "READY_FOR_HANDOFF":
            raise ValueError("Complete the required channel setup before requesting preparation.")

        product_id_raw = project.get("product_id")
        if not product_id_raw:
            raise ValueError("A product is required before requesting preparation.")

        existing = self.view(project=project, draft=draft)
        if existing is not None:
            return existing

        request = CustomerExecutionRequestView(
            id=uuid4(),
            project_id=UUID(str(project["id"])),
            product_id=UUID(str(product_id_raw)),
            product_revision_id=draft.product_revision_id,
            platform=draft.platform,
            publisher_mode=setup.publisher_mode,
            source_title=draft.source_title,
            source_url=draft.source_url,
            draft_title=draft.title,
            context_text=draft.context_text,
            content_text=draft.content_text,
            execution_allowed=False,
            customer_publish_confirmation_required=True,
            requested_at=datetime.now(UTC),
        )
        self._persist(request)
        return request

    def get_request(self, request_id: UUID) -> CustomerExecutionRequestView:
        payload = self._store.get(CUSTOMER_EXECUTION_REQUEST_NAMESPACE, str(request_id))
        if payload is None:
            raise KeyError(request_id)
        request = CustomerExecutionRequestView.model_validate(payload)
        self._require_current_request(request)
        return request

    def _require_current_request(self, request: CustomerExecutionRequestView) -> None:
        project = self._store.get("customer_acquisition_projects", str(request.project_id)) or {
            "id": str(request.project_id), "product_id": str(request.product_id),
        }
        if str(project.get("product_id")) != str(request.product_id) or not starting_move_result_current(
            self._store, project, request.product_revision_id
        ):
            raise ValueError("The product changed. Review its current draft and request preparation again.")

    def link_preparation(
        self,
        *,
        request_id: UUID,
        play: DistributionPlayView,
        opportunity: DistributionOpportunityView,
    ) -> CustomerExecutionRequestView:
        request = self.get_request(request_id)
        if request.status in {"PREPARATION_READY", "ACTION_PREPARED"}:
            if (
                request.distribution_play_id == play.id
                and request.opportunity_id == opportunity.id
            ):
                self.validate_linked_preparation(
                    request=request,
                    play=play,
                    opportunity=opportunity,
                )
                return request
            raise ValueError("Execution request is already linked to a different preparation play.")
        if request.status != "REQUESTED":
            raise ValueError("Only REQUESTED execution requests can be linked for preparation.")
        self._validate_domain_match(request=request, play=play, opportunity=opportunity)

        updated = request.model_copy(
            update={
                "status": "PREPARATION_READY",
                "distribution_play_id": play.id,
                "opportunity_id": opportunity.id,
                "preparation_ready_at": datetime.now(UTC),
            }
        )
        self._persist(updated)
        return updated

    def validate_linked_preparation(
        self,
        *,
        request: CustomerExecutionRequestView,
        play: DistributionPlayView,
        opportunity: DistributionOpportunityView,
    ) -> None:
        if request.status not in {"PREPARATION_READY", "ACTION_PREPARED"}:
            raise ValueError("Execution request is not ready for action preparation.")
        if request.distribution_play_id != play.id:
            raise ValueError("Linked DistributionPlay does not match the execution request.")
        if request.opportunity_id != opportunity.id:
            raise ValueError("Linked opportunity does not match the execution request.")
        if request.context_text is None:
            raise ValueError(
                "Execution request does not contain exact accepted context; create a fresh customer request."
            )
        self._validate_domain_match(request=request, play=play, opportunity=opportunity)

    def mark_action_prepared(
        self,
        *,
        request_id: UUID,
        plan: DistributionExecutionPlanView,
    ) -> CustomerExecutionRequestView:
        request = self.get_request(request_id)
        if request.status == "ACTION_PREPARED":
            if (
                request.distribution_action_id != plan.action.id
                or request.experiment_id != plan.experiment.id
            ):
                raise ValueError("Execution request is already linked to a different prepared action.")
            self._validate_prepared_plan(request=request, plan=plan)
            return request
        if request.status != "PREPARATION_READY":
            raise ValueError("Execution request must be PREPARATION_READY before action preparation.")

        self._validate_prepared_plan(request=request, plan=plan)
        updated = request.model_copy(
            update={
                "status": "ACTION_PREPARED",
                "distribution_action_id": plan.action.id,
                "experiment_id": plan.experiment.id,
                "action_prepared_at": datetime.now(UTC),
            }
        )
        self._persist(updated)
        return updated

    def mark_operator_approved(
        self,
        *,
        request_id: UUID,
        plan: DistributionExecutionPlanView,
    ) -> CustomerExecutionRequestView:
        request = self.get_request(request_id)
        if request.distribution_action_id != plan.action.id:
            raise ValueError("Approved action does not match the customer execution request.")
        if request.experiment_id != plan.experiment.id:
            raise ValueError("Approved experiment does not match the customer execution request.")
        if plan.action.status != DistributionActionStatus.APPROVED:
            raise ValueError("Customer execution action must be APPROVED before recording operator approval.")
        if plan.experiment.status != DistributionExperimentStatus.APPROVED:
            raise ValueError(
                "Customer execution experiment must be APPROVED before recording operator approval."
            )

        if request.status == "OPERATOR_APPROVED":
            if request.operator_approved_at is None:
                raise ValueError("Operator-approved request is missing its approval timestamp.")
            return request
        if request.status != "PUBLISH_CONFIRMED":
            raise ValueError("Customer publish confirmation is required before operator approval.")
        if (
            request.customer_publish_confirmed_at is None
            or not request.customer_publish_confirmation_fingerprint
        ):
            raise ValueError("Customer publish confirmation record is incomplete.")

        updated = request.model_copy(
            update={
                "status": "OPERATOR_APPROVED",
                "operator_approved_at": datetime.now(UTC),
            }
        )
        self._persist(updated)
        return updated

    def list_requests(self) -> list[CustomerExecutionRequestView]:
        rows: list[CustomerExecutionRequestView] = []
        for payload in self._store.list_namespace(CUSTOMER_EXECUTION_REQUEST_NAMESPACE):
            try:
                rows.append(CustomerExecutionRequestView.model_validate(payload))
            except ValueError:
                continue
        return sorted(rows, key=lambda row: (row.requested_at, str(row.id)))

    def _validate_domain_match(
        self,
        *,
        request: CustomerExecutionRequestView,
        play: DistributionPlayView,
        opportunity: DistributionOpportunityView,
    ) -> None:
        if play.status != DistributionPlayStatus.READY:
            raise ValueError("Only a READY DistributionPlay can be linked for preparation.")
        if play.product_id != request.product_id:
            raise ValueError("DistributionPlay does not belong to the requested product.")
        if play.platform != request.platform:
            raise ValueError("DistributionPlay platform does not match the customer request.")
        if play.opportunity_id != opportunity.id:
            raise ValueError("DistributionPlay opportunity does not match the validated opportunity.")
        if opportunity.platform != request.platform:
            raise ValueError("Opportunity platform does not match the customer request.")
        if opportunity.url is None or str(opportunity.url) != str(request.source_url):
            raise ValueError("DistributionPlay opportunity does not match the customer research source.")

    def _validate_prepared_plan(
        self,
        *,
        request: CustomerExecutionRequestView,
        plan: DistributionExecutionPlanView,
    ) -> None:
        if request.context_text is None:
            raise ValueError(
                "Execution request does not contain exact accepted context; create a fresh customer request."
            )
        if plan.action.status != DistributionActionStatus.PREPARED:
            raise ValueError("Customer execution request must link only to a PREPARED action.")
        if plan.experiment.status != DistributionExperimentStatus.DRAFT:
            raise ValueError("Customer execution request must link only to a DRAFT experiment.")
        if plan.action.experiment_id != plan.experiment.id:
            raise ValueError("Prepared action and experiment do not belong to the same execution plan.")
        if request.distribution_play_id != plan.experiment.distribution_play_id:
            raise ValueError("Prepared action does not belong to the linked DistributionPlay.")
        if request.opportunity_id != plan.experiment.opportunity_id:
            raise ValueError("Prepared action does not belong to the linked opportunity.")
        if plan.action.opportunity_id != request.opportunity_id:
            raise ValueError("Prepared action opportunity does not match the customer request.")
        if plan.action.platform != request.platform:
            raise ValueError("Prepared action platform does not match the customer request.")
        if plan.action.content_text != request.content_text:
            raise ValueError("Prepared action content must exactly match the accepted customer draft.")
        if plan.action.content_payload.get("context_text") != request.context_text:
            raise ValueError("Prepared action context must exactly match the accepted customer draft.")
        expected_title = request.draft_title.strip() if request.draft_title else None
        actual_title = plan.action.content_payload.get("title")
        if actual_title != expected_title:
            raise ValueError("Prepared action title must exactly match the accepted customer draft.")
        if str(plan.action.target_url or "") != str(request.source_url):
            raise ValueError("Prepared action target must match the customer research source.")

        metadata = plan.action.operational_metadata
        if metadata.get("customer_execution_request_id") != str(request.id):
            raise ValueError("Prepared action is not bound to this customer execution request.")
        if metadata.get("customer_exact_content_locked") is not True:
            raise ValueError("Prepared customer action must keep exact accepted content locked.")
        if metadata.get("customer_publish_confirmation_required") is not True:
            raise ValueError("Prepared customer action must require final customer confirmation.")
        if metadata.get("customer_publish_confirmed_at"):
            raise ValueError("Newly prepared customer action cannot already be publish-confirmed.")

    def _persist(self, request: CustomerExecutionRequestView) -> None:
        self._require_current_request(request)
        self._store.put(
            CUSTOMER_EXECUTION_REQUEST_NAMESPACE,
            str(request.id),
            request.model_dump(mode="json"),
        )

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(CUSTOMER_EXECUTION_REQUEST_NAMESPACE)


customer_execution_request_service = CustomerExecutionRequestService()
