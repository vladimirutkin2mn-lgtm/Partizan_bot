from decimal import Decimal
from functools import lru_cache
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "local"
    app_log_level: str = "INFO"
    database_url: str = "postgresql+asyncpg://partizan:partizan@localhost:5432/partizan"
    runtime_storage: str = "memory"
    llm_provider: str = "mock"
    llm_model: str = "gpt-5.6"
    # Stored author voice is independent from the message writer version.
    persisted_voice_writer_enabled: bool = False
    # Production Compose defaults to v18.6; offline/mock runtimes keep the
    # legacy fixture unless explicitly enabled. False is a rollback switch.
    telegram_writer_v18_enabled: bool = False
    # Optional reviewed examples file appended to the v18 writer prompt for the one
    # product named inside it (app/telegram_writer_examples.py). Empty keeps plain v18.6.
    telegram_writer_examples_path: str = ""
    # Reservation on confirmed product is free; separate worker + finite budget
    # flags are needed before any paid initial voice generation.
    voice_initial_reservation_enabled: bool = False
    voice_generation_worker_enabled: bool = False
    voice_generation_monthly_budget_usd: Decimal | None = None
    voice_generation_call_reservation_usd: Decimal | None = None
    voice_generation_max_output_tokens: int | None = None
    search_provider: str = "mock"
    search_model: str = "gpt-5.6-terra"
    # Per-task overrides as "task=value,task=value". Unlisted tasks keep LLM_MODEL /
    # SEARCH_MODEL and send no reasoning parameter.
    openai_task_models: str = ""
    openai_task_reasoning_effort: str = ""
    openai_api_key: str | None = None
    # Internal workspace pilot. Both IDs are required, and neither enables spending.
    workspace_llm_cost_project_id: UUID | None = None
    workspace_llm_cost_operator_account_id: UUID | None = None
    workspace_llm_cost_tariffs_json: str = ""
    # P4: aggregate read-only operator preview, separate from live discovery.
    community_catalog_preview_enabled: bool = False
    # P5 aggregate operator preview; this never enables allocation or execution.
    profile_allocation_preview_enabled: bool = False
    # One reviewed, short-lived managed Telegram forecast. Never an execution grant.
    project_growth_supply_json: SecretStr | None = Field(default=None, repr=False, exclude=True)
    # P9b: read-only diagnostic for one separately reviewed customer project.
    growth_result_source_preview_enabled: bool = False
    growth_result_source_project_id: UUID | None = None
    telegram_catalog_discovery_enabled: bool = False
    telegram_paid_discovery_enabled: bool = False
    # Opt-in semantic fit: separate daily budget, never publisher authorization.
    telegram_audience_semantic_enabled: bool = False
    telegram_audience_semantic_model: str = "gpt-6-luna"
    # No invented provider price. Paid discovery is blocked unless an
    # operator separately configures BOTH USD ceilings.
    telegram_paid_discovery_monthly_budget_usd: Decimal | None = None
    telegram_paid_discovery_query_reservation_usd: Decimal | None = None
    results_telegram_bot_token: SecretStr | None = None
    results_telegram_bot_username: str = ""
    results_telegram_webhook_secret: SecretStr | None = None
    # P3 is operator-only and independent of existing client/research sessions.
    account_pool_enabled: bool = False
    account_pool_live_login_enabled: bool = False
    account_pool_telegram_applications: SecretStr | None = Field(default=None, repr=False, exclude=True)
    telegram_research_provider: str = "unavailable"
    telegram_research_public_ready: bool = False
    telegram_research_api_id: int | None = None
    telegram_research_api_hash: SecretStr | None = None
    telegram_research_session: SecretStr | None = None
    telegram_research_result_limit: int = 5
    telegram_research_known_handle_limit: int = 3
    telegram_research_recent_message_limit: int = 4
    telegram_client_publish_provider: str = "unavailable"
    telegram_client_publish_public_ready: bool = False
    telegram_client_publish_api_id: int | None = None
    telegram_client_publish_api_hash: SecretStr | None = None
    # Unset story options inherit the existing creative settings in local installations.
    telegram_story_image_provider: str | None = None
    telegram_story_image_model: str | None = None
    reddit_client_publish_provider: str = "unavailable"
    reddit_client_publish_public_ready: bool = False
    reddit_commercial_access_verified: bool = False
    reddit_client_publish_client_id: str | None = None
    reddit_client_publish_client_secret: SecretStr | None = None
    reddit_client_publish_user_agent: str | None = None
    managed_distribution_public_ready: bool = False
    creative_provider: str = "unavailable"
    creative_image_model: str = "gpt-image-2"
    creative_image_quality: str = "medium"
    gemini_api_key: str | None = None
    creative_video_provider: str = "unavailable"
    creative_video_model: str = "gemini-omni-flash-preview"
    execution_provider: str = "mock"
    operator_auth_required: bool = False
    operator_api_key: SecretStr | None = None
    partizan_public_base_url: str | None = None
    partizan_self_dogfood_product_id: UUID | None = None
    partizan_release_sha: str = "unknown"
    stripe_secret_key: SecretStr | None = None
    stripe_webhook_secret: SecretStr | None = None
    stripe_launch_price_id: str | None = None
    partizan_launch_price_usd: int = 49
    partizan_managed_spend_fee_pct: int = 10
    partizan_telegram_execution_fee_usd: float = 0.001
    growth_balance_settlement_provider: str = "unavailable"
    stripe_issuing_cardholder_id: str | None = None
    stripe_issuing_currency: str = "usd"
    stripe_issuing_authorization_webhook_secret: SecretStr | None = None
    stripe_issuing_events_webhook_secret: SecretStr | None = None
    stripe_issuing_webhook_api_version: str = "2025-03-31.basil"
    provider_secret_encryption_key: SecretStr | None = None
    results_ga4_client_id: str | None = None
    results_ga4_client_secret: SecretStr | None = None
    results_metrica_client_id: str | None = None
    results_metrica_client_secret: SecretStr | None = None
    meta_oauth_app_id: str | None = None
    meta_oauth_app_secret: SecretStr | None = None
    meta_oauth_api_version: str | None = None
    meta_oauth_public_ready: bool = False
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from_email: str | None = None
    smtp_from_name: str | None = None
    smtp_reply_to: str | None = None
    smtp_starttls: bool = True

    @field_validator(
        "operator_api_key",
        "smtp_password",
        "stripe_secret_key",
        "stripe_webhook_secret",
        "stripe_issuing_authorization_webhook_secret",
        "stripe_issuing_events_webhook_secret",
        "provider_secret_encryption_key",
        "meta_oauth_app_secret",
        "results_ga4_client_secret",
        "results_metrica_client_secret",
        "results_telegram_bot_token",
        "results_telegram_webhook_secret",
        "account_pool_telegram_applications",
        "telegram_research_api_hash",
        "telegram_research_session",
        "telegram_client_publish_api_hash",
        "reddit_client_publish_client_secret",
        mode="before",
    )
    @classmethod
    def normalize_secret(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "partizan_self_dogfood_product_id",
        "workspace_llm_cost_project_id",
        "workspace_llm_cost_operator_account_id",
        mode="before",
    )
    @classmethod
    def normalize_optional_uuid(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip()
            return normalized or None
        return value

    @field_validator(
        "telegram_research_api_id",
        "telegram_client_publish_api_id",
        mode="before",
    )
    @classmethod
    def normalize_optional_integer(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip()
            return normalized or None
        return value

    @field_validator(
        "smtp_host",
        "smtp_username",
        "smtp_from_email",
        "smtp_from_name",
        "smtp_reply_to",
        "stripe_launch_price_id",
        "stripe_issuing_cardholder_id",
        "stripe_issuing_webhook_api_version",
        "meta_oauth_app_id",
        "results_ga4_client_id",
        "results_metrica_client_id",
        "meta_oauth_api_version",
        "telegram_story_image_model",
        "reddit_client_publish_client_id",
        "reddit_client_publish_user_agent",
        mode="before",
    )
    @classmethod
    def normalize_optional_text(cls, value: object) -> object:
        if isinstance(value, str):
            normalized = value.strip()
            return normalized or None
        return value

    @field_validator("meta_oauth_api_version")
    @classmethod
    def validate_meta_oauth_api_version(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.startswith("v") or not value[1:].replace(".", "").isdigit()
        ):
            raise ValueError("META_OAUTH_API_VERSION must look like v25.0")
        return value

    @field_validator("telegram_research_provider", mode="before")
    @classmethod
    def normalize_telegram_research_provider(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized not in {"unavailable", "telethon"}:
            raise ValueError("TELEGRAM_RESEARCH_PROVIDER must be 'unavailable' or 'telethon'")
        return normalized

    @field_validator("telegram_client_publish_provider", mode="before")
    @classmethod
    def normalize_telegram_client_publish_provider(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized not in {"unavailable", "telethon"}:
            raise ValueError(
                "TELEGRAM_CLIENT_PUBLISH_PROVIDER must be 'unavailable' or 'telethon'"
            )
        return normalized

    @field_validator("reddit_client_publish_provider", mode="before")
    @classmethod
    def normalize_reddit_client_publish_provider(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized not in {"unavailable", "oauth"}:
            raise ValueError(
                "REDDIT_CLIENT_PUBLISH_PROVIDER must be 'unavailable' or 'oauth'"
            )
        return normalized

    @field_validator("growth_balance_settlement_provider", mode="before")
    @classmethod
    def normalize_growth_balance_settlement_provider(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized not in {"unavailable", "stripe_issuing"}:
            raise ValueError(
                "GROWTH_BALANCE_SETTLEMENT_PROVIDER must be 'unavailable' or 'stripe_issuing'"
            )
        return normalized

    @field_validator("stripe_issuing_currency", mode="before")
    @classmethod
    def normalize_stripe_issuing_currency(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized != "usd":
            raise ValueError("STRIPE_ISSUING_CURRENCY must currently be usd")
        return normalized

    @field_validator("telegram_story_image_provider", mode="before")
    @classmethod
    def normalize_telegram_story_image_provider(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized and normalized not in {"unavailable", "openai"}:
            raise ValueError("TELEGRAM_STORY_IMAGE_PROVIDER must be 'unavailable' or 'openai'")
        return normalized or None

    @field_validator("creative_provider", mode="before")
    @classmethod
    def normalize_creative_provider(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized not in {"unavailable", "openai"}:
            raise ValueError("CREATIVE_PROVIDER must be 'unavailable' or 'openai'")
        return normalized

    @field_validator("creative_video_provider", mode="before")
    @classmethod
    def normalize_creative_video_provider(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized not in {"unavailable", "gemini_omni"}:
            raise ValueError(
                "CREATIVE_VIDEO_PROVIDER must be 'unavailable' or 'gemini_omni'"
            )
        return normalized

    @field_validator("creative_image_quality", mode="before")
    @classmethod
    def normalize_creative_image_quality(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized not in {"low", "medium", "high"}:
            raise ValueError("CREATIVE_IMAGE_QUALITY must be low, medium or high")
        return normalized

    @field_validator("partizan_public_base_url", mode="before")
    @classmethod
    def normalize_partizan_public_base_url(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        normalized = value.strip().rstrip("/")
        if not normalized:
            return None
        parts = urlsplit(normalized)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("PARTIZAN_PUBLIC_BASE_URL must be an absolute http(s) origin")
        if parts.path not in {"", "/"} or parts.query or parts.fragment:
            raise ValueError(
                "PARTIZAN_PUBLIC_BASE_URL must not contain a path, query or fragment"
            )
        return normalized

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")


@lru_cache
def get_settings() -> Settings:
    return Settings()
