"""Private operator evidence and the allowlisted projection suitable for public CI."""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import AwareDatetime, BaseModel, Field, StrictBool, field_validator

from app.telegram_manual_native import operator_handle, safe_native_query
from app.telegram_searxng_client import public_handle
from app.telegram_searxng_queries import permitted_phrases

Source = Literal["POSTS", "LINKS", "NATIVE", "SIMILAR", "TGSTAT", "SEARXNG"]
SOURCES = get_args(Source)
Selection = Source | Literal["ALL"]
Rejection = Literal[
    "PRIVATE", "BOT", "UNSUPPORTED", "SELF_LINK", "DUPLICATE", "DEFERRED", "KNOWN", "RESTRICTED",
    "FORMAT_DISABLED", "INVALID", "UNVERIFIED", "SEED_CHANGED", "IN_RESERVE", "RESERVE_FULL", "LIMIT",
    "SERVICE", "NOT_TELEGRAM", "NO_PUBLIC_LINK",
]
OptionReason = Literal[
    "PAUSED",
    "INACTIVE",
    "SETUP_REQUIRED",
    "SEARCH_IN_PROGRESS",
    "RETRY",
    "FLOOD_WAIT",
    "COOLDOWN",
    "DISABLED",
    "NO_CATEGORY",
    "RESERVE_FULL",
    "NO_CHANNELS",
    "SIMILAR_NEEDS_TEXT_SEARCH",
]
Count = Annotated[int, Field(strict=True, ge=0, le=10_000_000)]
Handle = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{4,31}$")]


class WebDecision(BaseModel):
    rank: Annotated[int, Field(strict=True, ge=1, le=100)]
    reason: Rejection | Literal["RESERVED"]
    url: str | None = None

    @field_validator("url")
    @classmethod
    def _canonical(cls, value):
        return value if public_handle(value) else None


class SourceReport(BaseModel):
    source: Source
    status: Literal["COMPLETED", "SKIPPED", "FAILED", "QUEUED"]
    reason: (
        OptionReason
        | Literal[
            "POSTS_CHECKED",
            "INSPECTION_UNAVAILABLE",
            "INSPECTION_FAILED",
            "PARTIAL_INSPECTION",
            "NO_ELIGIBLE_CHANNELS",
            "LINKS_SCANNED",
            "NATIVE_LEADS_STAGED",
            "NO_NEW_COMMUNITIES",
            "SIMILAR_CHANNELS_STAGED",
            "SIMILAR_CHANNELS_EMPTY",
            "NATIVE_QUERY_NOT_PLANNED",
            "NATIVE_RESEARCH_UNAVAILABLE",
            "NATIVE_QUERY_ALREADY_ATTEMPTED",
            "NATIVE_DAY_CLAIMED",
            "NATIVE_QUERY_HISTORY",
            "TELEGRAM_FLOOD_WAIT",
            "SIMILAR_CHANNELS_DISABLED",
            "SIMILAR_CHANNELS_COOLDOWN",
            "SIMILAR_NO_ELIGIBLE_SEED",
            "SIMILAR_SEED_UNAVAILABLE",
            "STALE_SCOPE",
            "EXPERIMENT_ACTIVE",
            "UNKNOWN",
            "NO_QUERY",
            "RETRYABLE_FAILED",
            "NOT_DUE",
            "ALREADY_CLAIMED",
            "TGSTAT_HTTP_403",
            "TGSTAT_HTTP_429",
            "TGSTAT_HTTP_503",
            "STAGED_UNVERIFIED",
            "SOURCE_HTTP_ERROR",
            "SOURCE_UNAVAILABLE",
            "FORMAT_UNKNOWN",
            "NO_VALID_COMMUNITIES",
            "RESERVED",
            "NO_PUBLIC_LINKS",
            "BLOCKED",
            "RATE_LIMITED",
            "TIMEOUT",
            "UNAVAILABLE",
            "INVALID_RESPONSE",
            "ENGINE_UNAVAILABLE",
            "ENGINE_RATE_LIMITED",
            "ENGINE_BLOCKED",
            "RESPONSE_TOO_LARGE",
        ]
    )
    attempted: StrictBool | None
    recorded_at: AwareDatetime
    checked: Count | None = None
    found: Count | None = None
    added: Count | None = None
    retry_at: AwareDatetime | None = None
    handles: list[Handle] | None = Field(default=None, max_length=20)
    query: str | None = Field(default=None, max_length=160)
    language: Literal["ru", "en"] | None = None
    engine: Literal["duckduckgo", "bing"] | None = None
    surface: Literal["CHANNEL", "GROUP"] | None = None
    category: Literal["erotica", "tech", "business", "marketing", "education"] | None = None

    seed: Handle | None = None
    rejected: dict[Rejection, Count] | None = None
    http_status: Annotated[int, Field(strict=True, ge=100, le=599)] | None = None
    detail: Literal["CAPTCHA", "DENIED", "RATE_LIMIT", "TIMEOUT", "OTHER"] | None = None
    query_kind: Literal["CHANNEL", "GROUP", "POSTS", "RELATED", "WEB"] | None = None
    rows: list[WebDecision] | None = Field(default=None, max_length=100)
    truncated: StrictBool | None = None
    engine_retry_at: AwareDatetime | None = None

    def export(self, ctx, *, public: bool):
        # New per-provider fields stay private unless explicitly reviewed here.
        fields = {
            "source", "status", "reason", "attempted", "recorded_at", "checked", "found", "added",
            "retry_at", "language", "engine", "surface", "rejected", "http_status", "detail",
        }
        data = self.model_dump(mode="json", include=fields if public else None, exclude_none=True)
        data["attempted"] = self.attempted  # Unknown is different from a proven non-request.
        if public:
            return data
        if self.handles is not None:
            data["handles"] = [name for name in self.handles if operator_handle(name)]
        if self.source != "SIMILAR" or not operator_handle(self.seed):
            data.pop("seed", None)
        data.pop("query", None)
        if self.attempted and self.query:
            if self.source == "NATIVE" and safe_native_query(self.query):
                data["query"] = self.query
            if self.source == "SEARXNG" and self.query in permitted_phrases(
                ctx.product, ctx.segments, self.language, self.query_kind, self.surface,
            ):
                data["query"] = self.query
        return data
