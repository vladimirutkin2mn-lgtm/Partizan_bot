"""Owner-scoped, read-only Telegram discovery progress for the customer workspace.

Do not expose internal billing, Telegram sessions, publisher identities,
provider exception messages or writeable action targets.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.action_preparation_basis import ACTION_BASIS_NAMESPACE
from app.autonomous_opportunity_refresh import (
    AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE,
    completed_refresh_evidence,
)
from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
from app.customer_telegram_activity import CustomerTelegramActivityService, CustomerTelegramActivityView
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_channel_discovery_window import public_channel_window
from app.telegram_channel_review import explain_legacy_access
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_discovery_stage_queue import (
    TELEGRAM_DISCOVERY_STAGE_NAMESPACE,
    TELEGRAM_DISCOVERY_STAGES,
    TERMINAL_STATUSES,
    TelegramDiscoveryStageQueue,
    inspection_diagnostics,
    language_diagnostics,
    public_candidate_ref,
    searxng_diagnostics,
    searxng_summary,
)
from app.telegram_discovery_strategy import MAX_ADAPTIVE_DISCOVERY_ROUNDS
from app.telegram_linked_community_leads import public_link_diagnostics
from app.telegram_search_requests import ManualSearchView, TelegramSearchRequests
from app.telegram_searxng import current_plan, request_history
from app.telegram_searxng_reserve import SEARXNG_RUN
from app.telegram_target_selection import TelegramTargetSelection

_STAGE_LABELS = {
    "registry": "Saved communities",
    "native": "Telegram search",
    "catalog": "Public catalog",
    "paid": "Optional web search",
}
_PUBLIC_SOURCES = {
    "REGISTRY_NATIVE_REFRESH": "Saved Telegram communities",
    "TELETHON_NATIVE": "Telegram",
    "TELEGRAM_SIMILAR": "Telegram",
    "TELEGRAM_HUB_POST": "Telegram",
    "TGSTAT_PUBLIC": "TGStat public catalog",
    "OPENAI_WEB": "Optional web research",
}
_PUBLIC_REASON_TEXT = {
    "EMPTY_REGISTRY": "No saved communities to check yet",
    "PEER_INSPECTION_COMPLETED": "Saved communities checked",
    "NO_ELIGIBLE_REFRESH_BATCH": "No saved communities ready for another check",
    "NATIVE_PEER_INSPECTION_FAILED": "Telegram community checks could not finish",
    "TELEGRAM_FLOOD_WAIT": "Telegram requested a pause",
    "VERIFIED_REGISTRY_COVERAGE": "Enough suitable saved communities",
    "NATIVE_CANDIDATES_FOUND": "Telegram returned community candidates",
    "NATIVE_QUALIFICATION_PENDING": "Audience fit or access was unconfirmed at the time of this search",
    "NO_FIT_MATCH": "No community passed the relevance checks",
    "NATIVE_QUERY_ALREADY_ATTEMPTED": "Recent Telegram query is on cooldown",
    "NATIVE_RESEARCH_UNAVAILABLE": "Telegram research is unavailable",
    "NATIVE_QUERY_HISTORY": "Waiting for a recent search term to become eligible again",
    "NATIVE_DAY_CLAIMED": "This Telegram search was already reserved",
    "PERIODIC_PROSPECTING": "Scheduled search for additional communities",
    "NATIVE_LEADS_STAGED": "New Telegram communities were saved for audience checks",
    "SIMILAR_CHANNELS_STAGED": "Similar channels are waiting for audience and access checks",
    "SIMILAR_CHANNELS_EMPTY": "No new channels to check from these recommendations",
    "SIMILAR_SEED_UNAVAILABLE": "The original channel could not be verified",
    "HUB_COMMUNITIES_STAGED": "Addresses from curated posts saved for later audience and access checks",
    "HUB_POSTS_EMPTY": "No new addresses from curated posts",
    "HUB_SEED_UNAVAILABLE": "The original channel could not be verified",
    "NO_NEW_COMMUNITIES": "Telegram returned no new communities",
    "LINKED_COMMUNITIES_STAGED": "New communities from saved Telegram links were queued for verification",
    "LEGACY_REGISTRY_LEADS_STAGED": "Previously found communities were queued for verification",
    "NATIVE_QUERY_NOT_PLANNED": "No new Telegram query was planned",
    "STAGED_UNVERIFIED": "Catalog communities were saved for Telegram verification",
    "NATIVE_COVERAGE": "Native search supplied sufficient coverage",
    "DISABLED": "This optional source is turned off",
    "NO_CATEGORY": "No suitable public catalog category",
    "NOT_DUE": "Waiting for the next permitted catalog check",
    "ALREADY_CLAIMED": "Catalog request already reserved",
    "SOURCE_THROTTLED": "TGStat returned 403, 429 or 503. The exact code was not recorded.",
    "TGSTAT_HTTP_403": "TGStat denied access to the catalog (HTTP 403).",
    "TGSTAT_HTTP_429": "TGStat limited the request rate (HTTP 429).",
    "TGSTAT_HTTP_503": "The TGStat catalog was unavailable (HTTP 503).",
    "FORMAT_UNKNOWN": "Catalog response could not be read",
    "SOURCE_UNAVAILABLE": "Public catalog is temporarily unavailable",
    "SOURCE_HTTP_ERROR": "Public catalog did not respond successfully",
    "NO_VALID_COMMUNITIES": "No valid public communities in the catalog response",
    "RETRYABLE_FAILED": "Research source failed; can retry later",
    "PAID_SEARCH_DISABLED": "Optional paid research is turned off",
    "PAID_PROJECT_NOT_ALLOWED": "Paid search is not authorized for this project.",
    "WEB_PROVIDER_UNAVAILABLE": "No paid search provider is connected",
    "ADAPTIVE_FREE_ONLY": "Additional passes use free search sources only",
    "FREE_LEADS_PENDING": "New communities from free sources need verification first",
    "NATIVE_FORMAT_NOT_CONFIRMED": "Telegram must complete a search for the missing format with no match",
    "SHORTAGE_UNCONFIRMED": "No recent search confirms a shortage of this format for the active project",
    "NO_ELIGIBLE_WEB_QUERY": "No web query matches the language and format of the Telegram search",
    "NATIVE_SEARCH_NOT_COMPLETED": "Waiting for a completed Telegram search",
    "RECENT_CATALOG_NO_NEW_COMMUNITIES": "The latest valid catalog check found only saved communities",
    "RESPONSE_TOO_LARGE": "The public catalog page exceeded the size limit",
    "CATALOG_NOT_EXHAUSTED": "Waiting for the public catalog stage",
    "SEARXNG_NOT_COMPLETED": "Paid search is on hold until the free web search completes",
    "COST_ENVELOPE_NOT_CONFIGURED": "Optional research budget is not configured",
    "MONTHLY_BUDGET_EXHAUSTED": "Optional research budget is exhausted",
    "MONTHLY_BUDGET_INSUFFICIENT": "Optional research budget is insufficient",
    "DAILY_QUERY_LIMIT": "Daily optional research limit reached",
    "COMPLETED_BILLING_UNKNOWN": "Optional web search completed",
    "PROVIDER_FAILED_CHARGE_UNKNOWN": "Optional web provider could not finish",
    "NOT_APPLICABLE": "Not needed in this run",
    "NO_REGISTERED_HANDLES": "No saved communities",
    "OPERATOR_DISABLED": "Source is disabled",
}


_PREVIOUS_CATALOG_RESPONSE = {
    "TGSTAT_HTTP_403": "No new request. TGStat previously denied access (HTTP 403).",
    "TGSTAT_HTTP_429": "No new request. TGStat previously limited the request rate (HTTP 429).",
    "TGSTAT_HTTP_503": "No new request. The TGStat catalog was previously unavailable (HTTP 503).",
}


class CustomerTelegramDiscoveryStageView(BaseModel):
    stage: str
    label: str
    status: str
    detail: str
    source: str | None = None
    search_query: str | None = None
    query_language: str | None = None
    language_coverage: dict[str, int] | None = None
    candidate_count: int = Field(ge=0)
    inspected_count: int | None = None
    unseen_count: int | None = None
    inspection_partial: bool | None = None
    recommendation_requested: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    hub_requested: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    hub_posts: int | None = Field(default=None, exclude_if=lambda value: value is None)
    hub_found: int | None = Field(default=None, exclude_if=lambda value: value is None)
    hub_reserved: int | None = Field(default=None, exclude_if=lambda value: value is None)
    hub_released: int | None = Field(default=None, exclude_if=lambda value: value is None)
    registry_batch: dict[str, int] | None = Field(default=None, exclude_if=lambda value: value is None)
    candidate_handles: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    catalog_wait: Literal["PARTIZAN_24H", "RETRY_AFTER"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    next_attempt_at: datetime | None = None
    linked_community_count: int | None = Field(default=None, ge=0)
    link_diagnostics: dict[str, int] | None = Field(default=None, exclude_if=lambda value: value is None)
    searxng: dict | None = Field(default=None, exclude_if=lambda value: value is None)


class CustomerTelegramProspectingView(BaseModel):
    started_at: datetime
    complete: bool
    stages: list[CustomerTelegramDiscoveryStageView]


class CustomerTelegramSearchAccessView(BaseModel):
    checked: int
    ready: int
    join_required: int
    excluded: int
    blocked: int | None = None
    check_failed: int | None = None
    other: int | None = None


class NewCommentChannelsView(BaseModel):
    since: datetime
    count: int = Field(ge=0)


class CustomerTelegramSearchOutcomeView(BaseModel):
    started_at: datetime
    completed_at: datetime
    manual: bool = False
    access: CustomerTelegramSearchAccessView | None = None
    membership: dict[str, int] | None = Field(default=None, exclude_if=lambda value: value is None)
    rounds: list[CustomerTelegramProspectingView] = Field(default_factory=list)
    draftable_targets: int | None = None
    target_selection: TelegramTargetSelection | None = None
    new_comment_channels: NewCommentChannelsView | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    # The separate sweep can still run later. Missing evidence is not a completed zero.
    drafts_prepared: int | None = None


class CustomerTelegramDiscoveryView(BaseModel):
    status: str
    last_run_at: datetime | None = None
    last_run_complete: bool = False
    next_refresh_at: datetime | None = None
    next_refresh_reason: str | None = None
    stages: list[CustomerTelegramDiscoveryStageView] = Field(default_factory=list)
    activity: CustomerTelegramActivityView | None = None
    latest_search: CustomerTelegramSearchOutcomeView | None = None
    manual_search: ManualSearchView | None = None
    last_telegram_query: CustomerTelegramProspectingView | None = None
    last_similar_channels: CustomerTelegramProspectingView | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    last_hub_posts: CustomerTelegramProspectingView | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    last_searxng: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    searxng_summary: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    searxng_plan: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    searxng_history: list[dict] | None = Field(default=None, exclude_if=lambda value: value is None)
    additional_community_search: CustomerTelegramProspectingView | None = None


class CustomerTelegramDiscoveryService:
    def __init__(self, store: RuntimeStateStore | None = None):
        self._store = store or get_runtime_store()
        self.search_requests = TelegramSearchRequests(self._store)

    def for_project(self, project_id: UUID, *, now: datetime | None = None) -> CustomerTelegramDiscoveryView:
        current = now or datetime.now(UTC)
        current = current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) or {}
        if project.get("deleted_at"):
            return CustomerTelegramDiscoveryView(status="NOT_RUN")
        manual_search = self.search_requests.view(project_id, now=current)
        raw_product_id = project.get("product_id")
        try:
            product_id = UUID(str(raw_product_id))
        except (TypeError, ValueError):
            return CustomerTelegramDiscoveryView(
                status="NOT_RUN", manual_search=manual_search,
                activity=CustomerTelegramActivityService(self._store).for_project(
                    project_id, project, None, {}, None, now=current,
                ),
            )

        try:
            snapshot = TelegramDiscoveryStageQueue.latest(self._store, product_id)
        except (KeyError, TypeError, ValueError):
            snapshot = None
        refresh = self._store.get(
            AUTONOMOUS_OPPORTUNITY_REFRESH_NAMESPACE, str(product_id)
        ) or {}
        activity = CustomerTelegramActivityService(self._store).for_project(
            project_id, project, product_id, refresh, snapshot, now=current,
        )
        sole_project = self._sole_project(project_id, product_id)
        last_web = web_summary = web_plan = web_history = None
        if sole_project:
            web = self._store.get(SEARXNG_RUN, str(product_id)) or {}
            if not isinstance(web, dict) or web.get("project_id") != str(project_id):
                web = {}
            last_web = TelegramDiscoveryStageQueue.last_searxng(
                self._store, product_id, current, background=web.get("last_result"),
            )
            web_summary = searxng_summary(web, current)
            web_history = request_history(self._store, product_id, project_id, web, current)
            if (project.get("channel_preferences") or {}).get("TELEGRAM") == "AUTO":
                web_plan = current_plan(
                    self._store, product_id, project_id, now=current, paused=manual_search.reason == "PAUSED",
                )
        latest_search = self._latest_search(project_id, product_id, refresh, current, sole_project)
        history = {}
        if latest_search and latest_search.access is not None and sole_project:
            # Historical source evidence can predate the latest scheduled search.
            # Do not add these candidates to the current totals or infer draft links.
            checks = TelegramDiscoveryStageQueue.last_native_checks(self._store, product_id, current)
            for source, attempt in checks.items():
                try:
                    history[source] = CustomerTelegramProspectingView(
                        started_at=attempt["started_at"], complete=True,
                        stages=self._public_stages({"stages": [attempt]}, product_id=product_id),
                    )
                except (TypeError, ValueError, OverflowError):
                    pass
        prospecting = TelegramDiscoveryStageQueue.latest(self._store, product_id, supplemental=True)
        supplemental = None
        if prospecting:
            supplemental = CustomerTelegramProspectingView(
                started_at=prospecting["started_at"], complete=prospecting["complete"],
                stages=self._public_stages(
                    prospecting, product_id=product_id if sole_project else None, include_handles=False,
                ),
            )
        if not snapshot:
            return CustomerTelegramDiscoveryView(
                status="NOT_RUN",
                manual_search=manual_search,
                next_refresh_at=self._timestamp(refresh.get("next_attempt_at")),
                next_refresh_reason=self._refresh_reason(refresh),
                activity=activity,
                last_telegram_query=history.get("TELETHON_NATIVE"),
                last_similar_channels=history.get("TELEGRAM_SIMILAR"),
                last_hub_posts=history.get("TELEGRAM_HUB_POST"), last_searxng=last_web,
                searxng_summary=web_summary, searxng_plan=web_plan, latest_search=latest_search,
                searxng_history=web_history,
                additional_community_search=supplemental,
            )

        return CustomerTelegramDiscoveryView(
            status="COMPLETED" if snapshot.get("complete") else "IN_PROGRESS",
            manual_search=manual_search,
            last_run_at=self._timestamp(snapshot.get("started_at")),
            last_run_complete=bool(snapshot.get("complete")),
            next_refresh_at=self._timestamp(refresh.get("next_attempt_at")),
            next_refresh_reason=self._refresh_reason(refresh),
            stages=self._public_stages(
                snapshot, product_id=product_id if sole_project else None, include_handles=bool(refresh),
            ),
            activity=activity,
            last_telegram_query=history.get("TELETHON_NATIVE"),
            last_similar_channels=history.get("TELEGRAM_SIMILAR"),
            last_hub_posts=history.get("TELEGRAM_HUB_POST"), last_searxng=last_web,
            searxng_summary=web_summary, searxng_plan=web_plan, latest_search=latest_search,
            searxng_history=web_history,
            additional_community_search=supplemental,
        )

    def _candidate_handles(self, row, product_id):
        """Resolve against the current product only. Never guess from matching timestamps."""
        refs = row.get("candidate_refs")
        if (not product_id or row.get("product_id") != str(product_id) or row.get("stage") != "native"
                or row.get("source") != "TELETHON_NATIVE"
                or row.get("status") not in {"COMPLETED", "STAGED_UNVERIFIED"}
                or not isinstance(refs, list) or not 0 < len(refs) <= 10
                or type(row.get("unseen_count")) is not int or len(refs) > row["unseen_count"]):
            return None
        names = set()
        for saved in TelegramCommunityRegistry(self._store).list_for_product(product_id):
            native = saved.get("native_snapshot") or {}
            if not isinstance(native, dict) or native.get("native_research_status") != "VERIFIED":
                continue
            handle = str(native.get("handle") or "").lower()
            ref = public_candidate_ref(product_id, native.get("telegram_entity_id"), handle, saved.get("url"))
            if ref and ref in refs:
                names.add(handle)
        return sorted(names) or None

    def _public_stages(
        self, snapshot: dict, *, product_id=None, include_handles=True,
    ) -> list[CustomerTelegramDiscoveryStageView]:
        stages = []
        rows = snapshot.get("stages", [])
        # A disabled web provider is only one blocker when both free sources were deferred.
        waiting_native = any(row.get("stage") == "native" and row.get("status") in (
            "DEFERRED_COOLDOWN", "DEFERRED_RATE_LIMIT",
        ) for row in rows)
        failed_catalog = any(row.get("stage") == "catalog" and row.get("status") in (
            "DEFERRED_RATE_LIMIT", "BLOCKED", "FAILED_RETRYABLE",
        ) for row in rows)
        for row in rows:
            stage = str(row.get("stage") or "")
            if stage not in _STAGE_LABELS:
                continue
            reason = str(row.get("reason") or "")
            stage_status = str(row.get("status") or "PENDING")
            detail = (
                "This source has not been checked in this run"
                if stage_status == "PENDING"
                else _PUBLIC_REASON_TEXT.get(reason, self._fallback_detail(stage_status))
            )
            if stage == "catalog" and reason == "NO_NEW_COMMUNITIES":
                detail = "The public catalog returned only saved communities"
            source_code = str(row.get("source") or "")
            similar = stage == "native" and source_code == "TELEGRAM_SIMILAR"
            hub = stage == "native" and source_code == "TELEGRAM_HUB_POST"
            query = "" if similar or hub else str(row.get("query") or "").strip()
            evidence = inspection_diagnostics(stage, stage_status, query, row, source=source_code)
            previous = evidence.pop("previous_catalog_response", None)
            if stage == "catalog" and reason == "NOT_DUE" and previous:
                detail = _PREVIOUS_CATALOG_RESPONSE[previous]
            if (stage == "paid" and stage_status == "SKIPPED_DISABLED"
                    and reason == "PAID_SEARCH_DISABLED" and waiting_native and failed_catalog):
                detail = "Paid search is off. Telegram and TGStat checks are also incomplete."
            stages.append(
                CustomerTelegramDiscoveryStageView(
                    stage=stage,
                    label=("Curated Telegram posts" if hub else "Similar Telegram channels" if similar
                           else _STAGE_LABELS[stage]),
                    status=stage_status,
                    detail=detail,
                    source=_PUBLIC_SOURCES.get(source_code),
                    search_query=query[:180] if query else None,
                    candidate_handles=self._candidate_handles(row, product_id) if include_handles else None,
                    **language_diagnostics(
                        stage, stage_status, query, row.get("query_language"), row.get("language_coverage"),
                    ),
                    **evidence,
                    candidate_count=max(0, int(row.get("candidate_count") or 0)),
                    next_attempt_at=self._timestamp(row.get("next_attempt_at")),
                    linked_community_count=row.get("linked_community_count"),
                    searxng=searxng_diagnostics(row.get("searxng")) if (
                        stage == "registry" and product_id and row.get("product_id") == str(product_id)
                    ) else None,
                    link_diagnostics=public_link_diagnostics(
                        stage, row.get("linked_community_count"), row.get("link_diagnostics"),
                    ),
                )
            )

        return stages

    def _latest_search(
        self, project_id: UUID, product_id: UUID, refresh: dict, current: datetime, sole_project: bool,
    ) -> CustomerTelegramSearchOutcomeView | None:
        saved = completed_refresh_evidence(refresh)
        if not saved:
            return None
        start = self._timestamp(saved.get("attempted_at"))
        end = self._timestamp(saved.get("last_success_at"))
        if not start or not end or not start <= end <= current:
            return None
        access = self._search_access(project_id, sole_project, saved)
        # The latest request can still be waiting while the last completed run was scheduled.
        manual = (
            sole_project and saved.get("manual_search") is True
            and saved.get("telegram_preflight_project_id") == str(project_id)
            and saved.get("product_id") == refresh.get("product_id") == str(product_id)
        )
        view = CustomerTelegramSearchOutcomeView(
            started_at=start, completed_at=end, access=access, manual=manual,
        )
        if access is None or saved.get("telegram_preflight_project_id") != str(project_id):
            return view
        joins = saved.get("telegram_group_membership")
        keys = {"attempted", "joined_and_ready", "already_ready", "blocked"}
        if (sole_project and isinstance(joins, dict) and set(joins) == keys
                and all(type(n) is int and 0 <= n < 2**53 for n in joins.values())
                and joins["attempted"] > 0
                and joins["attempted"] == (
                    joins["joined_and_ready"] + joins["already_ready"] + joins["blocked"]
                )):
            view.membership = joins
        available = saved.get("telegram_draftable_target_count")
        if type(available) is int and 0 <= available <= access.ready:
            view.draftable_targets = available
            if (
                sole_project and "telegram_target_selection" in saved
                and saved.get("product_id") == refresh.get("product_id") == str(product_id)
            ):
                view.target_selection = TelegramTargetSelection.from_saved(
                    saved["telegram_target_selection"], available,
                )
                if view.target_selection:
                    if window := public_channel_window(saved):
                        view.new_comment_channels = NewCommentChannelsView(**window)
                    explain_legacy_access(
                        self._store, project_id, product_id, view.target_selection, start, end,
                    )
        view.rounds = self._search_rounds(
            product_id, saved.get("telegram_round_ids"), start, end, include_handles=sole_project,
        )
        view.drafts_prepared = self._linked_drafts(product_id, saved.get("telegram_play_ids"), start, current)
        return view

    def _search_rounds(
        self, product_id: UUID, run_ids: object, start: datetime, end: datetime, *, include_handles=False,
    ) -> list[CustomerTelegramProspectingView]:
        """Keep actual earlier queries visible even if the last pass only recorded cooldown."""
        if not isinstance(run_ids, list) or len(run_ids) > MAX_ADAPTIVE_DISCOVERY_ROUNDS:
            return []
        rounds = []
        for run_id in run_ids:
            if not isinstance(run_id, str) or not run_id:
                continue
            rows = self._store.list_namespace(
                TELEGRAM_DISCOVERY_STAGE_NAMESPACE, match={"product_id": str(product_id), "run_id": run_id},
            )
            by_stage = {
                row["stage"]: row for row in rows
                if row.get("stage") in TELEGRAM_DISCOVERY_STAGES
                and row.get("id") == f"{product_id}:{run_id}:{row['stage']}"
                and str(row.get("status")) in TERMINAL_STATUSES
            }
            if len(by_stage) != len(TELEGRAM_DISCOVERY_STAGES):
                continue  # History can be pruned separately from the worker record.
            at = self._timestamp(by_stage["registry"].get("started_at"))
            if not at or not start <= at <= end:
                continue
            ordered = [by_stage[stage] for stage in TELEGRAM_DISCOVERY_STAGES]
            try:
                stages = self._public_stages(
                    {"stages": ordered}, product_id=product_id if include_handles else None,
                )
            except (TypeError, ValueError, OverflowError):
                continue
            rounds.append(CustomerTelegramProspectingView(started_at=at, complete=True, stages=stages))
        return rounds

    def _linked_drafts(
        self, product_id: UUID, play_ids: object, start: datetime, current: datetime,
    ) -> int | None:
        # Play IDs are generated anew on every refresh. Verify the immutable preparation
        # record too: an old group draft can be rebound to a newer plan during review.
        if not isinstance(play_ids, list) or not play_ids:
            return None
        plans = {key for key in play_ids if isinstance(key, str) and key}
        found = set()
        experiments = self._store.list_namespace(
            "distribution_experiment", match={"product_id": str(product_id)},
        )
        for row in experiments:
            plan = row.get("distribution_play_id")
            action = row.get("action_id")
            if not isinstance(plan, str) or plan not in plans or not isinstance(action, str) or not action:
                continue
            basis = self._store.get(ACTION_BASIS_NAMESPACE, action) or {}
            approach = basis.get("approach")
            at = self._timestamp(basis.get("prepared_at"))
            if (basis.get("product_id") == str(product_id) and basis.get("action_id") == action
                    and isinstance(approach, dict) and approach.get("play_id") == plan
                    and at is not None and start <= at <= current):
                found.add(action)
        return len(found) or None

    def _sole_project(self, project_id: UUID, product_id: UUID) -> bool:
        projects = self._store.list_namespace(
            CUSTOMER_PROJECT_NAMESPACE, match={"product_id": str(product_id)},
        )
        return [row.get("id") for row in projects if not row.get("deleted_at")] == [str(project_id)]

    @staticmethod
    def _search_access(
        project_id: UUID, sole_project: bool, saved: dict,
    ) -> CustomerTelegramSearchAccessView | None:
        def counts(*fields: str) -> dict[str, int] | None:
            values = {field: saved.get(f"telegram_preflight_{field}") for field in fields}
            if not all(type(value) is int and value >= 0 for value in values.values()):
                return None
            return values

        base = counts("checked", "ready", "join_required", "excluded")
        if not base or base["checked"] != base["ready"] + base["join_required"] + base["excluded"]:
            return None
        if "telegram_preflight_project_id" in saved:
            if saved["telegram_preflight_project_id"] != str(project_id):
                return None
        else:
            # Old rows were product-keyed but checked only when one project
            # was attached. Do not assign their counts to ambiguous owners.
            if saved.get("adaptive_stop_reason") == "NO_PUBLISHER_PROJECT":
                return None
            if not sole_project:
                return None
        detail = counts("blocked", "check_failed", "other")
        if detail is None or sum(detail.values()) != base["excluded"]:
            detail = {}
        return CustomerTelegramSearchAccessView(**base, **detail)

    @staticmethod
    def _timestamp(value: object) -> datetime | None:
        try:
            result = datetime.fromisoformat(str(value))
            return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _refresh_reason(refresh: dict) -> str | None:
        if refresh.get("status") == "FAILED":
            return "Retry after a temporary discovery error"
        if refresh.get("next_attempt_reason") == "AWAITING_SOURCE_RETRY":
            return "Waiting for a research source to become available"
        if refresh.get("next_attempt_at"):
            return "Next scheduled discovery check"
        return None

    @staticmethod
    def _fallback_detail(status: str) -> str:
        return {
            "COMPLETED": "Check completed",
            "NO_FIT": "No suitable new communities found",
            "STAGED_UNVERIFIED": "Candidate communities require verification",
            "FAILED_RETRYABLE": "Research encountered a temporary error",
            "DEFERRED_COOLDOWN": "Waiting before another request",
            "DEFERRED_RATE_LIMIT": "Source requested a pause",
            "SKIPPED_DISABLED": "Source disabled",
            "SKIPPED_SUFFICIENT": "Existing results are sufficient",
            "SKIPPED_NO_CANDIDATES": "No candidates for this stage",
            "BLOCKED": "Required conditions not met",
            "BUDGET_EXHAUSTED": "Configured optional research limit reached",
            "NOT_APPLICABLE": "Not needed in this run",
        }.get(status, "No additional details")


customer_telegram_discovery_service = CustomerTelegramDiscoveryService()
