from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from enum import StrEnum
from ipaddress import ip_address
from typing import Protocol
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl

from app.config import get_settings
from app.creative_assets import CreativeReadinessStatus, creative_asset_service
from app.creative_blob_store import creative_blob_store
from app.customer_execution_boundary import require_customer_bound_mutation_scope
from app.distribution_control_plane_service import distribution_control_plane_service
from app.distribution_execution_schemas import (
    DistributionActionExecutionRequest,
    DistributionExecutionPlanView,
)
from app.distribution_execution_service import distribution_execution_service
from app.distribution_schemas import DistributionActionView
from app.distribution_types import (
    DistributionActionStatus,
    DistributionActionType,
    DistributionPlatform,
)
from app.meta_budget import MetaBudgetService
from app.meta_direct_billing import MetaDirectBillingService
from app.meta_marketing_api import (
    HttpxMetaMarketingApiClient,
    MetaMarketingApiClient,
    MetaMarketingApiError,
)
from app.meta_preview_binding import resolve_meta_preview
from app.paid_campaign import PaidCampaignLaunchMode, PaidCampaignSpecService
from app.paid_provider_connections import MetaAccountMode, PaidProviderConnectionService
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_publication_language import PUBLICATION_LANGUAGE_NOTICE, action_language_allowed
from app.tiktok_marketing_api import (
    HttpxTikTokMarketingApiClient,
    TikTokMarketingApiClient,
    TikTokMarketingApiError,
)
from app.tiktok_paid_provider import TikTokPaidProviderConnectionService

EXECUTION_ADAPTER_RECEIPT_NAMESPACE = "distribution_execution_adapter_receipt"
_SECRET_ENV_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,120}$")
_TELEGRAM_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{5,32}$")


class AdapterExecutionOutcome(StrEnum):
    IN_PROGRESS = "IN_PROGRESS"
    EXECUTED = "EXECUTED"
    STAGED = "STAGED"
    ASSISTED = "ASSISTED"
    UNAVAILABLE = "UNAVAILABLE"
    FAILED = "FAILED"


class DistributionAdapterExecuteRequest(BaseModel):
    retry: bool = False


class ExecutionAdapterReceipt(BaseModel):
    action_id: UUID
    adapter_name: str = Field(min_length=1, max_length=120)
    provider: str = Field(min_length=1, max_length=120)
    outcome: AdapterExecutionOutcome
    message: str = Field(min_length=1, max_length=2000)
    requires_operator_confirmation: bool = False
    external_reference: str | None = Field(default=None, max_length=500)
    executed_url: HttpUrl | None = None
    metadata: dict = Field(default_factory=dict)
    created_at: datetime


class DistributionAdapterExecutionView(BaseModel):
    receipt: ExecutionAdapterReceipt
    plan: DistributionExecutionPlanView


class ExecutionAdapter(Protocol):
    name: str
    provider: str

    def supports(self, action: DistributionActionView) -> bool: ...

    def execute(self, action: DistributionActionView) -> ExecutionAdapterReceipt: ...


class SecretResolver(Protocol):
    def resolve(self, name: str) -> str | None: ...


class EnvironmentSecretResolver:
    def resolve(self, name: str) -> str | None:
        value = os.getenv(name)
        return value if value and value.strip() else None


class TelegramBotClient(Protocol):
    def send_message(self, *, token: str, chat_id: str, text: str) -> dict: ...


class UrlLibTelegramBotClient:
    def send_message(self, *, token: str, chat_id: str, text: str) -> dict:
        encoded_token = quote(token, safe=":-_")
        endpoint = f"https://api.telegram.org/bot{encoded_token}/sendMessage"
        body = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
        request = Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=15) as response:  # noqa: S310
                payload = json.loads(response.read().decode("utf-8"))
        except Exception:
            raise RuntimeError("Telegram Bot API request failed") from None
        if not payload.get("ok") or not isinstance(payload.get("result"), dict):
            raise RuntimeError("Telegram Bot API rejected sendMessage")
        return payload["result"]


