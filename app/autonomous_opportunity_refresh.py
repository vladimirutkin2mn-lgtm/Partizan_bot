from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import UUID

from app import telegram_search_ab as ab
from app.audience_intelligence_service import (
    InMemoryAudienceIntelligenceService,
    audience_intelligence_service,
)
from app.autonomy_schemas import GrowthMandateStatus, GrowthMandateView
from app.autonomy_service import GROWTH_MANDATE_NAMESPACE
from app.customer_live_opportunities import (
    CUSTOMER_LIVE_OPPORTUNITY_NAMESPACE,
    CUSTOMER_PROJECT_NAMESPACE,
    customer_live_opportunity_service,
)
from app.customer_telegram_communities import (
    CustomerTelegramCommunityService,
    public_telegram_url,
    telegram_handle,
    timestamp,
)
from app.database_advisory_lock import runtime_advisory_lock
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_play_service import distribution_play_service
from app.distribution_types import DistributionActionType, DistributionPlatform, OpportunityKind
from app.icp_service import icp_service
from app.product_intake import product_intake_service
from app.reviewed_product_change import reviewed_product_mandate
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import ICPGenerationResponse, ProductProfileView
from app.telegram_autonomous_membership_recovery import (
    TelegramAutonomousJoinBlocked,
    TelegramAutonomousMembershipRecovery,
)
from app.telegram_channel_discovery_window import channel_window
from app.telegram_channel_review import restore_channel_comments
from app.telegram_client_governance import (
    CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE,
    TelegramAutomationStatus,
)
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_discovery_stage_queue import (
    TelegramDiscoveryStageQueue,
    capture_telegram_rounds,
    searxng_diagnostics,
)
from app.telegram_discovery_strategy import (
    MAX_ADAPTIVE_DISCOVERY_ROUNDS,
    TARGET_READY_TELEGRAM_OPPORTUNITIES,
)
from app.telegram_group_discovery import (
    MovedGroupTarget,
    choose_manual_group_targets,
    explain_group_drafts,
    moved_group_target,
)
from app.telegram_group_draft_history import group_is_reserved, pending_group_review_scopes
from app.telegram_group_format import latest_group_message
from app.telegram_group_suitability import group_suitability
from app.telegram_native_flood_wait import research_flood_wait_until
from app.telegram_opportunity_preflight import (
    TelegramOpportunityPreflightResult,
    TelegramOpportunityPreflightService,
    telegram_opportunity_preflight_service,
)
from app.telegram_paid_messages import star_amount
from app.telegram_participation_target import TelegramParticipationMode, latest_linked_comment_target
from app.telegram_previous_group_drafts import restore_group_reviews
from app.telegram_processed_targets import (
    telegram_target_dispositions,
    telegram_target_key,
    telegram_target_keys,
    telegram_target_peer,
)
from app.telegram_public_post_links import canonical_public_post
from app.telegram_publication_language import project_languages
from app.telegram_search_languages import search_languages, usable_hint
from app.telegram_search_requests import (
    RECEIPT_NAMESPACE,
    REFRESH_NAMESPACE,
    REQUEST_NAMESPACE,
    SEARCH_LOCK,
    TelegramSearchRequests,
)
from app.telegram_search_shadow import eligible_peers, finish_adaptive, initial_binding, observe_adaptive
from app.telegram_search_surfaces import missing_surfaces, target_language_allowed
from app.telegram_searxng import scheduled_scope
from app.telegram_sender_formats import reconcile_reviewed_sender
from app.telegram_target_selection import SelectionTrace, TelegramTargetSelection, plan_blocker, selection_row
from app.workspace_llm_attribution import is_scheduled_workspace_work, scheduled_workspace_llm_cost_context

AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE = REFRESH_NAMESPACE
DISTRIBUTION_LEARNING_NAMESPACE = "distribution_learning_entry"
DEFAULT_AUTONOMOUS_DISCOVERY_INTERVAL_SECONDS = 6 * 60 * 60
MIN_AUTONOMOUS_DISCOVERY_INTERVAL_SECONDS = 15 * 60
AUTONOMOUS_DISCOVERY_RETRY_BASE_SECONDS = 15 * 60
AUTONOMOUS_DISCOVERY_RETRY_MAX_SECONDS = 6 * 60 * 60
AUTONOMOUS_DISCOVERY_RETRY_MAX_EXPONENT = 5

_LIVE_MODE_BY_KIND = {
    "COMMENT": TelegramParticipationMode.CHANNEL_COMMENT.value,
    "CHANNEL": TelegramParticipationMode.CHANNEL_COMMENT.value,
    "REPLY": TelegramParticipationMode.GROUP_REPLY.value,
    "STANDALONE_POST": TelegramParticipationMode.STANDALONE_POST.value,
}

_CAPABILITY_BY_MODE = {
    TelegramParticipationMode.CHANNEL_COMMENT.value: "comment",
    TelegramParticipationMode.GROUP_REPLY.value: "reply",
    TelegramParticipationMode.STANDALONE_POST.value: "standalone_post",
}

_COMPLETED_SEARCH_FIELDS = (
    "manual_search",
    "product_id",
    "telegram_target_selection",
    "telegram_channel_window",
    "telegram_group_membership",
    "attempted_at",
    "last_success_at",
    "adaptive_stop_reason",
    "adaptive_hypothesis_count",
    "adaptive_proposed_hypothesis_count",
    "telegram_draftable_target_count",
    "telegram_round_ids",
    "telegram_play_ids",
    "telegram_preflight_current_ready",
    "telegram_preflight_project_id",
    "telegram_preflight_checked",
    "telegram_preflight_ready",
    "telegram_preflight_join_required",
    "telegram_preflight_excluded",
    "telegram_preflight_blocked",
    "telegram_preflight_check_failed",
    "telegram_preflight_other",
)


def completed_refresh_evidence(refresh: dict | None) -> dict | None:
    """Keep the saved evidence for a completed run separate from failed retries."""
    if not refresh:
        return None
    status = refresh.get("status")
    if status == "REFRESHED":
        saved = refresh
    elif status == "FAILED":
        saved = refresh.get("last_completed_search")
    else:
        return None
    if (
        not isinstance(saved, dict)
        or not saved.get("attempted_at")
        or not saved.get("last_success_at")
        or saved["last_success_at"] != refresh.get("last_success_at")
    ):
        return None
    return {field: saved[field] for field in _COMPLETED_SEARCH_FIELDS if field in saved}


@dataclass
class _RefreshPreflight:
    """One product refresh. Keep observed evidence separate from the current round's targets."""

    publisher: tuple[UUID, str, str] | None = None
    checked: dict[str, tuple[TelegramOpportunityPreflightResult, str]] = field(default_factory=dict)
    current: dict[str, TelegramOpportunityPreflightResult] = field(default_factory=dict)
    selection: TelegramTargetSelection | None = None
    eligible_channel_peers: set[int] = field(default_factory=set)
    measure_communities: bool = False
    shadow_peers: tuple[set[int | None], set[int | None]] | None = None
    contextual_replies: dict[str, str] = field(default_factory=dict)
    group_evidence: dict[UUID, tuple[str, int | None]] = field(default_factory=dict)
    checked_messages: dict[str, tuple[int, str]] = field(default_factory=dict)
    retried_groups: dict[int, MovedGroupTarget | None] = field(default_factory=dict)
    channel_posts: dict[str, str | None] = field(default_factory=dict)

    def surface_gaps(self, mandate) -> tuple[str, ...]:
        if self.selection is None:
            return ()
        # A partial mandate cannot establish that either format is enabled.
        return missing_surfaces(
            getattr(mandate, "allowed_actions", ()) or (),
            self.selection.draftable_channels, self.selection.draftable_groups,
        )

    def bind(self, publisher: tuple[UUID, str, str] | None) -> None:
        if self.publisher != publisher:
            self.publisher = publisher
            self.checked.clear()
            self.checked_messages.clear()
            self.retried_groups = dict.fromkeys(self.retried_groups)
            self.current.clear()
            self.selection = None
            self.eligible_channel_peers.clear()
            self.shadow_peers = None


