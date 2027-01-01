import json
from collections.abc import Collection
from datetime import UTC, datetime
from hashlib import sha1
from uuid import UUID, uuid4

from app import telegram_group_draft_scope
from app.audience_intelligence_service import audience_intelligence_service
from app.customer_telegram_communities import telegram_handle
from app.distribution_analytics_schemas import (
    DistributionExperimentAnalyticsView,
    DistributionGrowthDecisionView,
    DistributionLearningEntryView,
    DistributionLearningMemoryView,
    DistributionPortfolioItemView,
    DistributionPortfolioView,
)
from app.distribution_analytics_service import distribution_analytics_service
from app.distribution_execution_schemas import DistributionExperimentStatus
from app.distribution_execution_service import distribution_execution_service
from app.distribution_play_schemas import DistributionPlayStatus, DistributionPlayView
from app.distribution_play_service import distribution_play_service
from app.distribution_types import DistributionActionStatus, DistributionActionType, DistributionPlatform
from app.growth_planning import growth_planning_engine
from app.product_intake import product_intake_service
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_group_cadence import GroupDeliveryHistory
from app.telegram_group_draft_history import telegram_group_review_already_handled
from app.telegram_processed_targets import (
    processed_telegram_targets_by_identity,
    telegram_target_keys,
    telegram_target_peer,
)

MIN_SCALE_PAID_USERS = 3
DISTRIBUTION_DECISION_NAMESPACE = "distribution_growth_decision"
DISTRIBUTION_DECISION_STATE_NAMESPACE = "distribution_growth_decision_state"
DISTRIBUTION_LEARNING_NAMESPACE = "distribution_learning_entry"


def _placement_only(play: DistributionPlayView) -> bool:
    # Experiment totals do not establish a mature, complete cohort for a
    # particular placement. Even ACTION is only an attribution candidate.
    # Keep the separate paid campaign and outreach policies intact.
    return play.action_type in {
        DistributionActionType.COMMENT,
        DistributionActionType.REPLY,
        DistributionActionType.STANDALONE_POST,
        DistributionActionType.ORGANIC_VIDEO,
    }


def _executed(item: DistributionExperimentAnalyticsView) -> bool:
    return (
        item.experiment.status in {
            DistributionExperimentStatus.RUNNING, DistributionExperimentStatus.FINISHED,
        }
        and item.action.status == DistributionActionStatus.EXECUTED
        and item.experiment.action_id == item.action.id
    )


_TELEGRAM_GROUP_MODES = {
    DistributionActionType.STANDALONE_POST: "STANDALONE_POST",
    DistributionActionType.REPLY: "GROUP_REPLY",
}


def group_review_candidate(
    store: RuntimeStateStore, product_id: UUID, play: DistributionPlayView,
) -> telegram_group_draft_scope.TelegramGroupDraftScope | None:
    """Recheck the exact current plan, account and reservation without granting execution."""
    if play.status == DistributionPlayStatus.READY:
        return telegram_group_draft_scope.ready_group_replacement_scope(store, product_id, play)
    if (
        play.platform != DistributionPlatform.TELEGRAM
        or play.action_type not in _TELEGRAM_GROUP_MODES
        or play.status != DistributionPlayStatus.BLOCKED
    ):
        return None
    scope = telegram_group_draft_scope.find_group_draft_scope(store, product_id, play)
    if scope is None or telegram_group_review_already_handled(store, play, scope):
        return None
    return scope