class TelegramBotExecutionAdapter:
    name = "telegram-bot-send-message"
    provider = "telegram-bot-api"

    def __init__(
        self,
        client: TelegramBotClient | None = None,
        secret_resolver: SecretResolver | None = None,
    ) -> None:
        self._client = client or UrlLibTelegramBotClient()
        self._secret_resolver = secret_resolver or EnvironmentSecretResolver()

    def supports(self, action: DistributionActionView) -> bool:
        if (
            action.platform != DistributionPlatform.TELEGRAM
            or action.action_type != DistributionActionType.STANDALONE_POST
            or action.distribution_identity_id is None
        ):
            return False
        try:
            identity = distribution_control_plane_service.get_identity(
                action.distribution_identity_id
            )
        except KeyError:
            return False
        return (
            str(identity.profile_config.get("execution_provider", "")).strip().lower()
            == "telegram_bot"
        )

    def execute(self, action: DistributionActionView) -> ExecutionAdapterReceipt:
        if action.distribution_identity_id is None:
            return self._unavailable(
                action,
                "Telegram execution requires a Distribution Identity",
            )

        identity = distribution_control_plane_service.get_identity(
            action.distribution_identity_id
        )
        config = identity.profile_config
        token_env = str(config.get("bot_token_env", "")).strip()
        if not token_env:
            return self._unavailable(
                action,
                "Telegram identity has no bot_token_env secret reference",
            )
        if not _SECRET_ENV_PATTERN.fullmatch(token_env):
            return self._unavailable(action, "Telegram bot token env reference is invalid")

        try:
            chat_id = self._chat_id_from_target(action)
        except ValueError as exc:
            return self._unavailable(action, str(exc))

        allowed_targets = {
            self._normalize_chat_id(str(value))
            for value in config.get("allowed_execution_targets", [])
            if str(value).strip()
        }
        if not allowed_targets or chat_id not in allowed_targets:
            return self._unavailable(
                action,
                "Telegram target is not explicitly allowlisted for this Distribution Identity",
            )

        if not str(action.content_text or "").strip():
            return self._unavailable(action, "Telegram standalone post has no approved content")
        try:
            experiment = distribution_execution_service.get_experiment(action.experiment_id)
        except KeyError:
            return self._unavailable(action, "Telegram action has no DistributionExperiment")
        if not action_language_allowed(get_runtime_store(), experiment.product_id, action):
            return self._unavailable(action, PUBLICATION_LANGUAGE_NOTICE)

        try:
            token = self._secret_resolver.resolve(token_env)
        except ValueError as exc:
            return self._unavailable(action, str(exc))
        if token is None:
            return self._unavailable(
                action,
                f"Telegram bot token secret is not configured in {token_env}",
            )

        try:
            result = self._client.send_message(
                token=token,
                chat_id=chat_id,
                text=str(action.content_text),
            )
        except Exception:
            return ExecutionAdapterReceipt(
                action_id=action.id,
                adapter_name=self.name,
                provider=self.provider,
                outcome=AdapterExecutionOutcome.FAILED,
                message=(
                    "Telegram Bot API execution failed with an unknown remote result; "
                    "reconcile before any retry."
                ),
                requires_operator_confirmation=True,
                metadata={
                    "platform": action.platform.value,
                    "chat_id": chat_id,
                    "secret_env": token_env,
                    "provider_result_ambiguous": True,
                },
                created_at=datetime.now(UTC),
            )

        message_id = result.get("message_id")
        if not isinstance(message_id, int):
            return ExecutionAdapterReceipt(
                action_id=action.id,
                adapter_name=self.name,
                provider=self.provider,
                outcome=AdapterExecutionOutcome.FAILED,
                message=(
                    "Telegram response did not contain a valid message_id; remote result is "
                    "ambiguous and must be reconciled before retry."
                ),
                requires_operator_confirmation=True,
                metadata={
                    "platform": action.platform.value,
                    "chat_id": chat_id,
                    "secret_env": token_env,
                    "provider_result_ambiguous": True,
                },
                created_at=datetime.now(UTC),
            )

        username = chat_id.removeprefix("@")
        executed_url = f"https://t.me/{username}/{message_id}"
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.EXECUTED,
            message="Telegram Bot API confirmed sendMessage execution.",
            external_reference=f"telegram:{chat_id}:{message_id}",
            executed_url=executed_url,
            metadata={
                "platform": action.platform.value,
                "chat_id": chat_id,
                "message_id": message_id,
                "secret_env": token_env,
            },
            created_at=datetime.now(UTC),
        )

    def _chat_id_from_target(self, action: DistributionActionView) -> str:
        if action.target_url is None:
            raise ValueError("Telegram standalone post requires a public target URL")
        parts = urlsplit(str(action.target_url))
        if parts.scheme != "https" or parts.netloc.lower() not in {"t.me", "www.t.me"}:
            raise ValueError(
                "Telegram Bot adapter accepts only public https://t.me/<username> targets"
            )
        path_parts = [part for part in parts.path.split("/") if part]
        if len(path_parts) != 1:
            raise ValueError(
                "Telegram Bot adapter requires a chat surface, not a message/invite URL"
            )
        username = path_parts[0]
        if username.startswith("+") or username.lower() == "joinchat":
            raise ValueError("Telegram private invite targets are not supported")
        if not _TELEGRAM_USERNAME_PATTERN.fullmatch(username):
            raise ValueError("Telegram public target username is invalid")
        return self._normalize_chat_id(username)

    def _normalize_chat_id(self, value: str) -> str:
        normalized = value.strip().removeprefix("@").lower()
        return f"@{normalized}"

    def _unavailable(
        self,
        action: DistributionActionView,
        message: str,
    ) -> ExecutionAdapterReceipt:
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.UNAVAILABLE,
            message=message,
            metadata={"platform": action.platform.value},
            created_at=datetime.now(UTC),
        )


