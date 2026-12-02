from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import httpx

from app.meta_campaign_delivery import (
    META_AD_SET_OPTIMIZATION,
    META_CAMPAIGN_OBJECTIVE,
    MetaPlacement,
)
from app.meta_direct_billing import META_DIRECT_BILLING_EXECUTION_BLOCKER
from app.paid_provider_connections import MetaAccountMode, PaidProviderConnectionView


class MetaMarketingApiError(RuntimeError):
    def __init__(self, message: str, *, ambiguous: bool = False) -> None:
        super().__init__(message)
        self.ambiguous = ambiguous


@dataclass(frozen=True, slots=True)
class MetaCampaignState:
    campaign_id: str
    configured_status: str
    effective_status: str


@dataclass(frozen=True, slots=True)
class MetaCampaignInsights:
    campaign_id: str
    spend: float
    impressions: int
    clicks: int
    account_currency: str | None = None


class MetaMarketingApiClient(Protocol):
    def create_campaign(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        name: str,
        spend_cap_minor_units: int | None = None,
    ) -> str: ...

    def create_ad_set(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        campaign_id: str,
        name: str,
        daily_budget_minor_units: int,
        lifetime_budget_minor_units: int | None = None,
        end_time: str | None = None,
        placement: MetaPlacement | None = None,
    ) -> str: ...

    def verify_staged_ad_set(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        ad_set_id: str,
        campaign_id: str,
        placement: MetaPlacement,
    ) -> None: ...

    def create_ad_creative(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        name: str,
        destination_url: str,
        primary_text: str,
        headline: str,
        cta_type: str = "LEARN_MORE",
    ) -> str: ...

    def create_ad(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        ad_set_id: str,
        creative_id: str,
        name: str,
    ) -> str: ...

    def set_status(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        object_id: str,
        status: str,
    ) -> None: ...

    def get_campaign_state(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        campaign_id: str,
    ) -> MetaCampaignState: ...

    def get_campaign_insights(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        campaign_id: str,
    ) -> MetaCampaignInsights: ...


