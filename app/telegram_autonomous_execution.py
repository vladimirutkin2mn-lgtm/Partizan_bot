from __future__ import annotations

from uuid import NAMESPACE_URL, UUID, uuid5

from app.config import get_settings
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.distribution_analytics_schemas import (
    DistributionCostCategory,
    DistributionEvidenceKind,
    DistributionSpendCreate,
)
from app.distribution_analytics_service import distribution_analytics_service
from app.distribution_execution_service import distribution_execution_service
from app.distribution_types import DistributionActionStatus
from app.execution_adapters import (
    AdapterExecutionOutcome,
    DistributionAdapterExecutionView,
    ExecutionAdapterReceipt,
)
from app.growth_balance import GrowthBalanceService
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_autonomous_membership_recovery import (
    TelegramAutonomousJoinBlocked,
    telegram_autonomous_membership_recovery,
)
from app.telegram_client_governance import (
    CustomerTelegramClientPublishError,
    customer_telegram_governance_service,
)
from app.telegram_client_publishing import (
    TelegramClientPublishOutcome,
    TelegramPublishRequest,
)
from app.telegram_message_cadence import CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE
from app.telegram_review_policy import telegram_review_policy


class CustomerTelegramAutonomousExecutionService:
    """Route autonomous Telegram actions only through explicit client-owned authorization."""

    def __init__(
        self,
        store: RuntimeStateStore | None = None,
        *,
        balance_service: GrowthBalanceService | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._balance = balance_service or GrowthBalanceService(self._store)

    async def execute(
        self,
        *,
        product_id: UUID,
        action_id: UUID,
        retry: bool = False,
    ) -> DistributionAdapterExecutionView:
        project_id = self._project_id_for_product(product_id)
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
        if project is None:
            raise CustomerTelegramClientPublishError("Customer project not found")
        preferences = project.get("channel_preferences")
        telegram_mode = (
            str(preferences.get("TELEGRAM") or "").strip().upper()
            if isinstance(preferences, dict)
            else ""
        )
        if telegram_mode != "AUTO":
            raise CustomerTelegramClientPublishError(
                "Telegram channel is not in AUTO mode for this project"
            )

        if telegram_review_policy(project) == "REQUIRE_APPROVAL":
            raise CustomerTelegramClientPublishError(
                "Manual approval of this exact Telegram draft is required; use customer review"
            )

        plan = distribution_execution_service.get_plan(action_id)
        analytics = distribution_analytics_service.product_analytics(product_id)
        provider_spend = float(analytics.total_costs.distribution_spend)
        execution_fee = float(get_settings().partizan_telegram_execution_fee_usd)
        balance = self._balance.summary(project_id, provider_spend)
        charge_key = f"telegram-execution:{action_id}"
        if balance.spendable_usd < execution_fee and not self._balance.fee_already_committed(
            project_id, charge_key
        ):
            raise CustomerTelegramClientPublishError(
                "Growth Balance does not have enough available funds for the "
                f"${execution_fee:.3f} Telegram execution fee within the launch limit"
            )

        # Discovery remains read-only. An authorized, already APPROVED
        # execution can autonomously resolve JOIN_REQUIRED when the owner
        # separately opted into community joins. Manual preview never joins.
        if plan.action.status == DistributionActionStatus.APPROVED:
            authorization = (
                customer_telegram_governance_service.automation_status_internal(
                    project_id
                )
            )
            if authorization.status.value != "ENABLED":
                raise CustomerTelegramClientPublishError(
                    "Telegram automation is not enabled"
                )
            try:
                await telegram_autonomous_membership_recovery.ensure_ready(
                    project_id=project_id,
                    product_id=product_id,
                    action=plan.action,
                    allow_community_joins=authorization.allow_community_joins,
                )
            except TelegramAutonomousJoinBlocked as exc:
                raise CustomerTelegramClientPublishError(
                    f"Telegram autonomous publisher preflight blocked: {exc}"
                ) from exc

        try:
            token = self._balance.reserve_service_charge(
                project_id, charge_key=charge_key, amount_usd=execution_fee,
                category="TELEGRAM_EXECUTION_FEE", acquisition_spend_usd=provider_spend,
            )
        except ValueError as exc:
            raise CustomerTelegramClientPublishError(str(exc)) from exc
        try:
            receipt = await customer_telegram_governance_service.automated_publish_internal(
                project_id, action_id, TelegramPublishRequest(retry=retry),
            )
        except CustomerTelegramClientPublishError:
            saved = self._store.get(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, str(action_id)) or {}
            if saved.get("outcome") not in {"IN_PROGRESS", "EXECUTED"}:
                self._balance.release_service_charge_hold(project_id, charge_key, token)
            raise
        if receipt.outcome in {TelegramClientPublishOutcome.FAILED, TelegramClientPublishOutcome.UNAVAILABLE}:
            self._balance.release_service_charge_hold(project_id, charge_key, token)
        if receipt.outcome == TelegramClientPublishOutcome.EXECUTED:
            self._balance.record_service_charge(
                project_id,
                charge_key=charge_key,
                amount_usd=execution_fee,
                category="TELEGRAM_EXECUTION_FEE",
                acquisition_spend_usd=provider_spend,
                metadata={
                    "action_id": str(action_id),
                    "experiment_id": str(plan.experiment.id),
                    "platform": "TELEGRAM",
                },
            )
            distribution_analytics_service.add_spend(
                plan.experiment.id,
                DistributionSpendCreate(
                    spend_id=uuid5(NAMESPACE_URL, charge_key),
                    amount=execution_fee,
                    category=DistributionCostCategory.EXECUTION_FEE,
                    evidence_kind=DistributionEvidenceKind.OBSERVED,
                    action_type=plan.action.action_type,
                    properties={
                        "source": "telegram_autonomous_execution",
                        "growth_balance_charge_key": charge_key,
                    },
                ),
            )
            try:
                await customer_telegram_governance_service.observe_publish_internal(
                    project_id,
                    action_id,
                )
            except CustomerTelegramClientPublishError:
                # Publishing is already confirmed and charged. Observation is read-only
                # evidence and must not turn a successful publish into a failed execution.
                pass
        return DistributionAdapterExecutionView(
            receipt=ExecutionAdapterReceipt(
                action_id=receipt.action_id,
                adapter_name="telegram-client-owned-autonomous",
                provider="telegram-client-owned",
                outcome=self._outcome(receipt.outcome),
                message=receipt.message,
                external_reference=receipt.external_reference,
                executed_url=receipt.executed_url,
                metadata={"telegram_client_owned": True},
                created_at=receipt.created_at,
            ),
            plan=plan,
        )

    def _project_id_for_product(self, product_id: UUID) -> UUID:
        matches: list[UUID] = []
        for project in self._store.list_namespace(CUSTOMER_PROJECT_NAMESPACE):
            if str(project.get("product_id") or "") != str(product_id):
                continue
            try:
                matches.append(UUID(str(project["id"])))
            except (KeyError, TypeError, ValueError):
                continue
        if len(matches) != 1:
            raise CustomerTelegramClientPublishError(
                "Autonomous Telegram execution requires exactly one customer project "
                "for this product"
            )
        return matches[0]

    @staticmethod
    def _outcome(outcome: TelegramClientPublishOutcome) -> AdapterExecutionOutcome:
        return {
            TelegramClientPublishOutcome.IN_PROGRESS: AdapterExecutionOutcome.IN_PROGRESS,
            TelegramClientPublishOutcome.EXECUTED: AdapterExecutionOutcome.EXECUTED,
            TelegramClientPublishOutcome.FAILED: AdapterExecutionOutcome.FAILED,
            TelegramClientPublishOutcome.UNAVAILABLE: AdapterExecutionOutcome.UNAVAILABLE,
        }[outcome]


customer_telegram_autonomous_execution_service = (
    CustomerTelegramAutonomousExecutionService()
)