class AssistedCommunityExecutionAdapter:
    name = "assisted-community"
    provider = "operator"

    _ACTION_TYPES = {
        DistributionActionType.COMMENT,
        DistributionActionType.REPLY,
        DistributionActionType.STANDALONE_POST,
    }

    def supports(self, action: DistributionActionView) -> bool:
        return action.action_type in self._ACTION_TYPES

    def execute(self, action: DistributionActionView) -> ExecutionAdapterReceipt:
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.ASSISTED,
            message=(
                "This third-party community action is prepared and approved, but the current "
                "MVP has no verified universal platform execution path for this target. Complete "
                "the action through the approved operator flow, then use mark-executed with the "
                "real external reference."
            ),
            requires_operator_confirmation=True,
            metadata={
                "platform": action.platform.value,
                "action_type": action.action_type.value,
                "target_url": str(action.target_url) if action.target_url else None,
            },
            created_at=datetime.now(UTC),
        )


class UnavailableOwnedExecutionAdapter:
    name = "owned-content-unavailable"
    provider = "not-configured"

    def supports(self, action: DistributionActionView) -> bool:
        return action.action_type == DistributionActionType.ORGANIC_VIDEO

    def execute(self, action: DistributionActionView) -> ExecutionAdapterReceipt:
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.UNAVAILABLE,
            message=(
                "No compliant owned-content execution provider is configured for this identity. "
                "For TikTok, Direct Post must use a connected creator flow and the required "
                "platform approval/audit before public automated posting is treated as supported."
            ),
            metadata={
                "platform": action.platform.value,
                "action_type": action.action_type.value,
            },
            created_at=datetime.now(UTC),
        )


