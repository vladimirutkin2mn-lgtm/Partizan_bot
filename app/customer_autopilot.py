from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from app.audience_intelligence_service import audience_intelligence_service
from app.autonomy_overview import autonomy_overview_service
from app.autonomy_schemas import GrowthMandateStatus, GrowthMandateUpsertRequest, GrowthMandateView
from app.autonomy_service import GROWTH_MANDATE_NAMESPACE, growth_mandate_service
from app.config import get_settings
from app.customer_channels import customer_channel_service
from app.customer_execution_boundary import telegram_group_draft_visible
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE, customer_funnel_service
from app.customer_growth_messages import public_growth_reasons
from app.customer_paid_campaign_lifecycle import (
    AUTOPILOT_CUSTOMER_PAUSE_REASON,
    customer_paid_campaign_lifecycle_service,
)
from app.customer_schemas import (
    CustomerAutopilotConfigureRequest,
    CustomerAutopilotDecisionView,
    CustomerAutopilotExperimentView,
    CustomerAutopilotOverview,
    CustomerGrowthBalanceView,
    CustomerMetaConnectionView,
)
from app.distribution_analytics_service import distribution_analytics_service
from app.distribution_play_service import distribution_play_service
from app.distribution_types import DistributionActionType, DistributionPlatform
from app.growth_balance import GrowthBalanceService, GrowthBalanceSummary
from app.paid_provider_connections import (
    MetaAccountMode,
    PaidProviderConnectionCreateRequest,
    paid_provider_connection_service,
)
from app.product_intake import product_intake_service
from app.reviewed_product_change import reviewed_product_mandate
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_review_policy import telegram_review_policy

STAGED_META_CONNECTION_KEY = "meta_connection_staged"
AUTOPILOT_PROVIDER_PAUSE_REASONS = {
    "CUSTOMER": AUTOPILOT_CUSTOMER_PAUSE_REASON,
    "CHANNELS": "AUTOPILOT_CHANNELS_PAUSE",
    "FUNDING": "AUTOPILOT_FUNDING_PAUSE",
    "SETUP": "AUTOPILOT_SETUP_PAUSE",
}
AUTOPILOT_AUTOMATIC_PAUSE_REASONS = frozenset({"CHANNELS", "FUNDING", "SETUP"})


