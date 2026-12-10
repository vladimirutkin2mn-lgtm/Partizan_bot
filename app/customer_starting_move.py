from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import urlparse
from uuid import UUID

from app.broad_research import (
    PLATFORM_PREVIEW_ATTEMPTS_NAMESPACE,
    BroadResearchService,
    PreviewSearchCooldown,
)
from app.customer_channel_schemas import CustomerStartingMoveView
from app.customer_channels import (
    CHANNEL_LABELS,
    SELECTED_ACQUISITION_CHANNEL_KEY,
)
from app.customer_schemas import (
    CustomerFreeOpportunityView,
    CustomerOpportunityView,
    CustomerResearchEvidenceView,
)
from app.database_advisory_lock import runtime_advisory_lock
from app.distribution_types import DistributionPlatform
from app.icp_service import icp_service
from app.openai_usage import workspace_llm_cost_context
from app.product_intake import product_intake_service
from app.product_revisions import StartingMoveRevision, starting_move_product_revision, starting_move_scope
from app.runtime_store import RuntimeStateStore, get_runtime_store

CUSTOMER_STARTING_MOVE_RESEARCH_NAMESPACE = "customer_starting_move_research"


class CustomerStartingMoveService:
    def __init__(
        self,
        store: RuntimeStateStore | None = None,
        broad_research: BroadResearchService | None = None,
    ) -> None:
        self._store = store or get_runtime_store()
        self._broad_research = broad_research or BroadResearchService(self._store)

    def view(self, project: dict) -> CustomerStartingMoveView | None:
        platform = self._selected_platform(project)
        if platform is None:
            return None

        scope = starting_move_scope(self._store, project)
        move = None
        if project.get("research") and scope.matches(project.get("research_product_revision_id")):
            move = self._full_research_move(project, platform)
        if move is None:
            payload = self._research_payload(project, platform, scope)
            move = self._scoped_research_move(payload, platform)
            preview = project.get("preview") or {}
            if (move is None and preview.get("free_opportunity")
                    and scope.matches(preview.get("research_product_revision_id"))):
                move = self._preview_move(project, platform)
            if move is None:
                move = self._needs_research_move(
                    project, platform, searched=bool(payload and payload.get("status") == "NO_MATCH"),
                )
        return move.model_copy(update={"product_revision_id": scope.revision_id})

    def _require_current_scope(self, project: dict, revision: str | None) -> dict | None:
        saved_project = self._store.get("customer_acquisition_projects", str(project["id"]))
        latest = saved_project or project
        if (
            latest.get("deleted_at")
            or latest.get("customer_account_id") != project.get("customer_account_id")
            or latest.get("product_id") != project.get("product_id")
            or self._selected_platform(latest) != self._selected_platform(project)
            or starting_move_product_revision(self._store, latest) != revision
        ):
            raise ValueError("The product or channel changed. Open the current starting move again.")
        return saved_project

    async def research(self, project: dict) -> CustomerStartingMoveView:
        platform = self._selected_platform(project)
        if platform is None:
            raise ValueError("Choose a starting channel before requesting channel research.")

        revision = starting_move_product_revision(self._store, project)
        key = self._research_key(project, platform, revision)
        with runtime_advisory_lock(self._store, "customer_starting_move_research_inflight", key) as acquired:
            if not acquired:
                raise ValueError(f"{CHANNEL_LABELS[platform]} research is already in progress.")
            return await self._research(project, platform, revision, key)

    async def _research(
        self, project: dict, platform: DistributionPlatform, revision: str | None, key: str,
    ) -> CustomerStartingMoveView:
        self._require_current_scope(project, revision)
        current = self.view(project)
        if current is not None and current.state == "READY":
            return current

        product_id_raw = project.get("product_id")
        if not product_id_raw:
            raise ValueError("Review the product understanding before researching this channel.")
        product_id = UUID(str(product_id_raw))
        try:
            product = product_intake_service.get_product(product_id)
        except KeyError as exc:
            raise ValueError(
                "Review the product understanding before researching this channel."
            ) from exc
        with workspace_llm_cost_context(project["id"], product_id):
            try:
                icp_result = icp_service.get(product_id)
            except KeyError:
                icp_result = await icp_service.generate(product)

            self._require_current_scope(project, revision)
            if platform == DistributionPlatform.TELEGRAM:
                try:
                    opportunity = await self._broad_research.discover_platform_preview(
                        product, icp_result, platform, attempt_scope=key,
                    )
                except PreviewSearchCooldown as cooldown:
                    return self._needs_research_move(project, platform).model_copy(update={
                        "product_revision_id": revision,
                        "title": "Waiting before repeating Telegram research",
                        "rationale": "Each search for the current audience segments was tried recently.",
                        "recommended_action": f"Try again after {cooldown.retry_at:%Y-%m-%d %H:%M:%S UTC}.",
                    })
            else:
                opportunity = await self._broad_research.discover_platform_preview(
                    product, icp_result, platform,
                )
        self._require_current_scope(project, revision)
        source = {"product_id": str(product_id), "product_revision_id": revision}
        searched_at = datetime.now(UTC).isoformat()
        if opportunity is None:
            self._store.put(
                CUSTOMER_STARTING_MOVE_RESEARCH_NAMESPACE,
                key,
                {
                    **source,
                    "status": "NO_MATCH",
                    "platform": platform.value,
                    "searched_at": searched_at,
                },
            )
            return self._needs_research_move(project, platform, searched=True).model_copy(
                update={"product_revision_id": revision},
            )

        label = CHANNEL_LABELS[platform]
        move = CustomerStartingMoveView(
            platform=platform,
            product_revision_id=revision,
            channel_label=label,
            state="READY",
            source="CHANNEL_RESEARCH",
            title=opportunity.title,
            rationale=opportunity.rationale,
            recommended_action=(
                f"Open this researched {label} opportunity, verify the audience context, "
                "and prepare the first channel-native test around this exact evidence. "
                "Do not publish or spend until the separate execution controls are configured."
            ),
            signal_to_watch=(
                "The first measurable acquisition signal tied to this exact researched opportunity."
            ),
            execution_requirement=opportunity.execution_requirement,
            url=opportunity.url,
            provenance=[
                CustomerResearchEvidenceView(
                    query=item.query,
                    title=item.title,
                    url=item.url,
                    snippet=item.snippet,
                )
                for item in opportunity.provenance
            ],
        )
        self._store.put(
            CUSTOMER_STARTING_MOVE_RESEARCH_NAMESPACE,
            key,
            {
                **source,
                "status": "FOUND",
                "platform": platform.value,
                "searched_at": searched_at,
                "move": move.model_dump(mode="json"),
            },
        )
        return move

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(CUSTOMER_STARTING_MOVE_RESEARCH_NAMESPACE)
            self._store.clear_namespace(PLATFORM_PREVIEW_ATTEMPTS_NAMESPACE)

    def _full_research_move(
        self,
        project: dict,
        platform: DistributionPlatform,
    ) -> CustomerStartingMoveView | None:
        research = project.get("research")
        if not isinstance(research, dict):
            return None
        raw_opportunities = research.get("opportunities")
        if not isinstance(raw_opportunities, list):
            return None

        exact: list[CustomerOpportunityView] = []
        broad: list[CustomerOpportunityView] = []
        for raw in raw_opportunities:
            if not isinstance(raw, dict):
                continue
            try:
                opportunity = CustomerOpportunityView.model_validate(raw)
            except ValueError:
                continue
            if (
                opportunity.surface == "EXECUTION_PLATFORM"
                and str(opportunity.platform or "").upper() == platform.value
            ):
                exact.append(opportunity)
                continue
            if self._opportunity_matches_platform(opportunity, platform):
                broad.append(opportunity)

        opportunity = (exact or broad or [None])[0]
        if opportunity is None:
            return None
        label = CHANNEL_LABELS[platform]
        return CustomerStartingMoveView(
            platform=platform,
            channel_label=label,
            state="READY",
            source="FULL_RESEARCH",
            title=opportunity.title,
            rationale=opportunity.rationale or f"Research identified this {label} opportunity.",
            recommended_action=(
                f"Open this researched {label} opportunity, validate the context, and prepare the "
                "first channel-native test around this exact evidence. Do not publish or spend "
                "until the separate execution controls are explicitly configured."
            ),
            signal_to_watch="The first measurable acquisition signal tied to this exact opportunity.",
            execution_requirement=(
                opportunity.execution_requirement
                or (
                    "Research is not execution permission. Channel access and spend remain "
                    "separately controlled."
                )
            ),
            url=opportunity.url,
            provenance=opportunity.provenance,
        )

    @staticmethod
    def _scoped_research_move(
        payload: dict | None,
        platform: DistributionPlatform,
    ) -> CustomerStartingMoveView | None:
        if not isinstance(payload, dict) or payload.get("status") != "FOUND":
            return None
        raw_move = payload.get("move")
        if not isinstance(raw_move, dict):
            return None
        try:
            move = CustomerStartingMoveView.model_validate(raw_move)
        except ValueError:
            return None
        if move.platform != platform or move.state != "READY":
            return None
        return move

    def _preview_move(
        self,
        project: dict,
        platform: DistributionPlatform,
    ) -> CustomerStartingMoveView | None:
        preview = project.get("preview")
        if not isinstance(preview, dict):
            return None
        raw = preview.get("free_opportunity")
        if not isinstance(raw, dict):
            return None
        try:
            opportunity = CustomerFreeOpportunityView.model_validate(raw)
        except ValueError:
            return None
        if not self._opportunity_matches_platform(opportunity, platform):
            return None

        return CustomerStartingMoveView(
            platform=platform,
            channel_label=CHANNEL_LABELS[platform],
            state="READY",
            source="PREVIEW_RESEARCH",
            title=opportunity.title,
            rationale=opportunity.rationale,
            recommended_action=opportunity.recommended_action,
            signal_to_watch=opportunity.signal_to_watch,
            execution_requirement=opportunity.execution_requirement,
            url=opportunity.url,
            provenance=opportunity.provenance,
        )

    def _needs_research_move(
        self,
        project: dict,
        platform: DistributionPlatform,
        *,
        searched: bool = False,
    ) -> CustomerStartingMoveView:
        label = CHANNEL_LABELS[platform]
        if searched:
            title = f"No strong {label} opportunity found yet"
            rationale = (
                f"Partizan searched {label} for this product and audience, but no source evidence "
                "cleared the bar for a concrete first move."
            )
            recommended_action = (
                f"Keep {label} as the research focus and retry when there is stronger public "
                "evidence. Do not connect an account or fund a test just to force a move."
            )
            if platform == DistributionPlatform.TELEGRAM:
                recommended_action = (
                    "Search again to try another audience segment. "
                    "Each distinct search can run once in 24 hours."
                )
        else:
            title = f"Research {label} before taking action"
            rationale = (
                f"You chose {label} as the starting focus, but Partizan does not yet have "
                "a channel-specific opportunity backed by source evidence."
            )
            recommended_action = (
                f"Research {label} until Partizan has a concrete opportunity. "
                "Do not connect an account or fund a test just to force a move."
            )
        return CustomerStartingMoveView(
            platform=platform,
            channel_label=label,
            state="NEEDS_RESEARCH",
            source="SELECTED_CHANNEL",
            title=title,
            rationale=rationale,
            recommended_action=recommended_action,
            signal_to_watch="A concrete channel-specific opportunity with source evidence.",
            execution_requirement=(
                "Research only. No execution permission, account connection or acquisition spend "
                "is required to close this evidence gap."
            ),
        )

    @classmethod
    def _opportunity_matches_platform(
        cls,
        opportunity: CustomerFreeOpportunityView | CustomerOpportunityView,
        platform: DistributionPlatform,
    ) -> bool:
        direct = getattr(opportunity, "platform", None)
        if direct and str(direct).upper() == platform.value:
            return True

        urls: list[str] = []
        if opportunity.url is not None:
            urls.append(str(opportunity.url))
        urls.extend(str(item.url) for item in opportunity.provenance if item.url is not None)
        return any(cls._url_matches_platform(url, platform) for url in urls)

    @staticmethod
    def _url_matches_platform(url: str, platform: DistributionPlatform) -> bool:
        try:
            host = (urlparse(url).hostname or "").lower().rstrip(".")
        except ValueError:
            return False
        if platform == DistributionPlatform.REDDIT:
            return host == "reddit.com" or host.endswith(".reddit.com")
        if platform == DistributionPlatform.TELEGRAM:
            return host in {"t.me", "telegram.me"} or host.endswith(".t.me")
        if platform == DistributionPlatform.INSTAGRAM:
            return (
                host == "instagram.com"
                or host.endswith(".instagram.com")
                or host == "facebook.com"
                or host.endswith(".facebook.com")
            )
        if platform == DistributionPlatform.TIKTOK:
            return host == "tiktok.com" or host.endswith(".tiktok.com")
        return False

    @staticmethod
    def _selected_platform(project: dict) -> DistributionPlatform | None:
        raw = project.get(SELECTED_ACQUISITION_CHANNEL_KEY)
        if raw is None:
            return None
        try:
            return DistributionPlatform(str(raw).strip().upper())
        except ValueError:
            return None

    def _research_payload(
        self, project: dict, platform: DistributionPlatform, scope: StartingMoveRevision,
    ) -> dict | None:
        payload = self._store.get(
            CUSTOMER_STARTING_MOVE_RESEARCH_NAMESPACE,
            self._research_key(project, platform, scope.revision_id),
        )
        if payload is None and scope.legacy_possible:
            payload = self._store.get(
                CUSTOMER_STARTING_MOVE_RESEARCH_NAMESPACE, f"{project['id']}:{platform.value}",
            )
        if (
            not payload
            or payload.get("product_id") not in (None, str(project.get("product_id")))
            or not scope.matches(payload.get("product_revision_id"))
        ):
            return None
        return payload

    @staticmethod
    def _research_key(project: dict, platform: DistributionPlatform, revision: str | None) -> str:
        return f"{project['id']}:{project.get('product_id')}:{platform.value}:{revision or 'unversioned'}"


customer_starting_move_service = CustomerStartingMoveService()