class MetaAdsExecutionAdapter:
    name = "meta-ads-create-paused"
    provider = "meta-marketing-api"

    def __init__(
        self,
        *,
        client: MetaMarketingApiClient | None = None,
        secret_resolver: SecretResolver | None = None,
        connection_service: PaidProviderConnectionService | None = None,
        spec_service: PaidCampaignSpecService | None = None,
        budget_service: MetaBudgetService | None = None,
    ) -> None:
        self._client = client or HttpxMetaMarketingApiClient()
        self._secret_resolver = secret_resolver or EnvironmentSecretResolver()
        self._connection_service = connection_service or PaidProviderConnectionService()
        self._spec_service = spec_service or PaidCampaignSpecService()
        self._budget_service = budget_service or MetaBudgetService()

    def supports(self, action: DistributionActionView) -> bool:
        return (
            action.platform == DistributionPlatform.INSTAGRAM
            and action.action_type == DistributionActionType.PAID_CAMPAIGN
        )

    def execute(self, action: DistributionActionView) -> ExecutionAdapterReceipt:
        if action.experiment_id is None:
            return self._failed(action, "Paid action has no DistributionExperiment")
        experiment = distribution_execution_service.get_experiment(action.experiment_id)
        connection = self._connection_service.get_meta(experiment.product_id)
        if connection is None:
            return self._unavailable(action, "No Meta paid provider connection is configured")
        if connection.status.value != "ACTIVE":
            return self._unavailable(action, "Meta paid provider connection is not ACTIVE")

        spec = self._spec_service.get(action.id)
        if spec is None:
            return self._failed(action, "PaidCampaignSpec is required before Meta execution")
        if spec.platform != DistributionPlatform.INSTAGRAM:
            return self._failed(action, "PaidCampaignSpec platform does not match Meta adapter")
        if spec.launch_mode != PaidCampaignLaunchMode.CREATE_PAUSED:
            return self._failed(action, "Meta adapter only supports CREATE_PAUSED")

        managed = connection.account_mode == MetaAccountMode.PARTIZAN_MANAGED
        delivery = getattr(spec, "meta_delivery", None)
        if managed and delivery is None:
            return self._unavailable(action, "Choose Meta placements and prepare a new campaign")
        if delivery is not None:
            if not managed:
                return self._unavailable(action, "The prepared campaign requires a Partizan Meta account")
            if delivery.placement.requires_instagram and not connection.instagram_actor_id:
                return self._unavailable(action, "The selected placement requires an Instagram identity")

        preview_ref = getattr(spec, "meta_preview", None)
        preview = None
        asset_id = None
        if preview_ref is not None:
            try:
                preview = resolve_meta_preview(action, experiment.product_id, preview_ref)
                image_url = self._preview_image_url(preview.image_blob_id)
            except (ValueError, KeyError) as exc:
                return self._unavailable(action, str(exc))
            if str(spec.destination_url) != str(action.tracking_url):
                return self._failed(action, "The Meta ad tracking link differs from the prepared action")
            primary_text, headline = preview.primary_text, preview.headline
        else:
            if getattr(action, "operational_metadata", {}).get("meta_preview"):
                return self._failed(action, "The paid campaign spec is missing its Meta preview version")
            readiness = creative_asset_service.readiness(action.id)
            image_url = connection.default_image_url
            if (
                readiness.status == CreativeReadinessStatus.READY
                and readiness.selected_asset is not None
                and readiness.selected_asset.public_url is not None
            ):
                image_url = readiness.selected_asset.public_url
                asset_id = readiness.selected_asset.id
            if image_url is None:
                return self._unavailable(
                    action,
                    "Meta staging requires a provider-ready action CreativeAsset with a public image URL",
                )
            primary_text = self._primary_text(spec.creative_brief)
            headline = str(spec.creative_brief.get("product_name") or "Partizan campaign")[:255]
        creative_settings = {"default_image_url": image_url}
        if delivery is not None and not delivery.placement.requires_instagram:
            creative_settings["instagram_actor_id"] = None
        creative_connection = connection.model_copy(update=creative_settings)

        access_token = self._secret_resolver.resolve(connection.access_token_env)
        if access_token is None:
            return self._unavailable(
                action,
                f"Meta access-token secret {connection.access_token_env} is not available",
            )

        name_prefix = f"Partizan {spec.tactic_id} {action.id.hex[:8]}"
        daily_budget_minor_units = max(
            1,
            round(
                spec.budget_cap
                / connection.test_days
                * connection.budget_minor_unit_factor
            ),
        )
        provider_ids: dict[str, str] = {}
        budget: dict | None = None
        if managed:
            try:
                setup = MetaDirectBillingService(
                    self._budget_service._store, secret_resolver=self._secret_resolver,
                ).view(experiment.product_id)
                if not setup.payment_setup_ready:
                    raise ValueError("Verify the Partizan Meta payment setup before staging")
                budget = self._budget_service.reserve(
                    action_id=action.id, product_id=experiment.product_id,
                    experiment_id=experiment.id,
                    connection=connection, media_budget_usd=spec.budget_cap,
                )
                self._budget_service.begin_creation(action.id)
            except (ValueError, KeyError) as exc:
                return self._unavailable(action, str(exc))
        try:
            campaign_budget = {"spend_cap_minor_units": budget["media_cap_cents"]} if budget else {}
            provider_ids["campaign_id"] = self._client.create_campaign(
                connection=connection,
                access_token=access_token,
                name=f"{name_prefix} campaign",
                **campaign_budget,
            )
            if managed:
                self._budget_service.bind_campaign(action.id, provider_ids["campaign_id"])
            budget_options = {}
            if budget is not None and delivery is not None:
                budget_options = {
                    "lifetime_budget_minor_units": budget["media_cap_cents"],
                    "end_time": budget["end_time"],
                    "placement": delivery.placement,
                }
            provider_ids["ad_set_id"] = self._client.create_ad_set(
                connection=connection,
                access_token=access_token,
                campaign_id=provider_ids["campaign_id"],
                name=f"{name_prefix} ad set",
                daily_budget_minor_units=daily_budget_minor_units,
                **budget_options,
            )
            if delivery is not None:
                self._client.verify_staged_ad_set(
                    connection=connection,
                    access_token=access_token,
                    ad_set_id=provider_ids["ad_set_id"],
                    campaign_id=provider_ids["campaign_id"],
                    placement=delivery.placement,
                )
            provider_ids["creative_id"] = self._client.create_ad_creative(
                connection=creative_connection,
                access_token=access_token,
                name=f"{name_prefix} creative",
                destination_url=str(spec.destination_url),
                primary_text=primary_text,
                headline=headline,
                **({"cta_type": preview.cta_type} if preview is not None else {}),
            )
            provider_ids["ad_id"] = self._client.create_ad(
                connection=connection,
                access_token=access_token,
                ad_set_id=provider_ids["ad_set_id"],
                creative_id=provider_ids["creative_id"],
                name=f"{name_prefix} ad",
            )
        except (MetaMarketingApiError, ValueError) as exc:
            if managed:
                self._budget_service.creation_finished(action.id, success=False)
            return self._failed(
                action,
                str(exc),
                partial_provider_ids=provider_ids,
                provider_result_ambiguous=getattr(exc, "ambiguous", False),
            )
        if managed:
            self._budget_service.creation_finished(action.id, success=True)

        metadata = {
            "provider_ids": provider_ids,
            "all_spend_objects_status": "PAUSED",
            "spend_started": False,
            "launch_mode": spec.launch_mode.value,
            "country_codes": list(connection.country_codes),
            "daily_budget_minor_units": daily_budget_minor_units,
            "api_version": connection.api_version,
        }
        if asset_id is not None:
            metadata["creative_asset_id"] = str(asset_id)
        if preview is not None:
            metadata["meta_preview"] = preview_ref.model_dump(mode="json")
            metadata["image_blob_id"] = str(preview.image_blob_id)
        if budget is not None:
            metadata.pop("daily_budget_minor_units")
            metadata.update({
                "account_mode": connection.account_mode.value,
                "ad_account_id": connection.ad_account_id,
                "budget_reservation_action_id": str(action.id),
                "lifetime_budget_minor_units": budget["media_cap_cents"],
                "end_time": budget["end_time"],
            })
        if delivery is not None:
            metadata["meta_delivery"] = delivery.model_dump(mode="json")
            metadata["meta_ad_set_verified"] = True

        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.STAGED,
            message=(
                "Meta campaign, ad set, creative and ad were created in PAUSED state. "
                "No spend has started; activation requires a separate explicit approval step."
            ),
            external_reference=f"meta:ad:{provider_ids['ad_id']}",
            metadata=metadata,
            created_at=datetime.now(UTC),
        )

    @staticmethod
    def _preview_image_url(blob_id: UUID) -> str:
        base = get_settings().partizan_public_base_url or ""
        origin = urlsplit(base)
        host = (origin.hostname or "").rstrip(".").lower()
        try:
            local_host = not ip_address(host).is_global
        except ValueError:
            local_host = "." not in host or host.endswith((".localhost", ".local", ".internal"))
        if origin.scheme != "https" or origin.username is not None or local_host:
            raise ValueError("Configure the public HTTPS origin for the prepared Meta image before staging")
        try:
            blob, _ = creative_blob_store.get(blob_id)
        except (KeyError, ValueError) as exc:
            raise ValueError("The prepared Meta image is unavailable") from exc
        if blob.mime_type != "image/png":
            raise ValueError("The prepared Meta image has an invalid format")
        return f"{base}/v1/public/creative-blobs/{blob.id}"

    def _primary_text(self, creative_brief: dict) -> str:
        hook = str(creative_brief.get("message_hook") or "").strip()
        value = str(creative_brief.get("value_proposition") or "").strip()
        pieces = [piece for piece in (hook, value) if piece]
        text = " — ".join(pieces)
        return (text or "Explore the product and decide if it is useful for you.")[:2000]

    def _unavailable(
        self,
        action: DistributionActionView,
        message: str,
    ) -> ExecutionAdapterReceipt:
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.UNAVAILABLE,
            message=message,
            metadata={"spend_started": False},
            created_at=datetime.now(UTC),
        )

    def _failed(
        self,
        action: DistributionActionView,
        message: str,
        *,
        partial_provider_ids: dict[str, str] | None = None,
        provider_result_ambiguous: bool = False,
    ) -> ExecutionAdapterReceipt:
        requires_reconciliation = bool(partial_provider_ids) or provider_result_ambiguous
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.FAILED,
            message=message[:2000],
            requires_operator_confirmation=requires_reconciliation,
            metadata={
                "partial_provider_ids": partial_provider_ids or {},
                "provider_result_ambiguous": provider_result_ambiguous,
                "spend_started": False,
            },
            created_at=datetime.now(UTC),
        )