class AutonomousOpportunityRefreshService:
    """Periodically refresh execution opportunities for active autonomous products.

    Discovery reads public evidence and refreshes Distribution Plays. Ordinary calls do
    not mutate Telegram. The recurring worker may explicitly request a separate,
    opted-in membership check before and during discovery. This service never sends content.

    The refresh is adaptive: after the first discovery pass it checks explicit Telegram
    participation targets with the connected customer account. If fewer than the target
    number are READY, it creates new search hypotheses from ICP alternatives, product
    audience context, failed preflight outcomes and prior growth learning, then runs
    another bounded Telegram-only discovery round.
    """

    def __init__(
        self,
        *,
        store: RuntimeStateStore | None = None,
        audience_service: InMemoryAudienceIntelligenceService | None = None,
        telegram_preflight_service: TelegramOpportunityPreflightService | None = None,
        telegram_membership_service: TelegramAutonomousMembershipRecovery | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._audience_service = audience_service or audience_intelligence_service
        self._restrictions = TelegramCommunityRestrictionMemory(self._store)
        self._telegram_preflight = (
            telegram_preflight_service or telegram_opportunity_preflight_service
        )
        self._telegram_membership = telegram_membership_service or TelegramAutonomousMembershipRecovery(
            self._store, preflight=self._telegram_preflight,
        )

    async def run_once(
        self,
        *,
        product_id: UUID | None = None,
        interval_seconds: int = DEFAULT_AUTONOMOUS_DISCOVERY_INTERVAL_SECONDS,
        prepare_group_memberships: bool = False,
        prospect_telegram: bool = False,
        force: bool = False,
    ) -> list[dict]:
        if interval_seconds < MIN_AUTONOMOUS_DISCOVERY_INTERVAL_SECONDS:
            raise ValueError(
                "autonomous opportunity refresh interval must be at least 900 seconds"
            )

        results: list[dict] = []
        recurring = product_id is None and not force
        for candidate in self._candidate_mandates(product_id):
            results.append(await self._refresh_product(
                candidate, interval_seconds=interval_seconds, force=force,
                prepare_group_memberships=recurring and prepare_group_memberships,
                prospect_telegram=recurring and prospect_telegram,
            ))
        return results

    def _require_reviewed_revision(
        self, project_id: UUID, candidate: GrowthMandateView, product: ProductProfileView,
        *, generating: bool,
    ) -> None:
        """Only a confirmed change to an existing, active project may trigger paid ICP work."""
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) or {}
        if (
            reviewed_product_mandate(
                self._store, project_id, project, expected=product, require_refresh_marker=generating,
            ) != candidate
            or not TelegramSearchRequests(self._store).discovery_allowed(
                project_id, product.id, now=datetime.now(UTC),
            )
        ):
            raise ValueError("TELEGRAM_DISCOVERY_NOT_AUTHORIZED")

    async def _search_segments(
        self, project_id: UUID | None, candidate: GrowthMandateView, product: ProductProfileView,
        *, recurring: bool,
    ) -> ICPGenerationResponse:
        try:
            icps = icp_service.get(candidate.product_id)
        except KeyError:
            # Never bootstrap an unresearched project, a CLI check or a forced run.
            if not recurring or not is_scheduled_workspace_work() or project_id is None:
                raise
            self._require_reviewed_revision(project_id, candidate, product, generating=True)
            with scheduled_workspace_llm_cost_context(self._store, product.id):
                icps = await icp_service.get_or_generate(product)
            # A parallel edit or pause must stop the search before any membership work.
            self._require_reviewed_revision(project_id, candidate, product, generating=True)
        else:
            project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) if project_id else None
            if (
                not project or not project.get("research_requires_refresh")
                or project.get("research_state") != "NOT_STARTED"
            ):
                return icps
            # Another process may have completed ICP work while permission was being withdrawn.
            self._require_reviewed_revision(project_id, candidate, product, generating=False)
        if (
            icps.product_id != product.id or icps.product_revision_id != product.revision_id
            or not icps.icps or any(item.product_id != product.id for item in icps.icps)
        ):
            raise ValueError("TELEGRAM_PRODUCT_SEGMENTS_MISMATCH")
        return icps

    async def _refresh_product(
        self, candidate: GrowthMandateView, *, interval_seconds: int, force: bool,
        prepare_group_memberships: bool, prospect_telegram: bool,
    ) -> dict:
        key = str(candidate.product_id)
        requests = TelegramSearchRequests(self._store)
        with runtime_advisory_lock(self._store, SEARCH_LOCK, key) as acquired:
            if not acquired:
                return {"product_id": key, "status": "NOT_DUE", "reason": "SEARCH_IN_PROGRESS"}
            now = datetime.now(UTC)
            previous = self._store.get(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, key)
            due = self._due(previous, now=now, interval_seconds=interval_seconds, force=force)
            # Only the ordinary recurring worker may consume a workspace request.
            # When the timer has fired, one regular pass satisfies both triggers.
            consume_requests = prepare_group_memberships and prospect_telegram
            request = requests.claim(candidate, now) if consume_requests else None
            if not due and not request:
                return {
                    "product_id": key, "status": "NOT_DUE",
                    "reason": "PERSISTENT_RETRY_BACKOFF" if previous.get(
                        "status"
                    ) == "FAILED" else "NORMAL_DISCOVERY_INTERVAL",
                    "next_attempt_at": previous.get("next_attempt_at"),
                    "last_success_at": previous.get("last_success_at"),
                }
            if not due:
                prepare_group_memberships = request["binding"]["joins"]

            started_at = datetime.now(UTC)
            adaptive_rounds = 1
            adaptive_stop_reason = "NO_PUBLISHER_PROJECT"
            proposed_hints: set[str] = set()
            attempted_hints: set[str] = set()
            telegram_rounds: list[str] = []
            draftable_count = 0
            membership: dict[str, int] | None = None
            discovery_options = {}
            experiment = None
            incomplete_search = False
            try:
                product = product_intake_service.get_product(candidate.product_id)
                project_id = self._project_id_for_product(candidate.product_id)
                if not due and str(project_id) != request["binding"]["project_id"]:
                    requests.finish(key, request, "CANCELLED", datetime.now(UTC))
                    return {"product_id": key, "status": "NOT_DUE", "reason": "PROJECT_CHANGED"}
                if project_id:
                    experiment = ab.begin(
                        self._store, candidate, str(project_id), started_at,
                        scheduled=bool(consume_requests and due and not request and not force),
                    )
                shadow_binding = None
                if consume_requests and due and not request and project_id:
                    shadow_binding = initial_binding(self._store, candidate, str(project_id), started_at)
                icps = await self._search_segments(
                    project_id, candidate, product, recurring=consume_requests and not experiment,
                )
                web_scope = None
                if consume_requests:
                    try:
                        web_scope = scheduled_scope(self._store, product.id, project_id, started_at)
                    except Exception as exc:
                        logging.getLogger(__name__).warning("Web scope unavailable (%s)", type(exc).__name__)
                if (
                    prepare_group_memberships and not experiment
                    and project_id is not None
                    and candidate.autonomous_prepare
                    and {DistributionActionType.STANDALONE_POST, DistributionActionType.COMMENT}.intersection(
                        candidate.allowed_actions
                    )
                ):
                    visited: set[str] = set()
                    membership = await self._prepare_saved_memberships_for_review(
                        project_id, candidate.product_id, candidate.allowed_actions, seen=visited,
                    ) or {}
                    if (DistributionActionType.STANDALONE_POST in candidate.allowed_actions
                            and isinstance(self._audience_service, InMemoryAudienceIntelligenceService)):
                        discovery_options["prepare_telegram_groups"] = partial(
                            self._join_newly_checked_groups, project_id, candidate,
                            started_at, visited, membership,
                        )
                with (
                    ab.dispatch(self._store, experiment),
                    scheduled_workspace_llm_cost_context(self._store, product.id),
                    capture_telegram_rounds(product.id, telegram_rounds),
                ):
                    distribution = await self._audience_service.discover(product, icps, **discovery_options)

                if attempted := self._attempted_hypothesis(distribution):
                    attempted_hints.add(attempted)

                if project_id is not None:
                    reconcile_reviewed_sender(self._store, project_id, product, candidate)
                planning_inputs = {
                    "identities": distribution_control_plane_service.list_identities(),
                    "community_policies": distribution_control_plane_service.list_policies(),
                    "campaign_slots": distribution_control_plane_service.list_campaign_slots(),
                }
                observation = None
                preflight = _RefreshPreflight(
                    measure_communities=bool(experiment or (shadow_binding and shadow_binding.expansion)),
                )
                if project_id is not None:
                    with ab.dispatch(self._store, experiment):
                        distribution = await self._check_round(project_id, candidate, distribution, preflight)
                    draftable_count = self._draftable_count(
                        product, candidate, distribution, preflight, planning_inputs,
                    )
                    gaps = preflight.surface_gaps(candidate)
                    adaptive_stop_reason = "TARGET_READY_REACHED"

                    discover_with_hints = getattr(
                        self._audience_service,
                        "discover_with_hints",
                        None,
                    )
                    if shadow_binding and callable(discover_with_hints):
                        observation = observe_adaptive(
                            self._store, key, str(project_id), preflight.selection, datetime.now(UTC),
                            shadow_binding,
                        )
                    variant_b = bool(experiment and experiment.arm == "B")
                    while (
                        (draftable_count < TARGET_READY_TELEGRAM_OPPORTUNITIES or gaps
                         or (variant_b and adaptive_rounds == 1))
                        and (not variant_b or ab.expanding(self._store, experiment, datetime.now(UTC)))
                        and adaptive_rounds < MAX_ADAPTIVE_DISCOVERY_ROUNDS
                        and callable(discover_with_hints)
                    ):
                        next_round = adaptive_rounds + 1
                        hints = self._adaptive_discovery_hints(
                            product=product,
                            icps=icps,
                            product_id=candidate.product_id,
                            preflight_by_url=preflight.current,
                            round_number=next_round,
                        )
                        hints = [
                            hint
                            for hint in hints
                            if self._normalized_hint(hint) not in proposed_hints
                        ]
                        if not hints:
                            adaptive_stop_reason = "NO_NEW_HYPOTHESES"
                            break

                        # Apply the topic filter before the four-hint limit. If none
                        # survive, the adapter can still try an ordinary topic for
                        # this deficit without claiming an invalid hint as a query.
                        selected_hints = ([hint for hint in hints if usable_hint(hint)] or hints)[:4]
                        if isinstance(self._audience_service, InMemoryAudienceIntelligenceService):
                            discovery_options["telegram_surface_gaps"] = (
                                ab.surfaces(self._store, experiment) if variant_b and not gaps else gaps
                            )
                        proposed_hints.update(
                            self._normalized_hint(hint) for hint in selected_hints
                        )
                        with (
                            ab.dispatch(self._store, experiment),
                            scheduled_workspace_llm_cost_context(self._store, product.id),
                            capture_telegram_rounds(product.id, telegram_rounds),
                        ):
                            distribution = await discover_with_hints(
                                product,
                                icps,
                                telegram_hints=selected_hints,
                                merge_existing=True,
                                **discovery_options,
                            )
                        if attempted := self._attempted_hypothesis(distribution):
                            attempted_hints.add(attempted)
                        adaptive_rounds = next_round

                        with ab.dispatch(self._store, experiment):
                            distribution = await self._check_round(
                                project_id, candidate, distribution, preflight,
                            )

                        draftable_count = self._draftable_count(
                            product, candidate, distribution, preflight, planning_inputs,
                        )
                        gaps = preflight.surface_gaps(candidate)
                    if draftable_count >= TARGET_READY_TELEGRAM_OPPORTUNITIES and not gaps:
                        adaptive_stop_reason = "TARGET_READY_REACHED"
                    elif adaptive_rounds >= MAX_ADAPTIVE_DISCOVERY_ROUNDS:
                        adaptive_stop_reason = "ROUND_BUDGET_EXHAUSTED"
                    elif not callable(discover_with_hints):
                        adaptive_stop_reason = "ADAPTIVE_DISCOVERY_UNAVAILABLE"

                    # If the first pass found no new hints, a full registry can still
                    # hide a shortage of writable posts. Use the same optional free
                    # prospecting path as for a full plan, never after an adaptive pass.
                    if (prospect_telegram and adaptive_rounds == 1
                            and (not variant_b or ab.expanding(self._store, experiment, datetime.now(UTC)))):
                        prospect = getattr(self._audience_service, "prospect_telegram", None)
                        if callable(prospect):
                            try:
                                with ab.dispatch(self._store, experiment):
                                    if isinstance(self._audience_service,
                                                  InMemoryAudienceIntelligenceService):
                                        await prospect(product, icps, telegram_surface_gaps=gaps)
                                    else:
                                        await prospect(product, icps)
                            except Exception as exc:
                                incomplete_search = True
                                logging.getLogger(__name__).warning(
                                    "Scheduled Telegram prospecting failed (%s)", type(exc).__name__
                                )

                ab.require_live(self._store, experiment)
                plays = distribution_play_service.generate(
                    product,
                    distribution,
                    allow_empty_refresh=project_id is not None,
                    **planning_inputs,
                )
            except Exception as exc:
                # Discovery failures must not disable the existing portfolio. Persist a
                # safe diagnostic and allow the normal autonomous sweep to continue using
                # the last known-good plays.
                failed_at = datetime.now(UTC)
                consecutive_failures = (
                    max(0, int(previous.get("consecutive_failures") or 0)) + 1
                    if previous and previous.get("status") == "FAILED"
                    else 1
                )
                retry_delay_seconds = self._failure_retry_delay(consecutive_failures)
                record = {
                    "product_id": str(candidate.product_id),
                    "status": "FAILED",
                    "error_type": type(exc).__name__,
                    "consecutive_failures": consecutive_failures,
                    "retry_delay_seconds": retry_delay_seconds,
                    "next_attempt_at": (
                        failed_at + timedelta(seconds=retry_delay_seconds)
                    ).isoformat(),
                    "attempted_at": started_at.isoformat(),
                    "last_success_at": previous.get("last_success_at") if previous else None,
                    "updated_at": failed_at.isoformat(),
                }
                if membership:
                    record["telegram_group_membership"] = membership
                if last_completed := completed_refresh_evidence(previous):
                    record["last_completed_search"] = last_completed
                if request:
                    # An extra failure has its own cooldown. Keep the last good
                    # plan, evidence and regular timer intact in that case.
                    requests.finish(key, request, "FAILED", failed_at,
                                    refresh=record if due else None, previous=previous)
                    if not due:
                        record.update(manual_search=True, next_attempt_at=previous.get("next_attempt_at"))
                else:
                    self._store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, key, record)
                return record

            completed_at = datetime.now(UTC)
            statuses = [result.status for result, _ in preflight.checked.values()]
            # A verified tariff blocks the target but is a complete observation for A/B.
            # Keep the original denial on the target and count uncertain prices as failures.
            paid = sum(
                result.status == "PRECHECK_FAILED" and result.reason == "PAID_MESSAGE_REQUIRED"
                and star_amount(result.required_stars) is not None
                for result, _ in preflight.checked.values()
            )
            blocked = sum(status in {"NO_WRITE_ACCESS", "NO_DISCUSSION"} for status in statuses) + paid
            check_failed = statuses.count("PRECHECK_FAILED") - paid
            excluded = sum(status not in {"READY", "JOIN_REQUIRED"} for status in statuses)
            source_retry_at = (
                self._next_source_retry(candidate.product_id, after=started_at, now=completed_at)
                if distribution.opportunity_count == 0
                and (plays is None or plays.ready_count == 0)
                and not statuses
                else None
            )
            regular = completed_at + timedelta(seconds=interval_seconds)
            # The independent web queue may supply addresses while Telegram or
            # the catalog is waiting. Keep their guards, never accelerate LLM work.
            if web_scope and source_retry_at and source_retry_at > regular:
                source_retry_at = None
            next_attempt = source_retry_at or regular
            record = {
                "product_id": str(candidate.product_id),
                "status": "REFRESHED",
                "consecutive_failures": 0,
                "next_attempt_at": next_attempt.isoformat(),
                "next_attempt_reason": (
                    "AWAITING_SOURCE_RETRY" if source_retry_at else "NORMAL_DISCOVERY_INTERVAL"
                ),
                "opportunity_count": distribution.opportunity_count,
                "play_count": plays.play_count if plays else 0,
                "ready_play_count": plays.ready_count if plays else 0,
                "telegram_preflight_project_id": str(project_id) if project_id else None,
                "telegram_preflight_checked": len(statuses),
                "telegram_preflight_ready": statuses.count("READY"),
                "telegram_preflight_current_ready": self._ready_count(preflight.current),
                "telegram_preflight_join_required": statuses.count("JOIN_REQUIRED"),
                "telegram_preflight_excluded": excluded,
                "telegram_preflight_blocked": blocked,
                "telegram_preflight_check_failed": check_failed,
                "telegram_preflight_other": excluded - blocked - check_failed,
                "adaptive_discovery_rounds": adaptive_rounds,
                "adaptive_ready_target": TARGET_READY_TELEGRAM_OPPORTUNITIES,
                "adaptive_stop_reason": adaptive_stop_reason,
                "adaptive_hypothesis_count": len(attempted_hints),
                "adaptive_proposed_hypothesis_count": len(proposed_hints),
                "telegram_draftable_target_count": draftable_count,
                "attempted_at": started_at.isoformat(),
                "last_success_at": completed_at.isoformat(),
                "updated_at": completed_at.isoformat(),
            }
            if experiment:
                record["telegram_ab_window"] = ab.tag(experiment)
            if web_scope:
                record["telegram_searxng_scope"] = web_scope
            if membership:
                record["telegram_group_membership"] = membership
            # Store only references to the exact source rounds and this generation's
            # Telegram plans. A later sweep can reuse a target or rebind an old draft.
            # Neither matching URLs nor nearby timestamps prove draft provenance.
            if project_id is not None:
                if preflight.selection is not None:
                    explain_group_drafts(
                        self._store, candidate.product_id, plays, preflight.selection, record,
                    )
                    record["telegram_target_selection"] = preflight.selection.model_dump(mode="json")
                    if DistributionActionType.COMMENT in (getattr(candidate, "allowed_actions", ()) or ()):
                        try:
                            record["telegram_channel_window"] = channel_window(
                                self._store, candidate.product_id, project_id,
                                completed_refresh_evidence(previous),
                                preflight.eligible_channel_peers, started_at, completed_at,
                            )
                        except Exception:
                            # An optional registry read must not discard a completed search.
                            logging.getLogger(__name__).warning("Telegram channel report unavailable")
                record["telegram_round_ids"] = telegram_rounds
                record["telegram_play_ids"] = [
                    str(play.id) for play in getattr(plays, "plays", ())
                    if play.platform == DistributionPlatform.TELEGRAM
                    and play.product_id == candidate.product_id
                    and play.action_type in {
                        DistributionActionType.COMMENT, DistributionActionType.REPLY,
                        DistributionActionType.STANDALONE_POST,
                    }
                ]
            if not due:
                # A legacy row without an explicit timestamp still has a cadence.
                scheduled_at = timestamp(previous.get("next_attempt_at")) or (
                    timestamp(previous["last_success_at"]) + timedelta(seconds=interval_seconds)
                )
                record.update(manual_search=True, next_attempt_at=scheduled_at.isoformat(),
                              next_attempt_reason="NORMAL_DISCOVERY_INTERVAL")
            if request:
                requests.finish(key, request, "COMPLETED", completed_at, refresh=record,
                                previous=previous, source_retry_at=source_retry_at)
            else:
                self._store.put(AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, key, record)
            if experiment:
                ab.record(self._store, experiment, record, preflight.shadow_peers, completed_at,
                          partial=incomplete_search)
            if observation is not None:
                finish_adaptive(self._store, observation, adaptive_rounds > 1, completed_at,
                                record=record, peers=preflight.shadow_peers)
            if project_id is not None and plays and record["telegram_play_ids"]:
                restore_channel_comments(self._store, project_id, candidate.product_id, preflight, record)
                restore_group_reviews(self._store, project_id, candidate.product_id, record)
            return record

    async def _join_newly_checked_groups(
        self, project_id: UUID, mandate: GrowthMandateView, started_at: datetime,
        visited: set[str], report: dict[str, int],
    ) -> set[str]:
        """Share a per-search ledger across all rounds, including failed checks."""
        joined: set[str] = set()
        counts = await self._prepare_saved_memberships_for_review(
            project_id, mandate.product_id, mandate.allowed_actions,
            seen=visited, checked_since=started_at, newly_joined=joined,
        )
        for key, count in (counts or {}).items():
            report[key] = report.get(key, 0) + count
        return joined

    async def _prepare_saved_memberships_for_review(
        self, project_id: UUID, product_id: UUID, allowed_actions, *,
        seen: set[str] | None = None, checked_since: datetime | None = None,
        newly_joined: set[str] | None = None,
    ) -> dict[str, int] | None:
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) or {}
        authorization = self._store.get(CUSTOMER_TELEGRAM_AUTOMATION_NAMESPACE, str(project_id)) or {}
        if (
            project.get("deleted_at")
            or project.get("archived_at")
            or project.get("autopilot_pause_reason")
            or project.get("status") in {"PAUSED", "ARCHIVED", "DELETED"}
            or str(project.get("product_id")) != str(product_id)
            or (project.get("channel_preferences") or {}).get("TELEGRAM") != "AUTO"
            or (project.get("channel_publisher_modes") or {}).get("TELEGRAM") != "CLIENT_OWNED"
            or authorization.get("status") != TelegramAutomationStatus.ENABLED.value
            or authorization.get("allow_community_joins") is not True
            or authorization.get("paused_at") or authorization.get("revoked_at")
            or research_flood_wait_until(self._store, now=datetime.now(UTC)) is not None
        ):
            return None
        restrictions = TelegramCommunityRestrictionMemory(self._store)
        if restrictions.account_key(project_id) is None:
            return None

        registry = TelegramCommunityRegistry(self._store)
        counts = {"attempted": 0, "joined_and_ready": 0, "already_ready": 0, "blocked": 0}
        seen = seen if seen is not None else set()
        intake = self._store.get("product_intake", str(product_id)) or {}
        languages = search_languages(intake.get("product"))
        for row in registry.list_for_product(product_id):
            channel = row.get("kind") == OpportunityKind.CHANNEL.value
            if channel and checked_since is not None:
                continue
            action = DistributionActionType.COMMENT if channel else DistributionActionType.STANDALONE_POST
            if (row.get("kind") not in {OpportunityKind.CHANNEL.value, OpportunityKind.GROUP.value}
                    or action not in allowed_actions):
                continue
            metadata = registry.hydrate_metadata(row)
            if (
                metadata.get("audience_decision") != "CONFIRMED"
                or metadata.get("native_research_status") != "VERIFIED"
                or (not channel and group_suitability(metadata, languages) != "ELIGIBLE")
            ):
                continue
            if checked_since is not None:
                checked = timestamp(metadata.get("source_checked_at"))
                if not checked or checked < checked_since:
                    continue
            url = public_telegram_url(row.get("url"))
            handle = telegram_handle(url)
            if not handle or url.lower() != f"https://t.me/{handle}" or handle in seen:
                continue
            access = restrictions.latest_access(project_id, handle) or {}
            if access.get("status") != "JOIN_REQUIRED" or restrictions.get(project_id, handle):
                continue
            if channel:
                url = latest_linked_comment_target(metadata, handle)
                if not url:
                    continue
            seen.add(handle)

            # Recovery owns fresh account, entity, rule and permission checks,
            # plus the durable attempt claim. No action has been approved here.
            counts["attempted"] += 1
            try:
                prepare = (
                    self._telegram_membership.prepare_discussion_for_review if channel
                    else self._telegram_membership.prepare_group_for_review
                )
                result = await prepare(
                    project_id=project_id, product_id=product_id, target_url=url,
                )
            except TelegramAutonomousJoinBlocked:
                counts["blocked"] += 1
            else:
                if result == "JOINED_AND_READY":
                    counts["joined_and_ready"] += 1
                    if newly_joined is not None:
                        newly_joined.add(handle)
                elif result == "READY":
                    counts["already_ready"] += 1
                else:
                    raise RuntimeError("Unexpected Telegram membership result")
        return counts if counts["attempted"] else None

    def _adaptive_discovery_hints(
        self,
        *,
        product,
        icps,
        product_id: UUID,
        preflight_by_url: dict[str, TelegramOpportunityPreflightResult],
        round_number: int,
    ) -> list[str]:
        hints: list[str] = []

        hints.extend(self._learning_hints(product_id))

        top_icps = list(getattr(icps, "icps", []) or [])[:3]
        if round_number == 2:
            for icp in top_icps:
                for alternative in list(getattr(icp, "alternatives", []) or [])[:3]:
                    hints.append(str(alternative))
                trigger = str(getattr(icp, "trigger", "") or "").strip()
                if trigger:
                    hints.append(trigger)
            hints.extend(
                str(item)
                for item in list(getattr(product, "known_audience", []) or [])[:3]
            )
        else:
            for icp in top_icps:
                for value in (
                    getattr(icp, "pain", ""),
                    getattr(icp, "desired_outcome", ""),
                    getattr(icp, "description", ""),
                ):
                    value = str(value or "").strip()
                    if value:
                        hints.append(value)
            for value in (
                getattr(product, "problem_or_desire", ""),
                getattr(product, "value_proposition", ""),
            ):
                value = str(value or "").strip()
                if value:
                    hints.append(value)

        statuses = [item.status for item in preflight_by_url.values()]
        if statuses.count("NO_DISCUSSION") >= max(1, statuses.count("READY")):
            for icp in top_icps:
                title = str(getattr(icp, "title", "") or "").strip()
                if title:
                    hints.append(title)
        if statuses.count("NO_WRITE_ACCESS") or statuses.count("JOIN_REQUIRED"):
            for icp in top_icps:
                trigger = str(getattr(icp, "trigger", "") or "").strip()
                if trigger:
                    hints.append(trigger)

        return self._dedupe_hints(hints)

    def _learning_hints(self, product_id: UUID) -> list[str]:
        """Use matching audience terms only. Venue titles can include street addresses."""
        positive_rows: list[dict] = []
        negative_opportunity_ids: set[str] = set()
        for row in self._store.list_namespace(DISTRIBUTION_LEARNING_NAMESPACE):
            if str(row.get("product_id") or "") != str(product_id):
                continue
            if str(row.get("platform") or "").upper() != "TELEGRAM":
                continue
            opportunity_id = str(row.get("opportunity_id") or "")
            action = str(row.get("action") or "").upper()
            paid_users = int(row.get("paid_users") or 0)
            replies = int(row.get("replies") or 0)
            removals = int(row.get("removals") or 0)
            # A budget stop or old unverified conversion decision says nothing
            # about audience fit. Only direct community feedback is useful here.
            if row.get("action_type") not in {"PAID_CAMPAIGN", "OUTREACH_EMAIL"}:
                action, paid_users = "", 0
                row = {**row, "paid_users": None}
            if action == "STOP" or removals > 0:
                if opportunity_id:
                    negative_opportunity_ids.add(opportunity_id)
                continue
            if action in {"SCALE", "CONTINUE"} or paid_users > 0 or replies > 0:
                positive_rows.append(row)

        positive_rows.sort(
            key=lambda row: (
                int(row.get("paid_users") or 0),
                int(row.get("replies") or 0),
                str(row.get("created_at") or ""),
            ),
            reverse=True,
        )

        hints: list[str] = []
        for row in positive_rows[:8]:
            opportunity_id = str(row.get("opportunity_id") or "")
            if not opportunity_id or opportunity_id in negative_opportunity_ids:
                continue
            try:
                opportunity = self._audience_service.find_opportunity(opportunity_id)
            except (KeyError, TypeError, ValueError):
                continue
            metadata = opportunity.metadata if isinstance(opportunity.metadata, dict) else {}
            signals = metadata.get("research_signals")
            if isinstance(signals, dict):
                matched = [
                    str(item).strip()
                    for item in list(signals.get("matched_terms") or [])[:5]
                    if str(item).strip()
                ]
                if matched:
                    hints.append(" ".join(matched))
            recent_context = metadata.get("recent_context")
            if isinstance(recent_context, list):
                for context in recent_context[:3]:
                    if not isinstance(context, dict):
                        continue
                    matched = [
                        str(item).strip()
                        for item in list(context.get("matched_terms") or [])[:5]
                        if str(item).strip()
                    ]
                    if matched:
                        hints.append(" ".join(matched))
                        break
        return self._dedupe_hints(hints)[:6]

    @staticmethod
    def _dedupe_hints(values: list[str]) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        for raw in values:
            value = " ".join(str(raw or "").split()).strip()[:180]
            if len(value) < 3:
                continue
            key = value.lower()
            if key in seen:
                continue
            seen.add(key)
            result.append(value)
        return result

    @staticmethod
    def _normalized_hint(value: str | None) -> str:
        return " ".join(str(value or "").lower().split()).strip()

    @classmethod
    def _attempted_hypothesis(cls, distribution) -> str:
        diagnostics = getattr(distribution, "diagnostics", {}) or {}
        native = diagnostics.get("telegram_discovery") or {}
        return cls._normalized_hint(native.get("native_hypothesis_attempted"))

    def _draftable_count(self, product, mandate, distribution, preflight, planning_inputs) -> int:
        """Count writable, qualified targets the current mandate and selected identity can actually use."""
        trace = SelectionTrace()
        languages = project_languages(self._store, product.id) or search_languages(product)
        seen_checks = set()
        selected_groups = set()
        qualified = []
        targets = {}
        sources = CustomerTelegramCommunityService(self._store)
        publisher = preflight.publisher
        current_time = datetime.now(UTC)

        def explain_channel(row, metadata):
            # Record this round's reason even if preflight skipped an unavailable channel.
            # This evidence never counts as a new permission check or an eligible target.
            if (row.mode == "CHANNEL_COMMENT" and row.handle and row.handle in preflight.channel_posts
                    and publisher and publisher == self._publisher_scope(publisher[0])):
                registered = preflight.channel_posts[row.handle]
                if registered and registered != canonical_public_post(metadata.get("action_target_url")):
                    row.channel_reason = "POST_UNVERIFIED"
                    return
                if metadata.get("audience_decision") is None and metadata.get("community_fit_pass") is True:
                    metadata = {**metadata, "audience_decision": "CONFIRMED"}
                row.channel_reason = sources.channel_reason(publisher[0], row.handle, metadata, current_time)

        for opportunity in getattr(distribution, "opportunities", ()):
            if opportunity.platform != DistributionPlatform.TELEGRAM:
                continue
            meta = opportunity.metadata or {}
            mode = meta.get("action_target_mode")
            url = meta.get("action_target_url")
            if not isinstance(mode, str) or mode not in _CAPABILITY_BY_MODE or not url:
                row = selection_row(mode, None, None, reason="TARGET_UNVERIFIED")
                # A saved channel can lose its comment target while retaining its
                # public address. Never copy an arbitrary handle or a private invite.
                community = getattr(opportunity, "url", None)
                handle = telegram_handle(community)
                if (not url and handle and handle in preflight.channel_posts
                        and getattr(opportunity, "kind", None) == OpportunityKind.CHANNEL
                        and str(meta.get("handle") or "").casefold() == handle):
                    row = selection_row("CHANNEL_COMMENT", community, None, reason="TARGET_UNVERIFIED")
                    explain_channel(row, meta)
                trace.include(
                    telegram_target_key("UNKNOWN", url) if url else ("unverified", str(opportunity.id)),
                    row,
                )
                continue
            check = self._preflight_key(url, mode)
            seen_checks.add(check)
            observed = preflight.current.get(check)
            peer = telegram_target_peer(meta)
            target = telegram_target_key(mode, url, peer)
            decision = meta.get("audience_decision")
            confirmed = decision == "CONFIRMED" or (
                decision is None and meta.get("community_fit_pass") is True
            )
            # A later adaptive pass may have no native surface for this exact URL.
            # Preserve its failed check in this search's report only. Never restore
            # earlier READY evidence to the current plan or across publisher changes.
            if observed is None and check in preflight.checked:
                previous, _ = preflight.checked[check]
                if previous.status == "PRECHECK_FAILED":
                    observed = previous
            row = selection_row(mode, url, observed)
            if (
                confirmed and mode in {"STANDALONE_POST", "GROUP_REPLY"}
                and row.handle and row.handle == telegram_handle(str(opportunity.url))
                and opportunity.id in preflight.group_evidence
            ):
                selected_groups.add(row.handle)
                reason, number = preflight.group_evidence[opportunity.id]
                if reason.startswith("REPLY_") == (mode == "GROUP_REPLY"):
                    row.format_reason = reason
                    if number and number < 10**15:
                        row.latest_message_id = number
            if not confirmed:
                row.reason = "AUDIENCE_UNCONFIRMED"
            elif observed is not None and observed.status == "READY":
                if target_language_allowed(meta, languages):
                    qualified.append(opportunity)
                    targets[opportunity.id] = (target, telegram_target_keys(mode, url, peer), row, peer)
                    continue
                row.reason = "TARGET_LANGUAGE_MISMATCH"
            elif observed is None and meta.get(f"native_{_CAPABILITY_BY_MODE[mode]}_surface") != "AVAILABLE":
                row.reason = "TARGET_UNVERIFIED"
            if observed is None:
                explain_channel(row, meta)
            trace.include(target, row)

        if qualified:
            current = distribution.model_copy(update={"opportunities": qualified})
            plays = distribution_play_service.plan(product, current, **planning_inputs)
            self._record_plan_decisions(product.id, mandate, plays, targets, planning_inputs)
            for target, _, row, _ in targets.values():
                trace.include(target, row)

        # A live target can be checked but absent from the final distribution.
        # Keep its actual access verdict, without inferring draft eligibility.
        for check, (observed, _) in preflight.checked.items():
            if check not in seen_checks:
                mode, _, url = check.partition("|")
                row = selection_row(mode, url, observed)
                # A later round may have changed this chat's format or message.
                # Retain the check in the counters, not as another conversation.
                if mode in {"GROUP_REPLY", "STANDALONE_POST"} and row.handle in selected_groups:
                    continue
                trace.include(telegram_target_key(mode, url), row)
        preflight.selection = trace.snapshot()
        # Take the final plan, before UI truncation. An existing or restored
        # draft has a reserved post and is not a new comment opportunity.
        preflight.eligible_channel_peers = {
            peer for _, _, row, peer in targets.values()
            if peer and row.mode == "CHANNEL_COMMENT" and row.access == "READY" and row.reason == "ELIGIBLE"
        }
        if preflight.measure_communities:
            preflight.shadow_peers = eligible_peers(targets, qualified)
        return trace.eligible_count

    def _record_plan_decisions(self, product_id, mandate, plays, targets, planning_inputs) -> None:
        used_by_identity = {}
        reserved_groups = pending_group_review_scopes(self._store, product_id)
        profiles = {item.id: item.profile_config for item in planning_inputs["identities"]}
        for play in plays:
            target, matching, row, peer = targets[play.opportunity_id]
            if _LIVE_MODE_BY_KIND.get(play.action_type) != target[0] or row.reason == "ELIGIBLE":
                continue
            if play.status != "READY":
                row.reason = plan_blocker(play)
                continue
            if play.action_type not in mandate.allowed_actions:
                row.reason = "ACTION_NOT_ALLOWED"
                continue
            identity = play.selected_identity_id
            if identity is None:
                row.reason = "SENDER_UNAVAILABLE"
                continue
            if target[0] in {"STANDALONE_POST", "GROUP_REPLY"} and reserved_groups:
                profile = profiles.get(identity) or {}
                if group_is_reserved(
                    reserved_groups, profile.get("customer_project_id"), profile.get("telegram_user_id"),
                    f"https://t.me/{row.handle}" if row.handle else None, peer,
                ):
                    row.reason = "PENDING"
                    continue
            if identity not in used_by_identity:
                used_by_identity[identity] = telegram_target_dispositions(
                    self._store, product_id, identity_id=identity,
                )
            reasons = {used_by_identity[identity].get(key) for key in matching}
            if "PENDING" in reasons:
                row.reason = "PENDING"
            elif "PROCESSED" in reasons:
                row.reason = "PROCESSED"
            else:
                row.reason = "ELIGIBLE"

    @staticmethod
    def _ready_count(
        preflight_by_url: dict[str, TelegramOpportunityPreflightResult],
    ) -> int:
        return sum(item.status == "READY" for item in preflight_by_url.values())

    async def _check_round(self, project_id, mandate, distribution, preflight):
        preflight.bind(self._publisher_scope(project_id))
        # An adaptive search can merge a fresh standalone template into the
        # message we just checked. Keep a failed reply closed for this refresh.
        failed = {}
        for handle, url in preflight.contextual_replies.items():
            observed = preflight.checked.get(self._preflight_key(url, "GROUP_REPLY"))
            if observed and not observed[0].execution_ready:
                failed[handle] = url
        # A failed reply keeps its original target across adaptive rounds.
        # Carry its original explanation only when the exact same URL is retained.
        prior = {
            row.handle: (row.format_reason, row.latest_message_id)
            for row in (preflight.selection.targets if preflight.selection else ())
            if row.mode == "GROUP_REPLY" and row.format_reason and row.latest_message_id
            and failed.get(row.handle) == f"https://t.me/{row.handle}/{row.latest_message_id}"
        }
        preflight.group_evidence.clear()
        distribution, preflight.contextual_replies = choose_manual_group_targets(
            self._store, project_id, mandate, distribution, self._restrictions, failed=failed,
            evidence=preflight.group_evidence, moved=preflight.retried_groups,
        )
        if prior:
            for item in distribution.opportunities:
                handle = telegram_handle(str(item.url))
                if handle in prior and item.metadata.get("action_target_url") == failed[handle]:
                    preflight.group_evidence[item.id] = prior[handle]
        await self._preflight_live_comment_targets(project_id, preflight)
        return await self._apply_comment_preflight_to_distribution(
            project_id, distribution, preflight, mandate=mandate,
        )

    async def _preflight_live_comment_targets(
        self,
        project_id: UUID,
        preflight: _RefreshPreflight | None = None,
    ) -> dict[str, TelegramOpportunityPreflightResult]:
        """Rebuild the set of current target keys, reusing this refresh's observed verdicts."""
        preflight = preflight or _RefreshPreflight()
        preflight.bind(self._publisher_scope(project_id))
        preflight.current.clear()
        candidates = customer_live_opportunity_service.list_for_project(project_id)
        sources = CustomerTelegramCommunityService(self._store)
        for opportunity in sources.preflight_targets(
            project_id, candidates, channel_posts=preflight.channel_posts,
        ):
            if opportunity.status != "ACTIVE" or opportunity.freshness == "STALE":
                continue
            if opportunity.platform != "TELEGRAM":
                continue
            mode = _LIVE_MODE_BY_KIND.get(str(opportunity.kind).upper())
            if mode is None:
                continue
            target_url = str(opportunity.url)
            if (mode in {"STANDALONE_POST", "GROUP_REPLY"}
                    and telegram_handle(target_url) in preflight.contextual_replies):
                # Check only the selected message in the distribution below.
                continue
            key = self._preflight_key(target_url, mode)
            if key not in preflight.current:
                await self._observe_target(project_id, target_url, mode, preflight)
        return preflight.current

    async def _apply_comment_preflight_to_distribution(
        self,
        project_id: UUID,
        distribution,
        preflight: _RefreshPreflight,
        *,
        mandate: GrowthMandateView | None = None,
    ):
        """Apply the exact observed result and timestamp to each Telegram action target."""
        opportunities = list(getattr(distribution, "opportunities", []) or [])
        if not opportunities:
            return distribution

        updated_opportunities = []
        for opportunity in opportunities:
            if getattr(opportunity, "platform", None) != DistributionPlatform.TELEGRAM:
                updated_opportunities.append(opportunity)
                continue

            metadata = (
                dict(opportunity.metadata)
                if isinstance(getattr(opportunity, "metadata", None), dict)
                else {}
            )
            mode = str(metadata.get("action_target_mode") or "").upper()
            capability = _CAPABILITY_BY_MODE.get(mode)
            target_url = str(metadata.get("action_target_url") or "").strip()
            if capability is None or not target_url:
                updated_opportunities.append(opportunity)
                continue
            if (
                mode != TelegramParticipationMode.STANDALONE_POST.value
                and metadata.get("action_target_specific") is not True
            ):
                updated_opportunities.append(opportunity)
                continue

            capabilities = (
                dict(metadata.get("surface_capabilities"))
                if isinstance(metadata.get("surface_capabilities"), dict)
                else {}
            )
            native_surface = str(capabilities.get(capability) or "").upper()
            channel = telegram_handle(target_url)
            registered = preflight.channel_posts
            stale_post = mode == "CHANNEL_COMMENT" and channel in registered and (
                not registered[channel] or registered[channel] != canonical_public_post(target_url)
            )
            if stale_post:
                native_surface = "UNKNOWN"
            metadata[f"native_{capability}_surface"] = native_surface or "UNKNOWN"

            expected = None
            if (mode == "GROUP_REPLY"
                    and preflight.contextual_replies.get(telegram_handle(target_url)) == target_url):
                message = latest_group_message(metadata, str(opportunity.url)) or {}
                expected = metadata.get("telegram_entity_id"), message.get("text")
            observed = None if stale_post else await self._observe_target(
                project_id, target_url, mode, preflight, check_if_new=native_surface == "AVAILABLE",
                expected_group_message=expected,
            )
            if (
                expected and observed and preflight.publisher and mandate
                and observed[0].status == "PRECHECK_FAILED"
                and observed[0].reason == "TARGET_NO_LONGER_LATEST"
                and (newer := getattr(observed[0], "newer_group_message", None))
                and newer.peer not in preflight.retried_groups
            ):
                # Only one move per peer in the whole refresh, including adaptive passes.
                preflight.retried_groups[newer.peer] = None
                moved = moved_group_target(
                    self._store, project_id, mandate, opportunity,
                    self._restrictions, newer, observed[1],
                )
                if moved:
                    preflight.current.pop(self._preflight_key(target_url, mode), None)
                    metadata = moved.metadata
                    preflight.group_evidence[opportunity.id] = (moved.reason, newer.number)
                    preflight.retried_groups[newer.peer] = moved
                    target_url, mode = metadata["action_target_url"], metadata["action_target_mode"]
                    if mode == "GROUP_REPLY":
                        preflight.contextual_replies[channel] = target_url
                    else:
                        preflight.contextual_replies.pop(channel, None)
                    capability = _CAPABILITY_BY_MODE[mode]
                    capabilities = dict(metadata["surface_capabilities"])
                    native_surface = metadata[f"native_{capability}_surface"] = capabilities[capability]
                    observed = await self._observe_target(
                        project_id, target_url, mode, preflight, moved=moved,
                    )
            if observed is None:
                result = TelegramOpportunityPreflightResult(
                    status="NO_DISCUSSION" if mode == "CHANNEL_COMMENT" and not stale_post
                    else "PRECHECK_FAILED",
                    handle=str(metadata.get("handle") or "") or None,
                    reason="CHANNEL_POST_NEEDS_REFRESH" if stale_post
                    else f"NATIVE_{capability.upper()}_SURFACE_UNAVAILABLE",
                    action_target_mode=mode,
                )
                preflight_payload = result.public_dict()
            else:
                result, checked_at = observed
                preflight_payload = {**result.public_dict(), "checked_at": checked_at}
            metadata["publisher_participation_preflight"] = preflight_payload
            # JOIN_REQUIRED is not writable YET, but an authorized autonomous
            # executor can resolve it before sending. Keep the real provider
            # status intact; the planner receives a separate recovery marker.
            metadata["autonomous_join_recoverable"] = self._join_recovery_candidacy(
                project_id, metadata, mode=mode,
                native_surface=native_surface, status=result.status,
            )
            if mode == TelegramParticipationMode.CHANNEL_COMMENT.value:
                metadata["publisher_comment_preflight"] = preflight_payload
            capabilities[capability] = (
                "AVAILABLE" if result.execution_ready else "UNAVAILABLE"
            )
            metadata["surface_capabilities"] = capabilities

            updated = opportunity.model_copy(update={"metadata": metadata})
            updated_opportunities.append(updated)
            update_opportunity = getattr(self._audience_service, "update_opportunity", None)
            if callable(update_opportunity):
                update_opportunity(updated)

        if hasattr(distribution, "model_copy"):
            return distribution.model_copy(update={"opportunities": updated_opportunities})
        return distribution

    def _join_recovery_candidacy(
        self, project_id: UUID, metadata: dict, *,
        mode: str, native_surface: str, status: str,
    ) -> bool:
        if status != "JOIN_REQUIRED" or native_surface != "AVAILABLE":
            return False
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id))
        permission = self._store.get(
            "customer_telegram_automation_authorization", str(project_id)
        )
        if (
            not isinstance(project, dict)
            or (project.get("channel_preferences") or {}).get("TELEGRAM") != "AUTO"
            or (project.get("channel_publisher_modes") or {}).get("TELEGRAM")
            != "CLIENT_OWNED"
            or not isinstance(permission, dict)
            or permission.get("status") != "ENABLED"
            or permission.get("allow_community_joins") is not True
        ):
            return False

        fit = metadata.get("semantic_audience_fit") or {}
        semantic_direct = (
            isinstance(fit, dict)
            and fit.get("verdict") == "DIRECT"
            and isinstance(fit.get("confidence"), (int, float))
            and fit["confidence"] >= 0.8
            and bool(fit.get("evidence"))
        )
        rules = metadata.get("community_commercial_rules") or {}
        return bool(
            metadata.get("native_research_status") == "VERIFIED"
            and metadata.get("community_fit_pass") is True
            and (
                metadata.get("research_audience_status") == "DIRECT_CONFIRMED"
                or semantic_direct
            )
            and str(metadata.get("action_target_mode") or "") == mode
            and metadata.get("action_target_url")
            and isinstance(rules, dict)
            and rules.get("status") == "VERIFIED_ALLOWED"
            and rules.get("allows_participation") is True
            and rules.get("allows_promotion") is True
            and str(rules.get("source_url") or "").startswith("https://t.me/")
        )

    def _publisher_scope(self, project_id: UUID) -> tuple[UUID, str, str] | None:
        connection = self._store.get("customer_telegram_connection", str(project_id)) or {}
        user_id = connection.get("telegram_user_id")
        if connection.get("status") != "ACTIVE" or not user_id:
            return None
        return project_id, str(user_id), str(connection.get("connected_at") or "")

    def _cached_target_still_applies(self, project_id, target_url, observed) -> bool:
        result, checked_at = observed
        if result.status not in {"READY", "JOIN_REQUIRED", "NO_WRITE_ACCESS", "NO_DISCUSSION"}:
            return False
        handle = telegram_handle(target_url)
        if not handle:
            return False
        if result.recoverable and self._restrictions.get(project_id, handle) is not None:
            return False
        # The registry can inspect this account again between rounds. A new
        # conflicting handle-level observation calls for another exact-target check.
        latest = self._restrictions.latest_access(project_id, handle) or {}
        latest_at = timestamp(latest.get("checked_at"))
        # An adaptive registry read can overwrite READY(post) with READY(channel).
        # The latter is not proof of write access to this post's discussion.
        if (
            result.status == "READY" and getattr(result, "action_target_mode", None) == "CHANNEL_COMMENT"
            and latest and (latest.get("status") != "READY" or latest.get("post_id") != result.post_id)
        ):
            return False
        if latest_at and latest_at > datetime.fromisoformat(checked_at):
            if result.status == "READY" and latest.get("status") != "READY":
                return False
            if result.status == "JOIN_REQUIRED" and latest.get("status") == "READY":
                return False
        return True

    async def _observe_target(
        self, project_id: UUID, target_url: str, mode: str, preflight: _RefreshPreflight,
        *, check_if_new: bool = True, expected_group_message: tuple[int, str] | None = None,
        moved: MovedGroupTarget | None = None,
    ) -> tuple[TelegramOpportunityPreflightResult, str] | None:
        publisher = self._publisher_scope(project_id)
        preflight.bind(publisher)
        key = self._preflight_key(target_url, mode)
        observed = None if moved else preflight.checked.get(key)
        contextual = mode == "GROUP_REPLY" and target_url == preflight.contextual_replies.get(
            telegram_handle(target_url)
        )
        if (contextual and observed and observed[0].execution_ready
                and preflight.checked_messages.get(key) != expected_group_message):
            observed = None
        moved_standalone = mode == "STANDALONE_POST" and any(
            prior and prior.metadata["action_target_url"] == target_url
            for prior in preflight.retried_groups.values()
        )
        if publisher is not None and observed is not None and (
            key in preflight.current or ((contextual or moved_standalone) and not observed[0].execution_ready)
            or self._cached_target_still_applies(project_id, target_url, observed)
        ):
            if key not in preflight.current:
                # A discovery pass can recreate a live card from research-only data.
                result, checked_at = observed
                self._persist_live_preflight(project_id, target_url, result, mode=mode, checked_at=checked_at)
            preflight.current[key] = observed[0]
            return observed
        if not check_if_new:
            return None
        ab.check_transport()
        if moved:
            result = await self._telegram_preflight.check_target(
                project_id, target_url, mode, require_latest=True,
                recheck_group_message=moved.message,
            )
            expected_group_message = moved.message.peer, moved.message.text
        elif contextual:
            result = await self._telegram_preflight.check_target(
                project_id, target_url, mode, require_latest=True,
                expected_group_message=expected_group_message,
            )
        else:
            result = await self._preflight_target(project_id, target_url, mode)
        checked_at = datetime.now(UTC).isoformat()
        current_publisher = self._publisher_scope(project_id)
        if publisher != current_publisher:
            preflight.bind(current_publisher)
            result = TelegramOpportunityPreflightResult(
                status="PRECHECK_FAILED", reason="PUBLISHER_ACCOUNT_CHANGED", action_target_mode=mode,
            )
            # The replacement account has not checked this target.
            return result, checked_at
        if moved and result.execution_ready and not TelegramCommunityRegistry(
            self._store,
        ).replace_group_context(moved.saved, moved.context):
            result = TelegramOpportunityPreflightResult(
                status="PRECHECK_FAILED", handle=result.handle, post_id=result.post_id,
                reason="TARGET_MESSAGE_CHANGED", action_target_mode=mode,
            )
        if contextual and expected_group_message:
            preflight.checked_messages[key] = expected_group_message
        preflight.checked[key] = result, checked_at
        preflight.current[key] = result
        self._persist_live_preflight(project_id, target_url, result, mode=mode, checked_at=checked_at)
        return result, checked_at

    async def _preflight_target(
        self,
        project_id: UUID,
        target_url: str,
        mode: str,
    ) -> TelegramOpportunityPreflightResult:
        check_target = getattr(self._telegram_preflight, "check_target", None)
        if (mode == TelegramParticipationMode.CHANNEL_COMMENT.value
                and isinstance(self._telegram_preflight, TelegramOpportunityPreflightService)):
            # Compare the selected ID with the single latest post. Never
            # change a saved target to the new post without fresh research.
            return await check_target(project_id, target_url, mode, require_latest=True)
        if callable(check_target):
            return await check_target(project_id, target_url, mode)
        if mode == TelegramParticipationMode.CHANNEL_COMMENT.value:
            check_comment = getattr(self._telegram_preflight, "check_comment_target", None)
            if callable(check_comment):
                return await check_comment(project_id, target_url)
        return TelegramOpportunityPreflightResult(
            status="PRECHECK_FAILED",
            reason="MODE_AWARE_PREFLIGHT_UNAVAILABLE",
            action_target_mode=mode,
        )

    def _persist_live_preflight(
        self,
        project_id: UUID,
        target_url: str,
        result: TelegramOpportunityPreflightResult,
        *,
        mode: str | None = None,
        checked_at: str | None = None,
    ) -> None:
        key = self._preflight_key(target_url, mode or "")
        publishability = (
            result.status
            if result.status in {
                "READY",
                "JOIN_REQUIRED",
                "NO_WRITE_ACCESS",
                "NO_DISCUSSION",
                "PRECHECK_FAILED",
            }
            else "PRECHECK_FAILED"
        )
        status = "ACTIVE" if result.recoverable else "STALE"
        now = checked_at or datetime.now(UTC).isoformat()
        detail = f"Telegram publisher preflight: {result.status}"
        if result.reason:
            detail = f"{detail} ({result.reason})"
        allowed_kinds = self._live_kinds_for_mode(mode)

        for row in self._store.list_namespace(CUSTOMER_LIVE_OPPORTUNITY_NAMESPACE):
            if str(row.get("project_id") or "") != str(project_id):
                continue
            if self._preflight_key(str(row.get("url") or ""), mode or "") != key:
                continue
            if allowed_kinds and str(row.get("kind") or "").upper() not in allowed_kinds:
                continue
            if str(row.get("status") or "") == "PUBLISHED":
                continue
            evidence = {
                "publishability": publishability, "publishability_detail": detail[:1200],
                "last_checked_at": now, "status": status,
            }
            if all(row.get(field) == value for field, value in evidence.items()):
                continue
            row.update(evidence)
            row["updated_at"] = datetime.now(UTC).isoformat()
            row_key = f"{project_id}:{row['opportunity_id']}"
            self._store.put(CUSTOMER_LIVE_OPPORTUNITY_NAMESPACE, row_key, row)

    @staticmethod
    def _live_kinds_for_mode(mode: str | None) -> set[str]:
        if mode == TelegramParticipationMode.CHANNEL_COMMENT.value:
            return {"COMMENT", "CHANNEL"}
        if mode == TelegramParticipationMode.GROUP_REPLY.value:
            return {"REPLY"}
        if mode == TelegramParticipationMode.STANDALONE_POST.value:
            return {"STANDALONE_POST"}
        return set()

    @classmethod
    def _preflight_key(cls, target_url: str, mode: str) -> str:
        normalized = cls._normalized_url(target_url)
        if "?" not in normalized and "#" not in normalized:
            public = public_telegram_url(normalized)
            if public:
                normalized = public.casefold()
        return f"{str(mode).upper()}|{normalized}"

    def _project_id_for_product(self, product_id: UUID) -> UUID | None:
        matches: list[UUID] = []
        for project in self._store.list_namespace(CUSTOMER_PROJECT_NAMESPACE):
            if project.get("deleted_at"):
                continue
            if str(project.get("product_id") or "") != str(product_id):
                continue
            try:
                matches.append(UUID(str(project["id"])))
            except (KeyError, TypeError, ValueError):
                continue
        return matches[0] if len(matches) == 1 else None

    def _candidate_mandates(self, product_id: UUID | None) -> list[GrowthMandateView]:
        if product_id is not None:
            payload = self._store.get(GROWTH_MANDATE_NAMESPACE, str(product_id))
            if payload is None:
                return []
            try:
                mandate = GrowthMandateView.model_validate(payload)
            except ValueError:
                return []
            return [mandate] if self._eligible(mandate) else []

        mandates: list[GrowthMandateView] = []
        for payload in self._store.list_namespace(GROWTH_MANDATE_NAMESPACE):
            try:
                mandate = GrowthMandateView.model_validate(payload)
            except ValueError:
                continue
            if self._eligible(mandate):
                mandates.append(mandate)
        mandates.sort(key=lambda item: str(item.product_id))
        return mandates

    @staticmethod
    def _eligible(mandate: GrowthMandateView) -> bool:
        return (
            mandate.status == GrowthMandateStatus.ACTIVE
            and DistributionPlatform.TELEGRAM in mandate.allowed_platforms
        )

    def _next_source_retry(
        self, product_id: UUID, *, after: datetime, now: datetime
    ) -> datetime | None:
        """Schedule the earliest useful source retry only when no work is actionable.

        Do not delay inspection of new handles. Each source retains its own
        limits. This only picks the earliest useful worker tick.
        """
        snapshot = TelegramDiscoveryStageQueue.latest(self._store, product_id)
        if not snapshot or not snapshot.get("complete"):
            return None
        try:
            queued_at = datetime.fromisoformat(str(snapshot["started_at"]))
        except (ValueError, TypeError, KeyError):
            return None
        if queued_at.tzinfo is None:
            queued_at = queued_at.replace(tzinfo=UTC)
        if queued_at < after:
            return None

        by_stage = {row["stage"]: row for row in snapshot["stages"]}
        registry = by_stage.get("registry", {})
        native = by_stage.get("native", {})
        catalog = by_stage.get("catalog", {})
        paid = by_stage.get("paid", {})

        if registry.get("status") not in {
            "SKIPPED_NO_CANDIDATES", "DEFERRED_RATE_LIMIT"
        }:
            return None
        if catalog.get("status") not in {
            "SKIPPED_DISABLED", "SKIPPED_NO_CANDIDATES",
            "DEFERRED_COOLDOWN", "DEFERRED_RATE_LIMIT", "NOT_APPLICABLE"
        }:
            return None
        if paid.get("status") not in {
            "BLOCKED", "BUDGET_EXHAUSTED", "SKIPPED_DISABLED", "NOT_APPLICABLE"
        }:
            return None
        if native.get("status") not in {
            "DEFERRED_COOLDOWN", "DEFERRED_RATE_LIMIT"
        }:
            return None

        due_times = []
        web = searxng_diagnostics(registry.get("searxng"))
        if web:
            if web.get("staged_count") or web["status"] == "ALREADY_CLAIMED":
                return None
            if web.get("next_attempt_at"):
                due_times.append(datetime.fromisoformat(web["next_attempt_at"]))
        for row in (native, catalog, registry):
            if row.get("status") not in {"DEFERRED_COOLDOWN", "DEFERRED_RATE_LIMIT"}:
                continue
            raw = row.get("next_attempt_at")
            if not raw:
                return None
            try:
                due = datetime.fromisoformat(str(raw))
            except (TypeError, ValueError):
                return None
            due_times.append(due.replace(tzinfo=UTC) if due.tzinfo is None else due.astimezone(UTC))
        if not due_times:
            return None
        return max(now + timedelta(seconds=MIN_AUTONOMOUS_DISCOVERY_INTERVAL_SECONDS), min(due_times))

    @staticmethod
    def _failure_retry_delay(consecutive_failures: int) -> int:
        """Bound retries to worker-safe intervals; no hot-loop on provider errors."""
        exponent = min(
            AUTONOMOUS_DISCOVERY_RETRY_MAX_EXPONENT,
            max(0, consecutive_failures - 1),
        )
        return min(
            AUTONOMOUS_DISCOVERY_RETRY_MAX_SECONDS,
            AUTONOMOUS_DISCOVERY_RETRY_BASE_SECONDS * (2**exponent),
        )

    @staticmethod
    def _due(previous: dict | None, *, now: datetime, interval_seconds: int, force: bool = False) -> bool:
        if not previous:
            return True
        # Persisted next due time survives process restarts. Legacy records
        # retain the original successful discovery cadence.
        scheduled = previous.get("next_attempt_at")
        if scheduled:
            try:
                scheduled_at = datetime.fromisoformat(str(scheduled))
            except (TypeError, ValueError):
                scheduled_at = None
            if scheduled_at is not None:
                if scheduled_at.tzinfo is None:
                    scheduled_at = scheduled_at.replace(tzinfo=UTC)
                else:
                    scheduled_at = scheduled_at.astimezone(UTC)
                return now >= scheduled_at
        if force:
            return True
        raw = previous.get("last_success_at")
        if not raw:
            return True
        try:
            last_success = datetime.fromisoformat(str(raw))
        except (TypeError, ValueError):
            return True
        if last_success.tzinfo is None:
            last_success = last_success.replace(tzinfo=UTC)
        else:
            last_success = last_success.astimezone(UTC)
        return now >= last_success + timedelta(seconds=interval_seconds)

    @staticmethod
    def _normalized_url(value: str) -> str:
        return str(value or "").strip().rstrip("/")

    def reset(self) -> None:
        if self._store.ephemeral:
            for ns in (AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, REQUEST_NAMESPACE, RECEIPT_NAMESPACE):
                self._store.clear_namespace(ns)


autonomous_opportunity_refresh_service = AutonomousOpportunityRefreshService()
