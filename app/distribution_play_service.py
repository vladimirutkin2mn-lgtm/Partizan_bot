from uuid import UUID

from app.distribution_play_planner import DistributionPlayPlanner
from app.distribution_play_schemas import (
    DistributionPlayGenerationResponse,
    DistributionPlayStatus,
    DistributionPlayView,
    DistributionTacticClass,
)
from app.distribution_schemas import (
    AudienceDistributionMapView,
    CampaignSlotView,
    CommunityPolicyView,
    DistributionIdentityView,
)
from app.distribution_types import DistributionPlatform
from app.product_revisions import assert_source_current, require_current_result
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.schemas import ProductProfileView

DISTRIBUTION_PLAY_NAMESPACE = "distribution_play_generation"


class InMemoryDistributionPlayService:
    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()

    def generate(
        self,
        product: ProductProfileView,
        distribution_map: AudienceDistributionMapView,
        *,
        identities: list[DistributionIdentityView] | None = None,
        community_policies: list[CommunityPolicyView] | None = None,
        campaign_slots: list[CampaignSlotView] | None = None,
        allow_empty_refresh: bool = False,
    ) -> DistributionPlayGenerationResponse | None:
        revision = assert_source_current(self._store, product)
        require_current_result(self._store, product.id, distribution_map.product_revision_id)
        planned = self.plan(
            product, distribution_map, identities=identities,
            community_policies=community_policies, campaign_slots=campaign_slots,
        )
        planned = [play.model_copy(update={"product_revision_id": revision}) for play in planned]
        previous = self._store.get(DISTRIBUTION_PLAY_NAMESPACE, str(product.id))
        outreach = self._persisted_outreach_plays(product.id, previous)
        plays = planned + [play for play in outreach if play.id not in {item.id for item in planned}]
        if (allow_empty_refresh and not plays and distribution_map.opportunity_count == 0
                and not distribution_map.opportunities):
            # A successful but empty refresh retires the old plan. Do not remove an
            # outreach play registered by another worker while this one was planning.
            if previous is not None and not self._store.replace_snapshots([
                (DISTRIBUTION_PLAY_NAMESPACE, str(product.id), previous, None),
            ]):
                raise RuntimeError("Distribution portfolio changed during empty refresh")
            return None
        if not plays:
            raise RuntimeError("Distribution play planning produced no MVP tactics")

        response = self._response(product.id, plays)
        response = response.model_copy(update={"product_revision_id": revision})
        self._persist(response)
        return response

    def plan(
        self,
        product: ProductProfileView,
        distribution_map: AudienceDistributionMapView,
        *,
        identities: list[DistributionIdentityView] | None = None,
        community_policies: list[CommunityPolicyView] | None = None,
        campaign_slots: list[CampaignSlotView] | None = None,
    ) -> list[DistributionPlayView]:
        """Preview current eligibility without replacing the saved execution portfolio."""
        distribution_map = self._apply_telegram_publisher_preflight(distribution_map)
        return DistributionPlayPlanner().plan(
            product=product,
            distribution_map=distribution_map,
            identities=identities,
            community_policies=community_policies,
            campaign_slots=campaign_slots,
        )

    def register(self, play: DistributionPlayView) -> DistributionPlayGenerationResponse:
        if play.tactic_class != DistributionTacticClass.OUTREACH:
            raise ValueError("Only OUTREACH plays may be registered outside the planner")
        try:
            current = self.get(play.product_id)
            plays = list(current.plays)
        except KeyError:
            plays = []
        if any(item.id == play.id for item in plays):
            return self._response(play.product_id, plays)
        plays.append(play)
        plays.sort(
            key=lambda item: (
                item.status != DistributionPlayStatus.READY,
                -item.priority_score,
                item.tactic_id,
                str(item.opportunity_id),
            )
        )
        response = self._response(play.product_id, plays)
        self._persist(response)
        return response

    def get(self, product_id: UUID) -> DistributionPlayGenerationResponse:
        # Discovery runs in a different process from customer review/approval.
        # Resolve both new and removed play IDs against the shared snapshot.
        payload = self._store.get(DISTRIBUTION_PLAY_NAMESPACE, str(product_id))
        if payload is None:
            raise KeyError(product_id)
        result = DistributionPlayGenerationResponse.model_validate(payload)
        require_current_result(self._store, product_id, result.product_revision_id)
        return result

    def find(self, product_id: UUID, play_id: UUID) -> DistributionPlayView:
        result = self.get(product_id)
        play = next((item for item in result.plays if item.id == play_id), None)
        if play is None:
            raise KeyError(play_id)
        return play

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(DISTRIBUTION_PLAY_NAMESPACE)

    @staticmethod
    def _apply_telegram_publisher_preflight(
        distribution_map: AudienceDistributionMapView,
    ) -> AudienceDistributionMapView:
        """Translate account-specific preflight into planner capability truth.

        Native research answers whether the community surface exists. Publisher preflight
        answers whether the connected customer account can use that surface now. Keep the
        planner strict, but make the READY preflight the source of truth for the account-
        specific capability that native research alone cannot prove.
        """
        updated = []
        changed = False
        for opportunity in distribution_map.opportunities:
            if opportunity.platform != DistributionPlatform.TELEGRAM:
                updated.append(opportunity)
                continue
            metadata = (
                dict(opportunity.metadata)
                if isinstance(opportunity.metadata, dict)
                else {}
            )
            preflight = metadata.get("publisher_participation_preflight")
            if not isinstance(preflight, dict):
                updated.append(opportunity)
                continue
            mode = str(
                preflight.get("action_target_mode")
                or metadata.get("action_target_mode")
                or ""
            ).upper()
            status = str(preflight.get("status") or "").upper()
            capabilities = (
                dict(metadata.get("surface_capabilities"))
                if isinstance(metadata.get("surface_capabilities"), dict)
                else {}
            )
            ready = status == "READY"
            if mode == "CHANNEL_COMMENT":
                capabilities["comment"] = "AVAILABLE" if ready else "UNAVAILABLE"
            elif mode == "GROUP_REPLY":
                capabilities["reply"] = "AVAILABLE" if ready else "UNAVAILABLE"
            elif mode == "STANDALONE_POST":
                capabilities["standalone_post"] = "AVAILABLE" if ready else "UNAVAILABLE"
                capabilities["publisher_permission_verified"] = ready
            else:
                updated.append(opportunity)
                continue
            metadata["surface_capabilities"] = capabilities
            updated.append(opportunity.model_copy(update={"metadata": metadata}))
            changed = True
        if not changed:
            return distribution_map
        return distribution_map.model_copy(update={"opportunities": updated})

    def _persisted_outreach_plays(self, product_id: UUID, payload: dict | None) -> list[DistributionPlayView]:
        if payload is None:
            return []
        current = DistributionPlayGenerationResponse.model_validate(payload)
        try:
            require_current_result(self._store, product_id, current.product_revision_id)
        except KeyError:
            return []
        return [
            play
            for play in current.plays
            if play.tactic_class == DistributionTacticClass.OUTREACH
        ]

    def _response(
        self,
        product_id: UUID,
        plays: list[DistributionPlayView],
    ) -> DistributionPlayGenerationResponse:
        ready_count = sum(play.status == DistributionPlayStatus.READY for play in plays)
        return DistributionPlayGenerationResponse(
            product_id=product_id,
            product_revision_id=next((p.product_revision_id for p in plays if p.product_revision_id), None),
            play_count=len(plays),
            ready_count=ready_count,
            blocked_count=len(plays) - ready_count,
            plays=plays,
        )

    def _persist(self, response: DistributionPlayGenerationResponse) -> None:
        self._store.put(
            DISTRIBUTION_PLAY_NAMESPACE,
            str(response.product_id),
            response.model_dump(mode="json"),
        )


distribution_play_service = InMemoryDistributionPlayService()