class TikTokAdsExecutionAdapter:
    name = "tiktok-ads-create-disabled"
    provider = "tiktok-marketing-api"

    def __init__(
        self,
        *,
        client: TikTokMarketingApiClient | None = None,
        secret_resolver: SecretResolver | None = None,
        connection_service: TikTokPaidProviderConnectionService | None = None,
        spec_service: PaidCampaignSpecService | None = None,
    ) -> None:
        self._client = client or HttpxTikTokMarketingApiClient()
        self._secret_resolver = secret_resolver or EnvironmentSecretResolver()
        self._connection_service = connection_service or TikTokPaidProviderConnectionService()
        self._spec_service = spec_service or PaidCampaignSpecService()

    def supports(self, action: DistributionActionView) -> bool:
        return (
            action.platform == DistributionPlatform.TIKTOK
            and action.action_type == DistributionActionType.PAID_CAMPAIGN
        )

    def execute(self, action: DistributionActionView) -> ExecutionAdapterReceipt:
        if action.experiment_id is None:
            return self._failed(action, "Paid action has no DistributionExperiment")
        experiment = distribution_execution_service.get_experiment(action.experiment_id)
        connection = self._connection_service.get(experiment.product_id)
        if connection is None:
            return self._unavailable(action, "No TikTok paid provider connection is configured")
        if connection.status.value != "ACTIVE":
            return self._unavailable(action, "TikTok paid provider connection is not ACTIVE")
        spec = self._spec_service.get(action.id)
        if spec is None:
            return self._failed(action, "PaidCampaignSpec is required before TikTok execution")
        if spec.platform != DistributionPlatform.TIKTOK:
            return self._failed(action, "PaidCampaignSpec platform does not match TikTok adapter")
        if spec.launch_mode != PaidCampaignLaunchMode.CREATE_PAUSED:
            return self._failed(action, "TikTok adapter only supports CREATE_PAUSED")
        access_token = self._secret_resolver.resolve(connection.access_token_env)
        if access_token is None:
            return self._unavailable(
                action,
                f"TikTok access-token secret {connection.access_token_env} is not available",
            )

        name_prefix = f"Partizan {spec.tactic_id} {action.id.hex[:8]}"
        daily_budget = round(max(0.01, spec.budget_cap / connection.test_days), 2)
        ad_text = self._ad_text(spec.creative_brief)
        provider_ids: dict[str, str] = {}
        try:
            provider_ids["campaign_id"] = self._client.create_campaign(
                connection=connection,
                access_token=access_token,
                name=f"{name_prefix} campaign",
            )
            provider_ids["adgroup_id"] = self._client.create_ad_group(
                connection=connection,
                access_token=access_token,
                campaign_id=provider_ids["campaign_id"],
                name=f"{name_prefix} ad group",
                daily_budget=daily_budget,
            )
            provider_ids["ad_id"] = self._client.create_ad(
                connection=connection,
                access_token=access_token,
                adgroup_id=provider_ids["adgroup_id"],
                name=f"{name_prefix} ad",
                destination_url=str(spec.destination_url),
                ad_text=ad_text,
            )
        except TikTokMarketingApiError as exc:
            return self._failed(
                action,
                str(exc),
                partial_provider_ids=provider_ids,
                provider_result_ambiguous=exc.ambiguous,
            )

        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.STAGED,
            message=(
                "TikTok campaign, ad group and ad creative were created with delivery DISABLED. "
                "No spend has started; enabling delivery requires separate explicit authorization."
            ),
            external_reference=f"tiktok:ad:{provider_ids['ad_id']}",
            metadata={
                "provider_ids": provider_ids,
                "all_spend_objects_status": "DISABLE",
                "spend_started": False,
                "launch_mode": spec.launch_mode.value,
                "location_ids": list(connection.location_ids),
                "daily_budget": daily_budget,
                "api_version": connection.api_version,
            },
            created_at=datetime.now(UTC),
        )

    def _ad_text(self, creative_brief: dict) -> str:
        hook = str(creative_brief.get("message_hook") or "").strip()
        value = str(creative_brief.get("value_proposition") or "").strip()
        text = " — ".join(piece for piece in (hook, value) if piece)
        return (text or "Explore the product and decide if it is useful for you.")[:100]

    def _unavailable(
        self,
        action: DistributionActionView,
        message: str,
    ) -> ExecutionAdapterReceipt:
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.UNAVAILABLE,
            message=message,
            metadata={"spend_started": False},
            created_at=datetime.now(UTC),
        )

    def _failed(
        self,
        action: DistributionActionView,
        message: str,
        *,
        partial_provider_ids: dict[str, str] | None = None,
        provider_result_ambiguous: bool = False,
    ) -> ExecutionAdapterReceipt:
        requires_reconciliation = bool(partial_provider_ids) or provider_result_ambiguous
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.FAILED,
            message=message[:2000],
            requires_operator_confirmation=requires_reconciliation,
            metadata={
                "partial_provider_ids": partial_provider_ids or {},
                "provider_result_ambiguous": provider_result_ambiguous,
                "spend_started": False,
            },
            created_at=datetime.now(UTC),
        )