class HttpxMetaMarketingApiClient:
    def __init__(self, timeout_seconds: float = 20.0) -> None:
        self._timeout_seconds = timeout_seconds

    def create_campaign(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        name: str,
        spend_cap_minor_units: int | None = None,
    ) -> str:
        budget = {}
        if connection.account_mode == MetaAccountMode.PARTIZAN_MANAGED:
            if not spend_cap_minor_units or spend_cap_minor_units <= 0:
                raise MetaMarketingApiError("Managed Meta campaigns require a spend cap")
            budget = {"spend_cap": str(spend_cap_minor_units)}
        return self._post_id(
            connection=connection,
            access_token=access_token,
            path=f"act_{connection.ad_account_id}/campaigns",
            data={
                "name": name,
                "objective": META_CAMPAIGN_OBJECTIVE,
                "special_ad_categories": json.dumps(connection.special_ad_categories),
                "status": "PAUSED",
                "buying_type": "AUCTION",
                **budget,
            },
        )

    def create_ad_set(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        campaign_id: str,
        name: str,
        daily_budget_minor_units: int,
        lifetime_budget_minor_units: int | None = None,
        end_time: str | None = None,
        placement: MetaPlacement | None = None,
    ) -> str:
        targeting: dict[str, object] = {"geo_locations": {"countries": connection.country_codes}}
        budget = {"daily_budget": str(daily_budget_minor_units)}
        if connection.account_mode == MetaAccountMode.PARTIZAN_MANAGED:
            if placement is None:
                raise MetaMarketingApiError("Managed Meta ad sets require an explicit placement")
            if placement.requires_instagram and not connection.instagram_actor_id:
                raise MetaMarketingApiError("The selected placement requires an Instagram identity")
            targeting["publisher_platforms"] = list(placement.publisher_platforms)
            if not lifetime_budget_minor_units or lifetime_budget_minor_units <= 0 or not end_time:
                raise MetaMarketingApiError("Managed Meta ad sets require a lifetime budget and end_time")
            deadline = datetime.fromisoformat(end_time)
            if deadline.tzinfo is None or deadline <= datetime.now(UTC):
                raise MetaMarketingApiError("Managed Meta end_time must be in the future with timezone")
            budget = {
                "lifetime_budget": str(lifetime_budget_minor_units), "end_time": end_time,
                "start_time": datetime.now(UTC).isoformat(),
            }
        return self._post_id(
            connection=connection,
            access_token=access_token,
            path=f"act_{connection.ad_account_id}/adsets",
            data={
                "name": name,
                "campaign_id": campaign_id,
                "status": "PAUSED",
                "billing_event": "IMPRESSIONS",
                "optimization_goal": META_AD_SET_OPTIMIZATION,
                "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
                **budget,
                "targeting": json.dumps(targeting),
            },
        )

    def verify_staged_ad_set(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        ad_set_id: str,
        campaign_id: str,
        placement: MetaPlacement,
    ) -> None:
        payload = self._get_json(
            connection=connection,
            access_token=access_token,
            path=ad_set_id,
            params={"fields": "id,campaign_id,configured_status,optimization_goal,targeting"},
        )
        targeting = payload.get("targeting")
        platforms = targeting.get("publisher_platforms") if isinstance(targeting, dict) else None
        if (
            str(payload.get("id")) != ad_set_id
            or str(payload.get("campaign_id")) != campaign_id
            or payload.get("configured_status") != "PAUSED"
            or payload.get("optimization_goal") != META_AD_SET_OPTIMIZATION
            or not isinstance(platforms, list)
            or sorted(str(platform) for platform in platforms) != sorted(placement.publisher_platforms)
        ):
            raise MetaMarketingApiError("Meta ad set did not confirm its paused placement and optimization")

    def create_ad_creative(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        name: str,
        destination_url: str,
        primary_text: str,
        headline: str,
        cta_type: str = "LEARN_MORE",
    ) -> str:
        link_data = {
            "call_to_action": {"type": cta_type},
            "link": destination_url,
            "message": primary_text,
            "name": headline,
            "picture": str(connection.default_image_url),
        }
        object_story_spec: dict[str, object] = {
            "page_id": connection.page_id,
            "link_data": link_data,
        }
        if connection.instagram_actor_id:
            instagram_field = "instagram_actor_id"
            if connection.account_mode == MetaAccountMode.PARTIZAN_MANAGED:
                major_version = int(connection.api_version.split(".", 1)[0][1:])
                if major_version >= 22:
                    instagram_field = "instagram_user_id"
            object_story_spec[instagram_field] = connection.instagram_actor_id
        return self._post_id(
            connection=connection,
            access_token=access_token,
            path=f"act_{connection.ad_account_id}/adcreatives",
            data={
                "name": name,
                "object_story_spec": json.dumps(object_story_spec),
            },
        )

    def create_ad(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        ad_set_id: str,
        creative_id: str,
        name: str,
    ) -> str:
        return self._post_id(
            connection=connection,
            access_token=access_token,
            path=f"act_{connection.ad_account_id}/ads",
            data={
                "name": name,
                "status": "PAUSED",
                "adset_id": ad_set_id,
                "creative": json.dumps({"creative_id": creative_id}),
            },
        )

    def set_status(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        object_id: str,
        status: str,
    ) -> None:
        if status.upper() == "ACTIVE" and connection.account_mode == MetaAccountMode.PARTIZAN_MANAGED:
            # Includes raw operator activation and customer resume paths. PAUSED
            # remains available while the final launch preflight is still pending.
            raise MetaMarketingApiError(META_DIRECT_BILLING_EXECUTION_BLOCKER)
        self._post_json(
            connection=connection,
            access_token=access_token,
            path=object_id,
            data={"status": status},
        )

    def get_campaign_state(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        campaign_id: str,
    ) -> MetaCampaignState:
        payload = self._get_json(
            connection=connection,
            access_token=access_token,
            path=campaign_id,
            params={"fields": "id,configured_status,effective_status"},
        )
        return MetaCampaignState(
            campaign_id=str(payload.get("id") or campaign_id),
            configured_status=str(payload.get("configured_status") or "UNKNOWN"),
            effective_status=str(payload.get("effective_status") or "UNKNOWN"),
        )

    def get_campaign_insights(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        campaign_id: str,
    ) -> MetaCampaignInsights:
        payload = self._get_json(
            connection=connection,
            access_token=access_token,
            path=f"{campaign_id}/insights",
            params={
                "fields": "campaign_id,spend,impressions,clicks,account_currency",
                "date_preset": "maximum",
            },
        )
        rows = payload.get("data") if isinstance(payload, dict) else None
        row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
        if connection.account_mode == MetaAccountMode.PARTIZAN_MANAGED:
            from app.meta_budget import usd_cents

            try:
                if len(rows or []) != 1 or row.get("campaign_id") != campaign_id:
                    raise ValueError("Expected one exact campaign insight row")
                if row.get("account_currency") != "USD":
                    raise ValueError("Expected a USD campaign report")
                usd_cents(row.get("spend"))
            except (ValueError, TypeError) as exc:
                raise MetaMarketingApiError("Managed Meta spend report could not be verified") from exc
        return MetaCampaignInsights(
            campaign_id=str(row.get("campaign_id") or campaign_id),
            spend=self._float(row.get("spend")),
            impressions=self._int(row.get("impressions")),
            clicks=self._int(row.get("clicks")),
            account_currency=(
                str(row["account_currency"]) if row.get("account_currency") else None
            ),
        )

    def _post_id(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        path: str,
        data: dict[str, str],
    ) -> str:
        payload = self._post_json(
            connection=connection,
            access_token=access_token,
            path=path,
            data=data,
        )
        identifier = payload.get("id") if isinstance(payload, dict) else None
        if not identifier:
            raise MetaMarketingApiError(
                "Meta Marketing API response did not include an object id",
                ambiguous=True,
            )
        return str(identifier)

    def _post_json(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        path: str,
        data: dict[str, str],
    ) -> dict:
        url = f"https://graph.facebook.com/{connection.api_version}/{path}"
        try:
            response = httpx.post(
                url,
                data=data,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=self._timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise MetaMarketingApiError(
                "Meta Marketing API request failed",
                ambiguous=True,
            ) from exc
        return self._parse_response(response, mutation=True)

    def _get_json(
        self,
        *,
        connection: PaidProviderConnectionView,
        access_token: str,
        path: str,
        params: dict[str, str],
    ) -> dict:
        url = f"https://graph.facebook.com/{connection.api_version}/{path}"
        try:
            response = httpx.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=self._timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise MetaMarketingApiError("Meta Marketing API request failed") from exc
        return self._parse_response(response, mutation=False)

    def _parse_response(self, response: httpx.Response, *, mutation: bool) -> dict:
        if response.status_code >= 400:
            message = "Meta Marketing API rejected the request"
            try:
                payload = response.json()
                error = payload.get("error") if isinstance(payload, dict) else None
                if isinstance(error, dict) and error.get("message"):
                    message = f"Meta Marketing API rejected the request: {error['message']}"
            except ValueError:
                pass
            raise MetaMarketingApiError(
                message[:1000],
                ambiguous=mutation and response.status_code >= 500,
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise MetaMarketingApiError(
                "Meta Marketing API returned invalid JSON",
                ambiguous=mutation,
            ) from exc
        if not isinstance(payload, dict):
            raise MetaMarketingApiError(
                "Meta Marketing API returned an invalid object",
                ambiguous=mutation,
            )
        return payload

    def _float(self, value: object) -> float:
        try:
            return max(0.0, float(value or 0))
        except (TypeError, ValueError):
            return 0.0

    def _int(self, value: object) -> int:
        try:
            return max(0, int(float(value or 0)))
        except (TypeError, ValueError):
            return 0