class InMemoryDistributionGrowthManagerService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()
        self._decisions: dict[UUID, DistributionGrowthDecisionView] = {}
        self._latest_fingerprint: dict[UUID, str] = {}
        self._latest_decision: dict[UUID, UUID] = {}
        self._memory: dict[UUID, list[DistributionLearningEntryView]] = {}

    def evaluate(self, experiment_id: UUID) -> DistributionGrowthDecisionView:
        experiment = distribution_execution_service.get_experiment(experiment_id)
        if experiment.status not in {
            DistributionExperimentStatus.RUNNING,
            DistributionExperimentStatus.FINISHED,
        }:
            raise ValueError("Growth Manager requires a RUNNING or FINISHED experiment")

        product = product_intake_service.get_product(experiment.product_id)
        analytics = distribution_analytics_service.experiment_analytics(experiment_id)
        product_analytics = distribution_analytics_service.product_analytics(product.id)
        play = analytics.play
        placement_only = _placement_only(play)
        fingerprint = self._fingerprint(
            analytics.model_dump(mode="json"),
            product_analytics.model_dump(mode="json"),
            product.budget,
            product.max_cac,
        )
        if placement_only:
            # Invalidate pre-change STOP/SCALE entries without modifying the audit log.
            fingerprint = self._fingerprint("placement-feedback-v2", fingerprint)
        self._hydrate_decision_state(experiment_id)
        if self._latest_fingerprint.get(experiment_id) == fingerprint:
            decision_id = self._latest_decision[experiment_id]
            decision = self._get_decision(decision_id)
            return decision.model_copy(update={"duplicate": True})

        action, rationale = self._decide(
            product.max_cac,
            play,
            analytics.metrics,
            replies=analytics.replies,
            removals=analytics.removals,
        )
        budget_remaining = self._budget_remaining(
            product.budget,
            product_analytics.total_spend,
        )
        if budget_remaining is not None and budget_remaining <= 0 and (
            placement_only or analytics.metrics.spend > 0
        ):
            action = "STOP"
            rationale = [
                "Product marketing budget is exhausted; no additional spend is allowed.",
                f"Recorded spend={analytics.metrics.spend:.2f}." if placement_only
                else self._metric_summary(analytics.metrics, product.max_cac),
            ]
        increment = 0.0 if placement_only else self._recommended_increment(
            action,
            play,
            analytics.metrics.spend,
            budget_remaining,
        )
        now = datetime.now(UTC)
        decision = DistributionGrowthDecisionView(
            id=uuid4(),
            product_id=product.id,
            experiment_id=experiment.id,
            action=action,
            rationale=rationale,
            metrics=analytics.metrics,
            platform=play.platform,
            tactic_id=play.tactic_id,
            opportunity_id=play.opportunity_id,
            distribution_identity_id=analytics.action.distribution_identity_id,
            publisher_mode=analytics.publisher_mode,
            action_type=analytics.action.action_type,
            replies=analytics.replies,
            removals=analytics.removals,
            budget_remaining=budget_remaining,
            recommended_budget_increment=increment,
            created_at=now,
        )
        self._decisions[decision.id] = decision
        self._latest_fingerprint[experiment_id] = fingerprint
        self._latest_decision[experiment_id] = decision.id
        learning_entry = DistributionLearningEntryView(
            id=uuid4(),
            product_id=product.id,
            experiment_id=experiment.id,
            platform=play.platform,
            tactic_id=play.tactic_id,
            opportunity_id=play.opportunity_id,
            distribution_identity_id=analytics.action.distribution_identity_id,
            publisher_mode=analytics.publisher_mode,
            action_type=analytics.action.action_type,
            action=action,
            observed_cac=None if placement_only else analytics.metrics.cac,
            paid_users=None if placement_only else analytics.metrics.paid_users,
            revenue=None if placement_only else analytics.metrics.revenue,
            replies=analytics.replies,
            removals=analytics.removals,
            summary=(
                f"{play.platform.value}/{play.tactic_id}: action={action}, "
                f"spend={analytics.metrics.spend:.2f}, replies={analytics.replies}, "
                f"removals={analytics.removals}. Customer outcomes are unattributed."
            ) if placement_only else (
                f"{play.platform.value}/{play.tactic_id}/{analytics.publisher_mode.value}/"
                f"{analytics.action.action_type.value}: action={action}; "
                f"spend={analytics.metrics.spend:.2f}; "
                f"paid={analytics.metrics.paid_users}; "
                f"CAC={analytics.metrics.cac}; "
                f"revenue={analytics.metrics.revenue:.2f}; "
                f"replies={analytics.replies}; removals={analytics.removals}."
            ),
            created_at=now,
        )
        self._memory.setdefault(product.id, []).append(learning_entry)
        self._persist_decision(decision, fingerprint)
        self._store.put(
            DISTRIBUTION_LEARNING_NAMESPACE,
            str(learning_entry.id),
            learning_entry.model_dump(mode="json"),
        )
        return decision

    def learning_memory(self, product_id: UUID) -> DistributionLearningMemoryView:
        product_intake_service.get_product(product_id)
        self._hydrate_learning()
        return DistributionLearningMemoryView(
            product_id=product_id,
            entries=list(self._memory.get(product_id, [])),
        )

    def portfolio(
        self,
        product_id: UUID,
        *,
        max_items: int = 4,
        allowed_platforms: Collection[DistributionPlatform] | None = None,
        allowed_actions: Collection[DistributionActionType] | None = None,
        excluded_play_ids: Collection[UUID] = (),
        excluded_telegram_opportunity_ids: Collection[UUID] = (),
        exclude_processed_telegram_targets: bool = False,
        include_telegram_review_drafts: bool = False,
    ) -> DistributionPortfolioView:
        product = product_intake_service.get_product(product_id)
        play_result = distribution_play_service.get(product_id)
        product_analytics = distribution_analytics_service.product_analytics(product_id)
        budget_remaining = self._budget_remaining(
            product.budget,
            product_analytics.total_spend,
        )
        # Costs still count against the budget above, including costs of a
        # cancelled attempt. Only completed actions can inform ranking.
        executed = [item for item in product_analytics.experiments if _executed(item)]
        # A review draft can compete for a preparation turn only. Keep its
        # BLOCKED status so it can never be mistaken for an executable action.
        candidates = [
            play for play in play_result.plays
            if (play.status == DistributionPlayStatus.READY or (
                include_telegram_review_drafts
                and play.platform == DistributionPlatform.TELEGRAM
                and play.action_type in _TELEGRAM_GROUP_MODES
            ))
            and play.id not in excluded_play_ids
            and (allowed_platforms is None or play.platform in allowed_platforms)
            and (allowed_actions is None or play.action_type in allowed_actions)
            and (
                play.platform != DistributionPlatform.TELEGRAM
                or play.opportunity_id not in excluded_telegram_opportunity_ids
            )
        ]
        running_play_ids = {
            experiment.distribution_play_id
            for experiment in distribution_execution_service.list_experiments(product_id)
            if experiment.status == DistributionExperimentStatus.RUNNING
        }
        candidates = [play for play in candidates if play.id not in running_play_ids]
        handled_targets = {}
        if exclude_processed_telegram_targets and any(
            play.platform == DistributionPlatform.TELEGRAM for play in candidates
        ):
            handled_targets = processed_telegram_targets_by_identity(self._store, product_id)

        scored: list[tuple[float, DistributionPlayView, list[str]]] = []
        groups = {}
        revisits = set()
        history = None
        skipped_unreadable = False
        selector = None
        # Removing a Telegram item must not open a slot for a different platform.
        if include_telegram_review_drafts and all(p.platform == "TELEGRAM" for p in candidates):
            from app.action_drafting import ActionTargetSelector

            selector = ActionTargetSelector()
        if (include_telegram_review_drafts or exclude_processed_telegram_targets) and any(
            play.platform == "TELEGRAM" and play.action_type in _TELEGRAM_GROUP_MODES for play in candidates
        ):
            projects = [
                p for p in self._store.list_namespace("customer_acquisition_projects")
                if p.get("product_id") == str(product_id) and not p.get("deleted_at") and p.get("id")
            ]
            if len(projects) == 1:
                history = GroupDeliveryHistory(self._store, projects[0]["id"], product_id)
        for play in candidates:
            metadata = self._opportunity_metadata(play)
            if play.platform == DistributionPlatform.TELEGRAM:
                target_url = metadata.get("action_target_url")
                peer = telegram_target_peer(metadata)
                identity = play.selected_identity_id
                mode = _TELEGRAM_GROUP_MODES.get(play.action_type)
                if mode and (include_telegram_review_drafts or exclude_processed_telegram_targets):
                    # A group can have two templates, but discovery verified
                    # one target. Do not turn a failed reply into a group post.
                    selected = metadata.get("action_target_mode")
                    if selected != mode and (
                        selected is not None or metadata.get("native_research_status") == "VERIFIED"
                    ):
                        continue
                    if play.status == DistributionPlayStatus.BLOCKED:
                        scope = group_review_candidate(self._store, product_id, play)
                        if scope is None:
                            continue
                        identity, target_url = scope.identity_id, scope.target_url
                    if history is not None:
                        status = history.candidate(play.action_type, metadata)
                        if status.blocked_reason:
                            continue
                        if status.last_sent_at:
                            revisits.add(play.id)
                    groups[play.id] = peer or telegram_handle(target_url) or play.opportunity_id
                used = handled_targets.get(str(identity), set())
                if "*" in handled_targets:
                    used = used | handled_targets["*"]
                if used and target_url and used.intersection(
                    telegram_target_keys(play.action_type, target_url, peer)
                ):
                    # Standalone posts share the chat URL even after the topic changes.
                    # Only the verified manual replacement may supersede that reservation.
                    if not (
                        include_telegram_review_drafts and play.status == DistributionPlayStatus.READY
                        and mode == "STANDALONE_POST"
                        and group_review_candidate(self._store, product_id, play)
                    ):
                        continue
                # Before ranking, conversation deduplication and the portfolio cap.
                # This uses the saved snapshot only and grants no access to a writer.
                if selector and selector.unreadable_telegram_target(play, metadata):
                    skipped_unreadable = True
                    continue
            signals = metadata.get("research_signals")
            learning_adjustment, learning_reason = self._learning_adjustment(
                play,
                product.max_cac,
                executed,
            )
            planning = growth_planning_engine.assess(
                play,
                budget_remaining=budget_remaining,
                research_signals=signals if isinstance(signals, dict) else {},
            )
            if not planning.feasible:
                continue
            score = max(
                0.0,
                min(
                    100.0,
                    play.priority_score + learning_adjustment + planning.adjustment,
                ),
            )
            rationale = [
                f"Base play priority={play.priority_score:.1f}/100.",
                learning_reason,
                *planning.rationale,
            ]
            scored.append((score, play, rationale))
        scored.sort(key=self._portfolio_sort_key)
        if groups:
            # Repeated observations of one conversation occupy a single slot
            # before the portfolio cap, even across distinct audience segments.
            unique = {}
            for item in scored:
                play_id = item[1].id
                unique.setdefault(groups.get(play_id, play_id), item)
            scored = list(unique.values())
            # Prefer unvisited conversations without displacing another platform or a channel slot.
            if revisits:
                order = sorted((item for item in scored if item[1].id in groups),
                               key=lambda item: item[1].id in revisits)
                ordered_groups = iter(order)
                scored = [next(ordered_groups) if item[1].id in groups else item for item in scored]
        scored = self._retain_observed_tactics(
            scored,
            executed,
            max_items,
        )

        items: list[DistributionPortfolioItemView] = []
        allocated = 0.0
        used_platforms: set[str] = set()
        per_item_cap = (
            round(budget_remaining / max_items, 2)
            if budget_remaining is not None
            else None
        )
        for score, play, rationale in scored:
            if len(items) >= max_items:
                break
            adjusted_score = score
            if play.platform.value not in used_platforms:
                adjusted_score = min(100.0, adjusted_score + 3.0)
                rationale = rationale + [
                    "Small diversification bonus for a new platform."
                ]
            cap = self._portfolio_budget_cap(
                play,
                budget_remaining,
                allocated,
                per_item_cap,
            )
            if budget_remaining is not None and cap <= 0:
                continue
            items.append(
                DistributionPortfolioItemView(
                    play=play,
                    portfolio_score=adjusted_score,
                    recommended_budget_cap=cap,
                    rationale=rationale,
                )
            )
            allocated += cap
            used_platforms.add(play.platform.value)

        return DistributionPortfolioView(
            skipped_unreadable_telegram=skipped_unreadable,
            product_id=product_id,
            max_items=max_items,
            budget_remaining=budget_remaining,
            items=items,
        )

    def _portfolio_sort_key(
        self,
        item: tuple[float, DistributionPlayView, list[str]],
    ) -> tuple:
        score, play, _ = item
        return (
            -score,
            play.time_to_signal_days,
            play.effort_hours,
            play.tactic_id,
            str(play.id),
        )

    def _retain_observed_tactics(
        self,
        scored: list[tuple[float, DistributionPlayView, list[str]]],
        experiments,
        max_items: int,
    ) -> list[tuple[float, DistributionPlayView, list[str]]]:
        if len(scored) <= max_items:
            return scored
        selected = list(scored[:max_items])
        observed_keys = {
            (item.play.platform, item.play.tactic_id)
            for item in experiments
            if not _placement_only(item.play)
        }
        if not observed_keys:
            return selected

        for observed_key in sorted(
            observed_keys,
            key=lambda item: (item[0].value, item[1]),
        ):
            if any(
                (play.platform, play.tactic_id) == observed_key
                for _, play, _ in selected
            ):
                continue
            candidate = next(
                (
                    item
                    for item in scored
                    if (item[1].platform, item[1].tactic_id) == observed_key
                ),
                None,
            )
            if candidate is None:
                continue
            replace_index = next(
                (
                    index
                    for index in range(len(selected) - 1, -1, -1)
                    if (
                        selected[index][1].platform,
                        selected[index][1].tactic_id,
                    )
                    not in observed_keys
                ),
                None,
            )
            if replace_index is None:
                break
            selected[replace_index] = candidate
        selected.sort(key=self._portfolio_sort_key)
        return selected

    def _opportunity_metadata(self, play: DistributionPlayView) -> dict:
        try:
            opportunity = audience_intelligence_service.find_opportunity(
                play.opportunity_id
            )
        except KeyError:
            return {}
        return opportunity.metadata

    def _hydrate_decision_state(self, experiment_id: UUID) -> None:
        if experiment_id in self._latest_fingerprint:
            return
        payload = self._store.get(
            DISTRIBUTION_DECISION_STATE_NAMESPACE,
            str(experiment_id),
        )
        if payload is None:
            return
        self._latest_fingerprint[experiment_id] = str(payload["fingerprint"])
        self._latest_decision[experiment_id] = UUID(str(payload["decision_id"]))

    def _get_decision(self, decision_id: UUID) -> DistributionGrowthDecisionView:
        cached = self._decisions.get(decision_id)
        if cached is not None:
            return cached
        payload = self._store.get(DISTRIBUTION_DECISION_NAMESPACE, str(decision_id))
        if payload is None:
            raise KeyError(decision_id)
        decision = DistributionGrowthDecisionView.model_validate(payload)
        self._decisions[decision_id] = decision
        return decision

    def _persist_decision(
        self,
        decision: DistributionGrowthDecisionView,
        fingerprint: str,
    ) -> None:
        self._store.put(
            DISTRIBUTION_DECISION_NAMESPACE,
            str(decision.id),
            decision.model_dump(mode="json"),
        )
        self._store.put(
            DISTRIBUTION_DECISION_STATE_NAMESPACE,
            str(decision.experiment_id),
            {
                "fingerprint": fingerprint,
                "decision_id": str(decision.id),
            },
        )

    def _hydrate_learning(self) -> None:
        existing_ids = {
            entry.id
            for entries in self._memory.values()
            for entry in entries
        }
        for payload in self._store.list_namespace(DISTRIBUTION_LEARNING_NAMESPACE):
            entry = DistributionLearningEntryView.model_validate(payload)
            if entry.id in existing_ids:
                continue
            self._memory.setdefault(entry.product_id, []).append(entry)
            existing_ids.add(entry.id)
        for entries in self._memory.values():
            entries.sort(key=lambda entry: (entry.created_at, str(entry.id)))

    def _learning_adjustment(
        self,
        play: DistributionPlayView,
        target_cac: float | None,
        experiments,
    ) -> tuple[float, str]:
        community_peers = [
            item
            for item in experiments
            if item.action.opportunity_id == play.opportunity_id
            and item.action.action_type == play.action_type
        ]
        if any(item.removals > 0 for item in community_peers):
            return -35.0, (
                "Community/action penalty: a prior execution was removed on this exact opportunity."
            )
        if _placement_only(play):
            return 0.0, "Placement history has no verified action-level conversion cohort."
        community_replies = sum(item.replies for item in community_peers)
        if community_replies > 0:
            community_bonus = min(10.0, 3.0 + community_replies)
        else:
            community_bonus = 0.0

        peers = [
            item
            for item in experiments
            if item.play.platform == play.platform
            and item.play.tactic_id == play.tactic_id
        ]
        if not peers:
            if community_bonus:
                return community_bonus, (
                    f"Community/action evidence bonus: {community_replies} observed replies."
                )
            return 0.0, "No prior observed economics for this platform+tactic."
        spend = sum(item.metrics.spend for item in peers)
        paid = sum(item.metrics.paid_users for item in peers)
        cac = spend / paid if paid else None
        if target_cac is not None and cac is not None:
            ratio = cac / target_cac if target_cac else float("inf")
            if paid >= MIN_SCALE_PAID_USERS and ratio <= 0.8:
                return min(20.0, 15.0 + community_bonus), (
                    f"Winner bonus: observed peer CAC={cac:.2f} below target."
                )
            if ratio <= 1.0:
                return min(15.0, 8.0 + community_bonus), (
                    f"Positive bonus: observed peer CAC={cac:.2f} within target."
                )
            if ratio > 1.5 and paid >= 1:
                return -20.0, (
                    f"Loss penalty: observed peer CAC={cac:.2f} far above target."
                )
        no_paid_threshold = self._no_paid_guardrail(play, target_cac)
        if paid == 0 and spend >= no_paid_threshold:
            return -25.0, (
                f"Loss penalty: {spend:.2f} peer spend with no paid users."
            )
        if paid > 0:
            return min(12.0, 4.0 + community_bonus), (
                f"Evidence bonus: peer tactic produced {paid} paid users."
            )
        if community_bonus:
            return community_bonus, (
                f"Community/action evidence bonus: {community_replies} observed replies."
            )
        return -5.0, (
            "Weak evidence penalty: peer tactic has spend but no conversion signal."
        )

    def _decide(
        self,
        target_cac,
        play,
        metrics,
        *,
        replies: int = 0,
        removals: int = 0,
    ) -> tuple[str, list[str]]:
        if removals > 0:
            return "STOP", [
                "The published action was removed; stop this exact community/action execution pattern.",
                "Future research should re-check community policy and choose a different tactic or target.",
            ]

        if _placement_only(play):
            return "CONTINUE", [
                "Placement costs count against the budget. Customer outcomes cannot be "
                "assigned to this placement. No additional budget is recommended."
            ]

        if target_cac is not None:
            if metrics.paid_users >= MIN_SCALE_PAID_USERS and metrics.cac is not None:
                ratio = metrics.cac / target_cac if target_cac else float("inf")
                if ratio <= 0.8:
                    return "SCALE", [
                        (
                            f"CAC {metrics.cac:.2f} is at least 20% below target "
                            f"{target_cac:.2f}."
                        ),
                        f"{metrics.paid_users} paid users meet the scale threshold.",
                    ]
                if ratio <= 1.1:
                    return "CONTINUE", [
                        f"CAC {metrics.cac:.2f} is close to target {target_cac:.2f}."
                    ]
                if ratio <= 1.5:
                    return "MODIFY", [
                        f"CAC {metrics.cac:.2f} is above target but the tactic converts."
                    ]
                return "STOP", [
                    (
                        f"CAC {metrics.cac:.2f} is more than 50% above target "
                        f"{target_cac:.2f}."
                    )
                ]
            if metrics.paid_users > 0 and metrics.cac is not None:
                if metrics.cac <= target_cac:
                    return "CONTINUE", [
                        "Early CAC is within target; collect more paid-user signal."
                    ]
                if (
                    metrics.cac > target_cac * 1.5
                    and metrics.spend >= max(25, target_cac * 2)
                ):
                    return "STOP", [
                        "Early CAC materially exceeds the loss guardrail."
                    ]
                return "MODIFY", ["The tactic converts but CAC is above target."]
            stop_threshold = self._no_paid_guardrail(play, target_cac)
            if metrics.spend >= stop_threshold:
                return "STOP", [
                    (
                        f"No paid users after {metrics.spend:.2f} spend; "
                        f"guardrail {stop_threshold:.2f} reached."
                    )
                ]
            if metrics.visits >= 20 and metrics.signups == 0:
                return "MODIFY", [
                    "Traffic arrives but no users sign up; change hook/CTA/landing."
                ]
            if metrics.signups >= 5 and metrics.paid_users == 0:
                return "MODIFY", [
                    "Signups arrive but no paid users; change activation/offer/paywall."
                ]
            if replies > 0:
                return "CONTINUE", [
                    f"Observed {replies} community replies; keep collecting conversion signal."
                ]
            return "CONTINUE", [
                "Insufficient conversion signal to scale or stop yet."
            ]

        if metrics.paid_users >= MIN_SCALE_PAID_USERS and (metrics.roas or 0) >= 1:
            return "SCALE", ["Positive ROAS with enough paid-user signal."]
        if metrics.paid_users > 0:
            return "CONTINUE", [
                "Paid users observed; collect more signal without a CAC target."
            ]
        if metrics.spend >= max(play.estimated_cost_max, 100):
            return "STOP", ["Fallback spend guardrail reached with no paid users."]
        if metrics.visits >= 20:
            return "MODIFY", [
                "Visits exist but no paid conversion; change one bottleneck."
            ]
        if replies > 0:
            return "CONTINUE", [
                f"Observed {replies} community replies; keep collecting conversion signal."
            ]
        return "CONTINUE", ["Insufficient signal and no CAC target configured."]

    def _no_paid_guardrail(
        self,
        play: DistributionPlayView,
        target_cac: float | None,
    ) -> float:
        if target_cac is None:
            return max(play.estimated_cost_max, 100)
        target_guardrail = max(target_cac * 3, 25)
        return min(play.estimated_cost_max, target_guardrail)

    def _recommended_increment(
        self,
        action: str,
        play: DistributionPlayView,
        current_spend: float,
        budget_remaining: float | None,
    ) -> float:
        if action not in {"SCALE", "CONTINUE"}:
            return 0.0
        if action == "SCALE":
            desired = max(current_spend, play.estimated_cost_max, 25)
        else:
            desired = max(0.0, play.estimated_cost_max - current_spend)
        if budget_remaining is not None:
            desired = min(desired, budget_remaining)
        return round(max(0.0, desired), 2)

    def _portfolio_budget_cap(
        self,
        play: DistributionPlayView,
        budget_remaining: float | None,
        already_allocated: float,
        per_item_cap: float | None,
    ) -> float:
        desired = play.estimated_cost_max
        if per_item_cap is not None:
            desired = min(desired, per_item_cap)
        if budget_remaining is None:
            return round(desired, 2)
        available = max(0.0, budget_remaining - already_allocated)
        return round(min(desired, available), 2)

    def _budget_remaining(
        self,
        budget: float | None,
        total_spend: float,
    ) -> float | None:
        if budget is None:
            return None
        return round(max(0.0, budget - total_spend), 2)

    def _metric_summary(self, metrics, target_cac: float | None) -> str:
        target = (
            f", target CAC={target_cac:.2f}"
            if target_cac is not None
            else ""
        )
        return (
            f"Observed: spend={metrics.spend:.2f}, visits={metrics.visits}, "
            f"signups={metrics.signups}, paid={metrics.paid_users}, "
            f"CAC={metrics.cac}{target}."
        )

    def _fingerprint(self, *parts) -> str:
        payload = json.dumps(
            parts,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return sha1(payload.encode()).hexdigest()

    def reset(self) -> None:
        self._decisions.clear()
        self._latest_fingerprint.clear()
        self._latest_decision.clear()
        self._memory.clear()
        if self._store.ephemeral:
            self._store.clear_namespace(DISTRIBUTION_DECISION_NAMESPACE)
            self._store.clear_namespace(DISTRIBUTION_DECISION_STATE_NAMESPACE)
            self._store.clear_namespace(DISTRIBUTION_LEARNING_NAMESPACE)


distribution_growth_manager_service = InMemoryDistributionGrowthManagerService()