class UnavailablePaidExecutionAdapter:
    name = "paid-campaign-unavailable"
    provider = "not-configured"

    def supports(self, action: DistributionActionView) -> bool:
        return action.action_type == DistributionActionType.PAID_CAMPAIGN

    def execute(self, action: DistributionActionView) -> ExecutionAdapterReceipt:
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.UNAVAILABLE,
            message=(
                "The paid campaign is prepared and approved, but no authenticated ad-platform "
                "provider is configured. Partizan will not create spend or mark the action "
                "executed until a provider confirms campaign creation."
            ),
            metadata={
                "platform": action.platform.value,
                "action_type": action.action_type.value,
            },
            created_at=datetime.now(UTC),
        )


class ConfirmedMockExecutionAdapter:
    """Deterministic adapter used only by tests/local integration harnesses."""

    name = "confirmed-mock"
    provider = "mock"

    def supports(self, action: DistributionActionView) -> bool:
        return True

    def execute(self, action: DistributionActionView) -> ExecutionAdapterReceipt:
        external_reference = f"mock:{action.platform.value.lower()}:{action.id}"
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=self.name,
            provider=self.provider,
            outcome=AdapterExecutionOutcome.EXECUTED,
            message="Mock provider confirmed execution.",
            external_reference=external_reference,
            executed_url=f"https://execution.example/{action.id}",
            metadata={"test_only": True},
            created_at=datetime.now(UTC),
        )