class CustomerAutopilotService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()
        self._balance = GrowthBalanceService(self._store)

    def configure(
        self,
        project_id: UUID,
        customer_token: str,
        payload: CustomerAutopilotConfigureRequest,
    ) -> CustomerAutopilotOverview:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        if not payload.confirm_autonomous_spend:
            raise ValueError("confirm_autonomous_spend=true is required")

        previous = dict(project)
        project["autopilot_target_max_cac"] = round(payload.target_max_cac, 2)
        project["autopilot_spend_confirmed"] = True
        project["autopilot_configured_at"] = datetime.now(UTC).isoformat()
        self._persist(project, previous)

        product_id_raw = project.get("product_id")
        research_ready = project.get("research_state") == "READY" and bool(product_id_raw)
        if research_ready:
            product_id = UUID(str(product_id_raw))
            self._materialize_staged_meta(project, product_id)
            self._ensure_mandate_if_ready(
                project_id,
                project,
                product_id,
                force_update=True,
            )
        return self.overview(project_id, customer_token)

    def refresh_channel_policy(
        self,
        project_id: UUID,
        customer_token: str,
    ) -> CustomerAutopilotOverview:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        product_id_raw = project.get("product_id")
        research_ready = project.get("research_state") == "READY" and bool(product_id_raw)
        if research_ready:
            product_id = UUID(str(product_id_raw))
            self._materialize_staged_meta(project, product_id)
            self._ensure_mandate_if_ready(
                project_id,
                project,
                product_id,
                force_update=True,
            )
        return self.overview(project_id, customer_token)

    def refresh_channel_policy_internal(self, project_id: UUID):
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
        if project is None:
            raise ValueError("Customer project not found")
        product_id_raw = project.get("product_id")
        if project.get("research_state") != "READY" or not product_id_raw:
            raise ValueError("Customer project research is not READY")
        product_id = UUID(str(product_id_raw))
        self._materialize_staged_meta(project, product_id)
        return self._ensure_mandate_if_ready(
            project_id,
            project,
            product_id,
            force_update=True,
        )

    def reconcile_safety_policy(self, product_id: UUID | None = None) -> int:
        reconciled = 0
        for project in self._store.list_namespace(CUSTOMER_PROJECT_NAMESPACE):
            product_id_raw = project.get("product_id")
            if project.get("research_state") != "READY" or not product_id_raw:
                continue
            candidate_product_id = UUID(str(product_id_raw))
            if product_id is not None and candidate_product_id != product_id:
                continue
            try:
                project_id = UUID(str(project["id"]))
            except (KeyError, ValueError):
                continue
            self._ensure_mandate_if_ready(project_id, project, candidate_product_id)
            reconciled += 1
        return reconciled

    def set_status(
        self,
        project_id: UUID,
        customer_token: str,
        status: str,
    ) -> CustomerAutopilotOverview:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        if status == "PAUSED" and project.get("research_state") == "NOT_STARTED":
            existing = reviewed_product_mandate(self._store, project_id, project)
            if (
                existing and existing.status == GrowthMandateStatus.ACTIVE
                and not project.get("autopilot_pause_reason")
            ):
                self._pause_during_research(project_id, project, existing)
                return self.overview(project_id, customer_token)
        product_id = self._require_researched_product(project)
        auto_platforms = customer_channel_service.autonomous_platforms(project)
        previous_pause_reason = str(project.get("autopilot_pause_reason") or "") or None
        provider_pause_reason = self._provider_pause_reason(previous_pause_reason)
        self._materialize_staged_meta(project, product_id)
        mandate = self._ensure_mandate_if_ready(project_id, project, product_id)
        if status == "ACTIVE":
            if not auto_platforms:
                raise ValueError("Enable at least one Auto channel before resuming Partizan")
            paid_auto = self._has_paid_auto_platform(auto_platforms)
            if paid_auto:
                self._require_paid_destination(product_id)
            else:
                self._require_acquisition_destination(product_id)
            analytics = distribution_analytics_service.product_analytics(product_id)
            balance = self._balance.summary(project_id, self._provider_distribution_spend(analytics))
            if paid_auto and balance.remaining_acquisition_capacity_usd <= 0:
                raise ValueError("Fund the Growth Balance before activating Meta Autopilot")
            if paid_auto and not balance.settlement_ready:
                raise ValueError("Paid execution payment path is not ready yet")
            if (
                DistributionPlatform.INSTAGRAM in auto_platforms
                and paid_provider_connection_service.get_meta(product_id) is None
            ):
                raise ValueError("Connect Meta before activating Meta acquisition")

            atomic = project.get("project_type") == "TELEGRAM_COMMUNITY"
            if atomic and self._load(project_id) != project:
                raise ValueError("Project changed before resume. Refresh the project first.")
            provider_resume = None
            if paid_auto and provider_pause_reason is not None:
                try:
                    provider_resume = customer_paid_campaign_lifecycle_service.resume_product(
                        product_id,
                        expected_reason=provider_pause_reason,
                    )
                except (KeyError, RuntimeError, ValueError) as exc:
                    recovery = customer_paid_campaign_lifecycle_service.pause_product(
                        product_id,
                        reason=provider_pause_reason,
                    )
                    if recovery.requires_reconciliation:
                        raise ValueError(
                            "Paid campaigns require reconciliation before Autopilot can resume"
                        ) from exc
                    raise ValueError(
                        "Paid campaigns were returned to a confirmed pause; retry Autopilot resume"
                    ) from exc

                accounted_action_ids = set(
                    provider_resume.preserved_pause_action_ids
                    + provider_resume.resumed_action_ids
                    + provider_resume.reconciliation_action_ids
                    + provider_resume.rollback_unknown_action_ids
                )
                if (
                    provider_resume.requires_reconciliation
                    or len(accounted_action_ids) != provider_resume.candidate_count
                ):
                    recovery = customer_paid_campaign_lifecycle_service.pause_product(
                        product_id,
                        reason=provider_pause_reason,
                    )
                    if recovery.requires_reconciliation:
                        raise ValueError(
                            "Paid campaigns require reconciliation before Autopilot can resume"
                        )
                    raise ValueError(
                        "Paid campaigns were returned to a confirmed pause; retry Autopilot resume"
                    )

            try:
                if paid_auto:
                    self._balance.activate_rail(project_id)
                self._activate(project, product_id, mandate)
            except (KeyError, RuntimeError, ValueError) as exc:
                rollback_requires_reconciliation = False
                rollback_pause_reason = previous_pause_reason or "CUSTOMER"
                rollback_provider_reason = (
                    provider_pause_reason or AUTOPILOT_CUSTOMER_PAUSE_REASON
                )
                # A failed atomic resume leaves a previously paused mandate and
                # project untouched. Never replay that stale project during rollback.
                preserve_pause = atomic and (mandate is None or mandate.status != GrowthMandateStatus.ACTIVE)
                if not preserve_pause:
                    try:
                        growth_mandate_service.set_status(product_id, GrowthMandateStatus.PAUSED)
                    except (KeyError, RuntimeError, ValueError):
                        rollback_requires_reconciliation = True
                if paid_auto:
                    try:
                        self._balance.pause_rail(project_id, rollback_pause_reason)
                    except (KeyError, RuntimeError, ValueError):
                        rollback_requires_reconciliation = True
                if paid_auto and provider_resume is not None and provider_resume.resumed_action_ids:
                    rollback = customer_paid_campaign_lifecycle_service.repause_actions(
                        product_id,
                        provider_resume.resumed_action_ids,
                        reason=rollback_provider_reason,
                    )
                    rollback_requires_reconciliation = (
                        rollback_requires_reconciliation or rollback.requires_reconciliation
                    )
                if not preserve_pause:
                    previous = dict(project)
                    project["autopilot_pause_reason"] = rollback_pause_reason
                    try:
                        self._persist(project, previous)
                    except RuntimeError:
                        rollback_requires_reconciliation = True
                if rollback_requires_reconciliation:
                    raise ValueError(
                        "Autopilot resume failed and paid execution rollback requires reconciliation"
                    ) from exc
                raise ValueError("Autopilot resume failed safely; retry when setup is ready") from exc
            return self.overview(project_id, customer_token)

        if status == "PAUSED":
            pause_failed = False
            previous = dict(project)
            project["autopilot_pause_reason"] = "CUSTOMER"
            try:
                growth_mandate_service.set_status(product_id, GrowthMandateStatus.PAUSED)
            except (KeyError, RuntimeError, ValueError):
                pause_failed = True
            try:
                self._balance.pause_rail(project_id, "CUSTOMER")
            except (KeyError, RuntimeError, ValueError):
                pause_failed = True
            try:
                provider_pause = customer_paid_campaign_lifecycle_service.pause_product(
                    product_id,
                    reason=AUTOPILOT_CUSTOMER_PAUSE_REASON,
                )
            except (KeyError, RuntimeError, ValueError):
                provider_pause = None
                pause_failed = True
            if provider_pause is not None and provider_pause.requires_reconciliation:
                pause_failed = True
            try:
                self._persist(project, previous)
            except RuntimeError:
                pause_failed = True
            if pause_failed:
                raise ValueError(
                    "Autopilot is fail-closed, but paid provider state requires reconciliation"
                )
            return self.overview(project_id, customer_token)

        raise ValueError("Unsupported Autopilot status")

    def _pause_during_research(self, project_id: UUID, project: dict, mandate: GrowthMandateView) -> None:
        """Stop existing work without materializing staged settings or rebuilding a mandate."""
        key = str(mandate.product_id)
        current = self._store.get(GROWTH_MANDATE_NAMESPACE, key)
        now = datetime.now(UTC).isoformat()
        if not current or GrowthMandateView.model_validate(current) != mandate:
            raise ValueError("Mandate changed before pause. Refresh and try again.")
        if not self._store.replace_snapshots([
            (CUSTOMER_PROJECT_NAMESPACE, str(project_id), project, {
                **project, "autopilot_pause_reason": "CUSTOMER", "updated_at": now,
            }),
            (GROWTH_MANDATE_NAMESPACE, key, current, {
                **current, "status": "PAUSED", "version": mandate.version + 1, "updated_at": now,
            }),
        ]):
            raise ValueError("Project or mandate changed before pause. Refresh and try again.")
        self._pause_paid_execution_surface(
            project_id, mandate.product_id, rail_reason="CUSTOMER",
            provider_reason=AUTOPILOT_CUSTOMER_PAUSE_REASON,
        )

    def meta_connected(self, project_id: UUID, customer_token: str) -> CustomerAutopilotOverview:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        product_id_raw = project.get("product_id")
        research_ready = project.get("research_state") == "READY" and bool(product_id_raw)
        if not research_ready:
            return self.overview(project_id, customer_token)

        product_id = UUID(str(product_id_raw))
        auto_platforms = customer_channel_service.autonomous_platforms(project)
        self._materialize_staged_meta(project, product_id)
        self._ensure_mandate_if_ready(project_id, project, product_id)
        product = product_intake_service.get_product(product_id)
        analytics = distribution_analytics_service.product_analytics(product_id)
        balance = self._balance.summary(project_id, self._provider_distribution_spend(analytics))
        try:
            mandate = growth_mandate_service.get(product_id)
        except KeyError:
            mandate = None
        can_activate = (
            DistributionPlatform.INSTAGRAM in auto_platforms
            and mandate is not None
            and mandate.status == GrowthMandateStatus.PAUSED
            and project.get("autopilot_pause_reason") is None
            and bool(product.reference_links)
            and balance.remaining_acquisition_capacity_usd > 0
            and balance.settlement_ready
            and paid_provider_connection_service.get_meta(product_id) is not None
        )
        if can_activate:
            self._balance.activate_rail(project_id)
            try:
                self._activate(project, product_id, mandate)
            except (KeyError, RuntimeError, ValueError):
                self._balance.pause_rail(project_id, "CUSTOMER")
                raise
        elif (
            DistributionPlatform.INSTAGRAM in auto_platforms
            and mandate is not None
            and not balance.settlement_ready
        ):
            self._apply_automatic_pause(
                project_id,
                project,
                product_id,
                reason=self._effective_automatic_pause_reason(project, "FUNDING"),
            )
        return self.overview(project_id, customer_token)

    def overview(self, project_id: UUID, customer_token: str) -> CustomerAutopilotOverview:
        project = customer_funnel_service.get_project_payload(project_id, customer_token)
        product_id_raw = project.get("product_id")
        research_ready = project.get("research_state") == "READY" and bool(product_id_raw)
        guardrails_saved = bool(
            project.get("autopilot_spend_confirmed")
            and project.get("autopilot_target_max_cac")
        )
        auto_platforms = customer_channel_service.autonomous_platforms(project)
        paid_auto = self._has_paid_auto_platform(auto_platforms)

        if not research_ready:
            existing = reviewed_product_mandate(self._store, project_id, project)
            # Real payments and historical spend survive the edit. Never expose old plans as current.
            analytics = (
                distribution_analytics_service.product_analytics(existing.product_id) if existing else None
            )
            balance = self._balance.summary(project_id, self._provider_distribution_spend(analytics))
            staged_meta = self._staged_meta_view(project)
            blockers: list[str] = []
            if not auto_platforms:
                blockers.append("No autonomous execution channel is enabled")
            if (
                DistributionPlatform.INSTAGRAM in auto_platforms
                and not staged_meta.connected
            ):
                blockers.append("Meta access is not connected")
            if paid_auto and not guardrails_saved:
                blockers.append("Maximum CAC and autonomous-spend guardrails are not saved")
            if paid_auto and balance.funded_usd <= 0:
                blockers.append("Growth Balance is not funded")
            if paid_auto and not balance.settlement_ready:
                blockers.append("Paid execution payment path is not ready yet")
            status = "RESEARCHING"
            if project.get("autopilot_pause_reason") == "CUSTOMER":
                status = "PAUSED"
                blockers.append("The owner paused this project. Refresh research before resuming.")
            elif existing and not project.get("autopilot_pause_reason"):
                status = existing.status.value
                blockers.append("Refresh research for the updated product.")
            else:
                blockers.append("Partizan is researching acquisition opportunities before execution")
            return CustomerAutopilotOverview(
                project_id=project_id,
                product_id=existing.product_id if existing else None,
                autopilot_status=status,
                setup_complete=False,
                blockers=blockers,
                growth_balance=self._growth_view(balance),
                paid_customers=analytics.total_paid_users if analytics else 0,
                revenue_usd=round(analytics.total_revenue, 2) if analytics else 0.0,
                cac_usd=analytics.blended_cac if analytics else None,
                roas=analytics.blended_roas if analytics else None,
                meta=staged_meta,
                running_experiments=[],
                waiting_experiments=[],
                recent_decisions=[],
            )

        product_id = UUID(str(product_id_raw))
        self._materialize_staged_meta(project, product_id)
        self._ensure_mandate_if_ready(project_id, project, product_id)
        has_execution_opportunity = self._has_eligible_execution_opportunity(
            product_id,
            auto_platforms,
        )
        product = product_intake_service.get_product(product_id)
        analytics = distribution_analytics_service.product_analytics(product_id)
        balance = self._balance.summary(project_id, self._provider_distribution_spend(analytics))
        try:
            autonomy = autonomy_overview_service.get(product_id)
            mandate = autonomy.mandate
        except (KeyError, ValueError):
            autonomy = None
            mandate = None
        connection = paid_provider_connection_service.get_meta(product_id)

        blockers = []
        if not auto_platforms:
            blockers.append("No autonomous execution channel is enabled")
        if not product.reference_links:
            blockers.append("A product destination link is required for acquisition")
        if paid_auto and balance.funded_usd <= 0:
            blockers.append("Growth Balance is not funded")
        elif paid_auto and balance.remaining_acquisition_capacity_usd <= 0:
            blockers.append("Growth Balance has no acquisition capacity remaining")
        if paid_auto and not balance.settlement_ready:
            blockers.append("Paid execution payment path is not ready yet")
        if paid_auto and not guardrails_saved:
            blockers.append("Maximum CAC and autonomous-spend guardrails are not saved")
        elif mandate is None and auto_platforms:
            if not has_execution_opportunity:
                blockers.append(
                    "No eligible execution opportunity has been found yet "
                    "for the enabled Auto channels"
                )
            else:
                blockers.append("Partizan is applying the channel automation policy")
        if (
            DistributionPlatform.INSTAGRAM in auto_platforms
            and connection is None
        ):
            blockers.append("Meta access is not connected")
        if mandate is not None and mandate.status != GrowthMandateStatus.ACTIVE:
            blockers.append(f"Autopilot is {mandate.status.value.lower()}")

        visible_actions = {
            entry.action.id: telegram_group_draft_visible(entry.action.operational_metadata, project_id)
            for entry in getattr(analytics, "experiments", [])
        }

        def action_visible(action_id):
            if not action_id:
                return True
            if action_id not in visible_actions:
                # The current play can disappear while its review draft remains pending.
                action = self._store.get("distribution_action", str(action_id)) or {}
                visible_actions[action_id] = telegram_group_draft_visible(
                    action.get("operational_metadata") or {}, project_id
                )
            return visible_actions[action_id]

        running = (
            []
            if autonomy is None
            else [self._experiment(item) for item in autonomy.running_experiments
                  if action_visible(item.action_id)]
        )
        waiting = (
            []
            if autonomy is None
            else [self._experiment(item) for item in autonomy.waiting_approval
                  if action_visible(item.action_id)]
        )
        decisions = [] if autonomy is None else [
            CustomerAutopilotDecisionView(
                recorded_at=item.recorded_at,
                kind=item.kind.value,
                outcome=item.outcome,
                decision=item.decision,
                reasons=public_growth_reasons(item.reasons),
            )
            for item in autonomy.recent_decisions if action_visible(item.action_id)
        ][:12]
        return CustomerAutopilotOverview(
            project_id=project_id,
            product_id=product_id,
            autopilot_status=mandate.status.value if mandate is not None else "NOT_CONFIGURED",
            setup_complete=not blockers,
            blockers=blockers,
            growth_balance=self._growth_view(balance),
            paid_customers=analytics.total_paid_users,
            revenue_usd=round(analytics.total_revenue, 2),
            cac_usd=analytics.blended_cac,
            roas=analytics.blended_roas,
            meta=CustomerMetaConnectionView(
                connected=connection is not None,
                ad_account_id=connection.ad_account_id if connection else None,
                ad_account_name=(
                    str(project.get("meta_ad_account_name") or "").strip() or None
                ),
                page_id=connection.page_id if connection else None,
                instagram_actor_id=connection.instagram_actor_id if connection else None,
                country_codes=list(connection.country_codes) if connection else [],
            ),
            running_experiments=running,
            waiting_experiments=waiting,
            recent_decisions=decisions,
        )

    def _ensure_mandate_if_ready(
        self,
        project_id: UUID,
        project: dict,
        product_id: UUID,
        *,
        force_update: bool = False,
    ):
        try:
            existing = growth_mandate_service.get(product_id)
        except KeyError:
            existing = None

        auto_platforms = customer_channel_service.autonomous_platforms(project)
        paid_auto = self._has_paid_auto_platform(auto_platforms)
        target_max_cac = project.get("autopilot_target_max_cac")
        if paid_auto and (
            not project.get("autopilot_spend_confirmed") or target_max_cac is None
        ):
            return existing
        if project.get("autopilot_pause_reason") == "CUSTOMER":
            return existing

        if not auto_platforms:
            if existing is not None:
                self._apply_automatic_pause(
                    project_id,
                    project,
                    product_id,
                    reason=self._effective_automatic_pause_reason(project, "CHANNELS"),
                )
                return growth_mandate_service.get(product_id)
            return existing

        product = product_intake_service.get_product(product_id)
        if not product.reference_links:
            return existing
        analytics = distribution_analytics_service.product_analytics(product_id)
        balance = self._balance.summary(project_id, self._provider_distribution_spend(analytics))
        safety_reason: str | None = None
        if (
            DistributionPlatform.INSTAGRAM in auto_platforms
            and paid_provider_connection_service.get_meta(product_id) is None
        ):
            safety_reason = "SETUP"
        elif paid_auto and (
            balance.funded_usd <= 0 or balance.remaining_acquisition_capacity_usd <= 0
        ):
            safety_reason = "FUNDING"
        elif paid_auto and not balance.settlement_ready:
            safety_reason = "FUNDING"
        if safety_reason is not None:
            if existing is not None:
                self._apply_automatic_pause(
                    project_id,
                    project,
                    product_id,
                    reason=self._effective_automatic_pause_reason(project, safety_reason),
                )
                return growth_mandate_service.get(product_id)
            return existing

        if existing is not None and not force_update:
            return existing

        if (
            existing is not None
            and DistributionActionType.PAID_CAMPAIGN in existing.allowed_actions
            and not paid_auto
        ):
            self._pause_paid_execution_surface(
                project_id,
                product_id,
                rail_reason="CHANNELS",
                provider_reason=AUTOPILOT_PROVIDER_PAUSE_REASONS["CHANNELS"],
            )

        distribution = audience_intelligence_service.get(product_id)
        if not any(
            item.platform in auto_platforms
            for item in distribution.opportunities
        ):
            return existing
        try:
            distribution_play_service.get(product_id)
        except KeyError:
            distribution_play_service.generate(product, distribution)

        allowed_actions: list[DistributionActionType] = []
        if paid_auto:
            allowed_actions.append(DistributionActionType.PAID_CAMPAIGN)
        if DistributionPlatform.TELEGRAM in auto_platforms:
            allowed_actions.extend(
                [
                    DistributionActionType.COMMENT,
                    DistributionActionType.REPLY,
                    DistributionActionType.STANDALONE_POST,
                ]
            )

        if paid_auto:
            total_cap = round(balance.acquisition_capacity_usd, 2)
            remaining = round(balance.remaining_acquisition_capacity_usd, 2)
            per_experiment = round(min(remaining, max(1.0, total_cap * 0.20)), 2)
            daily = round(min(remaining, max(per_experiment, total_cap / 7)), 2)
        else:
            execution_fee = self._telegram_execution_fee_usd()
            if getattr(balance, "spendable_usd", balance.available_usd) < execution_fee:
                return existing
            limit = getattr(balance, "launch_limit_usd", None)
            total_cap = round(min(balance.funded_usd, limit) if limit is not None else balance.funded_usd, 6)
            per_experiment = execution_fee
            daily = total_cap

        mandate = growth_mandate_service.upsert(
            product_id,
            GrowthMandateUpsertRequest(
                total_budget_cap=total_cap,
                target_max_cac=(
                    float(target_max_cac) if target_max_cac is not None else None
                ),
                max_autonomous_spend_per_experiment=per_experiment,
                max_autonomous_spend_per_day=daily,
                max_concurrent_running_experiments=2,
                allowed_platforms=auto_platforms,
                allowed_actions=allowed_actions,
                autonomous_prepare=True,
                autonomous_approve=paid_auto or telegram_review_policy(project) == "AUTOMATIC",
                autonomous_paid_activation=paid_auto,
                approval_threshold=None,
            ),
        )

        current_pause_reason = str(project.get("autopilot_pause_reason") or "") or None
        if (
            not paid_auto
            and current_pause_reason in AUTOPILOT_AUTOMATIC_PAUSE_REASONS
        ):
            return self._activate(project, product_id, mandate)
        previous = dict(project)
        if current_pause_reason not in AUTOPILOT_AUTOMATIC_PAUSE_REASONS:
            project["autopilot_pause_reason"] = None
        self._persist(project, previous)
        return mandate

    def _apply_automatic_pause(
        self,
        project_id: UUID,
        project: dict,
        product_id: UUID,
        *,
        reason: str,
    ) -> None:
        if reason not in AUTOPILOT_AUTOMATIC_PAUSE_REASONS:
            raise ValueError("Unsupported automatic Autopilot pause reason")
        paid_mandate = self._mandate_includes_paid(product_id)
        pause_failed = False
        previous = dict(project)
        project["autopilot_pause_reason"] = reason
        try:
            growth_mandate_service.set_status(product_id, GrowthMandateStatus.PAUSED)
        except (KeyError, RuntimeError, ValueError):
            pause_failed = True
        if paid_mandate:
            self._pause_paid_execution_surface(
                project_id,
                product_id,
                rail_reason=reason,
                provider_reason=AUTOPILOT_PROVIDER_PAUSE_REASONS[reason],
            )
        try:
            self._persist(project, previous)
        except RuntimeError:
            pause_failed = True
        if pause_failed:
            if paid_mandate:
                raise ValueError(
                    "Autopilot safety pause is fail-closed, but paid provider state "
                    "requires reconciliation"
                )
            raise ValueError("Autopilot safety pause could not be confirmed")

    def _pause_paid_execution_surface(
        self,
        project_id: UUID,
        product_id: UUID,
        *,
        rail_reason: str,
        provider_reason: str,
    ) -> None:
        pause_failed = False
        try:
            self._balance.pause_rail(project_id, rail_reason)
        except (KeyError, RuntimeError, ValueError):
            pause_failed = True
        try:
            provider_pause = customer_paid_campaign_lifecycle_service.pause_product(
                product_id,
                reason=provider_reason,
            )
        except (KeyError, RuntimeError, ValueError):
            provider_pause = None
            pause_failed = True
        if provider_pause is not None and provider_pause.requires_reconciliation:
            pause_failed = True
        if pause_failed:
            raise ValueError(
                "Paid execution could not be confirmed paused; reconciliation is required"
            )

    @staticmethod
    def _mandate_includes_paid(product_id: UUID) -> bool:
        try:
            mandate = growth_mandate_service.get(product_id)
        except KeyError:
            return False
        allowed_actions = getattr(mandate, "allowed_actions", None)
        if allowed_actions is None:
            # Legacy/test snapshots without action metadata are treated as paid
            # so provider pause remains fail-closed.
            return True
        return DistributionActionType.PAID_CAMPAIGN in allowed_actions

    @staticmethod
    def _has_eligible_execution_opportunity(
        product_id: UUID,
        auto_platforms: list[DistributionPlatform],
    ) -> bool:
        if not auto_platforms:
            return False
        try:
            distribution = audience_intelligence_service.get(product_id)
        except KeyError:
            return False
        return any(
            item.platform in auto_platforms
            for item in distribution.opportunities
        )

    @staticmethod
    def _has_paid_auto_platform(
        auto_platforms: list[DistributionPlatform],
    ) -> bool:
        return any(
            platform in {DistributionPlatform.INSTAGRAM, DistributionPlatform.TIKTOK}
            for platform in auto_platforms
        )

    @staticmethod
    def _effective_automatic_pause_reason(project: dict, fallback: str) -> str:
        current = str(project.get("autopilot_pause_reason") or "")
        if current in AUTOPILOT_AUTOMATIC_PAUSE_REASONS:
            return current
        return fallback

    @staticmethod
    def _provider_pause_reason(project_pause_reason: str | None) -> str | None:
        if project_pause_reason is None:
            return None
        return AUTOPILOT_PROVIDER_PAUSE_REASONS.get(project_pause_reason)

    def _materialize_staged_meta(self, project: dict, product_id: UUID):
        existing = paid_provider_connection_service.get_meta(product_id)
        if existing is not None and existing.account_mode == MetaAccountMode.PARTIZAN_MANAGED:
            return existing
        staged = project.get(STAGED_META_CONNECTION_KEY)
        if not isinstance(staged, dict):
            return existing
        connection = paid_provider_connection_service.upsert_customer_meta(
            product_id,
            PaidProviderConnectionCreateRequest(
                ad_account_id=str(staged["ad_account_id"]),
                page_id=str(staged["page_id"]),
                instagram_actor_id=(
                    str(staged["instagram_actor_id"])
                    if staged.get("instagram_actor_id")
                    else None
                ),
                access_token_env=str(staged["access_token_env"]),
                api_version=str(staged["api_version"]),
                country_codes=[str(code) for code in staged.get("country_codes", [])],
                default_image_url=None,
            ),
        )
        previous = dict(project)
        project.pop(STAGED_META_CONNECTION_KEY, None)
        self._persist(project, previous)
        return connection

    @staticmethod
    def _staged_meta_view(project: dict) -> CustomerMetaConnectionView:
        staged = project.get(STAGED_META_CONNECTION_KEY)
        if not isinstance(staged, dict):
            return CustomerMetaConnectionView(connected=False)
        return CustomerMetaConnectionView(
            connected=True,
            ad_account_id=str(staged.get("ad_account_id") or "") or None,
            ad_account_name=(
                str(project.get("meta_ad_account_name") or "").strip() or None
            ),
            page_id=str(staged.get("page_id") or "") or None,
            instagram_actor_id=(
                str(staged.get("instagram_actor_id"))
                if staged.get("instagram_actor_id")
                else None
            ),
            country_codes=[str(code) for code in staged.get("country_codes", [])],
        )

    @staticmethod
    def _require_researched_product(project: dict) -> UUID:
        product_id_raw = project.get("product_id")
        if project.get("research_state") != "READY" or not product_id_raw:
            raise ValueError("Partizan must finish internal acquisition research first")
        return UUID(str(product_id_raw))

    @staticmethod
    def _require_paid_destination(product_id: UUID):
        product = product_intake_service.get_product(product_id)
        if not product.reference_links:
            raise ValueError("Add a website or landing page before starting paid Autopilot")
        return product

    @staticmethod
    def _require_acquisition_destination(product_id: UUID):
        product = product_intake_service.get_product(product_id)
        if not product.reference_links:
            raise ValueError("Add a product destination link before starting Autopilot")
        return product

    @staticmethod
    def _growth_view(balance: GrowthBalanceSummary) -> CustomerGrowthBalanceView:
        return CustomerGrowthBalanceView(
            funded_usd=balance.funded_usd,
            acquisition_spend_usd=balance.acquisition_spend_usd,
            management_fee_pct=balance.management_fee_pct,
            management_fee_usd=balance.management_fee_usd,
            execution_fee_usd=balance.execution_fee_usd,
            used_usd=balance.used_usd,
            available_usd=balance.available_usd,
            reserved_usd=getattr(balance, "reserved_usd", 0.0),
            launch_limit_usd=getattr(balance, "launch_limit_usd", None),
            launch_limit_remaining_usd=getattr(balance, "launch_limit_remaining_usd", None),
            spendable_usd=getattr(balance, "spendable_usd", balance.available_usd),
            provider_excess_usd=getattr(balance, "provider_excess_usd", 0.0),
            launch_limit_reconciliation_required=getattr(
                balance, "launch_limit_reconciliation_required", False
            ),
            acquisition_capacity_usd=balance.acquisition_capacity_usd,
            remaining_acquisition_capacity_usd=balance.remaining_acquisition_capacity_usd,
            settlement_ready=balance.settlement_ready,
            settlement_status=balance.settlement_status,
        )

    @staticmethod
    def _provider_distribution_spend(analytics) -> float:
        costs = getattr(analytics, "total_costs", None)
        if costs is not None and hasattr(costs, "distribution_spend"):
            return float(costs.distribution_spend)
        return float(getattr(analytics, "total_spend", 0.0) or 0.0)

    @staticmethod
    def _telegram_execution_fee_usd() -> float:
        return float(get_settings().partizan_telegram_execution_fee_usd)

    @staticmethod
    def _experiment(item) -> CustomerAutopilotExperimentView:
        return CustomerAutopilotExperimentView(
            experiment_id=item.experiment_id,
            platform=item.platform,
            action_type=item.action_type,
            status=item.experiment_status,
            action_status=item.action_status,
            budget_cap=item.budget_cap,
        )

    def _load(self, project_id: UUID) -> dict | None:
        return self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))

    def _activate(
        self, project: dict, product_id: UUID, mandate: GrowthMandateView | None,
    ) -> GrowthMandateView:
        """Serialize Telegram activation with the owner’s destination correction."""
        if project.get("project_type") != "TELEGRAM_COMMUNITY":
            active = growth_mandate_service.set_status(product_id, GrowthMandateStatus.ACTIVE)
            previous = dict(project)
            project["autopilot_pause_reason"] = None
            self._persist(project, previous)
            return active
        current = self._store.get(GROWTH_MANDATE_NAMESPACE, str(product_id))
        if (
            self._require_researched_product(project) != product_id
            or mandate is None or mandate.product_id != product_id
            or mandate.status == GrowthMandateStatus.REVOKED
            or current is None or GrowthMandateView.model_validate(current) != mandate
        ):
            raise ValueError("Growth mandate changed before activation")
        now = datetime.now(UTC)
        active = mandate
        if mandate.status != GrowthMandateStatus.ACTIVE:
            active = mandate.model_copy(update={
                "status": GrowthMandateStatus.ACTIVE, "version": mandate.version + 1, "updated_at": now,
            })
        updated = {**project, "autopilot_pause_reason": None, "updated_at": now.isoformat()}
        if not self._store.replace_snapshots([
            (CUSTOMER_PROJECT_NAMESPACE, project["id"], project, updated),
            (GROWTH_MANDATE_NAMESPACE, str(product_id), current, active.model_dump(mode="json")),
        ]):
            raise ValueError("Project or mandate changed during activation")
        project.update(updated)
        return active

    def _persist(self, project: dict, previous: dict) -> None:
        project["updated_at"] = datetime.now(UTC).isoformat()
        if previous.get("project_type") == "TELEGRAM_COMMUNITY":
            if not self._store.compare_and_swap(CUSTOMER_PROJECT_NAMESPACE, project["id"], previous, project):
                raise RuntimeError("Telegram project changed during Autopilot update")
            return
        self._store.put(CUSTOMER_PROJECT_NAMESPACE, project["id"], project)


customer_autopilot_service = CustomerAutopilotService()