class ExecutionAdapterRegistry:
    def __init__(self, adapters: list[ExecutionAdapter] | None = None) -> None:
        self._adapters = adapters or [
            TelegramBotExecutionAdapter(),
            MetaAdsExecutionAdapter(),
            TikTokAdsExecutionAdapter(),
            AssistedCommunityExecutionAdapter(),
            UnavailableOwnedExecutionAdapter(),
            UnavailablePaidExecutionAdapter(),
        ]

    def resolve(self, action: DistributionActionView) -> ExecutionAdapter:
        for adapter in self._adapters:
            if adapter.supports(action):
                return adapter
        raise ValueError(
            f"No execution adapter registered for {action.platform.value}/{action.action_type.value}"
        )


class DistributionExecutionAdapterService:
    def __init__(
        self,
        registry: ExecutionAdapterRegistry | None = None,
        store: RuntimeStateStore | None = None,
    ) -> None:
        self._registry = registry or ExecutionAdapterRegistry()
        self._store = store or get_runtime_store()

    def execute(
        self,
        action_id: UUID,
        payload: DistributionAdapterExecuteRequest,
    ) -> DistributionAdapterExecutionView:
        action = distribution_execution_service.get_action(action_id)
        require_customer_bound_mutation_scope(action, "execution")

        existing = self.get_receipt(action_id)
        if existing is not None and not payload.retry:
            return DistributionAdapterExecutionView(
                receipt=existing,
                plan=distribution_execution_service.get_plan(action_id),
            )
        if existing is not None and existing.outcome == AdapterExecutionOutcome.IN_PROGRESS:
            raise ValueError(
                "Execution outcome is unknown after an interrupted adapter attempt; "
                "reconcile the provider state before any further execution"
            )
        if existing is not None and existing.outcome == AdapterExecutionOutcome.STAGED:
            return DistributionAdapterExecutionView(
                receipt=existing,
                plan=distribution_execution_service.get_plan(action_id),
            )
        if (
            existing is not None
            and payload.retry
            and existing.outcome == AdapterExecutionOutcome.FAILED
            and (
                existing.requires_operator_confirmation
                or existing.metadata.get("partial_provider_ids")
                or existing.metadata.get("provider_result_ambiguous") is True
            )
        ):
            raise ValueError(
                "Provider result is incomplete or ambiguous; reconcile it before retrying execution"
            )

        if action.status == DistributionActionStatus.EXECUTED:
            if existing is None:
                existing = self._operator_confirmed_receipt(action)
                self._persist(existing)
            return DistributionAdapterExecutionView(
                receipt=existing,
                plan=distribution_execution_service.get_plan(action_id),
            )

        if action.status != DistributionActionStatus.APPROVED:
            raise ValueError("Action must be APPROVED before an execution adapter can run")

        adapter = self._registry.resolve(action)
        in_progress = ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name=adapter.name,
            provider=adapter.provider,
            outcome=AdapterExecutionOutcome.IN_PROGRESS,
            message=(
                "Execution adapter attempt started; if this process is interrupted, the provider "
                "state must be reconciled and the attempt must not be retried."
            ),
            metadata={
                "platform": action.platform.value,
                "action_type": action.action_type.value,
            },
            created_at=datetime.now(UTC),
        )
        self._persist(in_progress)

        try:
            receipt = adapter.execute(action)
        except Exception:
            receipt = ExecutionAdapterReceipt(
                action_id=action.id,
                adapter_name=adapter.name,
                provider=adapter.provider,
                outcome=AdapterExecutionOutcome.FAILED,
                message=(
                    "Execution adapter failed without a confirmed external result; reconcile "
                    "provider state before retry."
                ),
                requires_operator_confirmation=True,
                metadata={"provider_result_ambiguous": True},
                created_at=datetime.now(UTC),
            )

        if receipt.action_id != action.id:
            raise ValueError("Execution adapter returned a receipt for a different action")
        self._persist(receipt)

        if receipt.outcome == AdapterExecutionOutcome.EXECUTED:
            plan = distribution_execution_service.mark_executed(
                action.id,
                DistributionActionExecutionRequest(
                    external_reference=receipt.external_reference,
                    executed_url=receipt.executed_url,
                    notes=(
                        f"Confirmed by execution adapter {receipt.adapter_name} "
                        f"({receipt.provider})."
                    ),
                ),
            )
        else:
            plan = distribution_execution_service.get_plan(action.id)

        return DistributionAdapterExecutionView(receipt=receipt, plan=plan)

    def get_receipt(self, action_id: UUID) -> ExecutionAdapterReceipt | None:
        payload = self._store.get(EXECUTION_ADAPTER_RECEIPT_NAMESPACE, str(action_id))
        if payload is None:
            return None
        return ExecutionAdapterReceipt.model_validate(payload)

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(EXECUTION_ADAPTER_RECEIPT_NAMESPACE)

    def _persist(self, receipt: ExecutionAdapterReceipt) -> None:
        self._store.put(
            EXECUTION_ADAPTER_RECEIPT_NAMESPACE,
            str(receipt.action_id),
            receipt.model_dump(mode="json"),
        )

    def _operator_confirmed_receipt(
        self,
        action: DistributionActionView,
    ) -> ExecutionAdapterReceipt:
        metadata = action.operational_metadata
        executed_url = metadata.get("executed_url")
        return ExecutionAdapterReceipt(
            action_id=action.id,
            adapter_name="operator-confirmed",
            provider="operator",
            outcome=AdapterExecutionOutcome.EXECUTED,
            message="Action had already been confirmed as executed by the operator flow.",
            requires_operator_confirmation=False,
            external_reference=metadata.get("external_reference"),
            executed_url=executed_url,
            metadata={"reconstructed": True},
            created_at=action.executed_at or datetime.now(UTC),
        )


distribution_execution_adapter_service = DistributionExecutionAdapterService()
