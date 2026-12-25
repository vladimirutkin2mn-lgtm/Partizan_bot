"""Owner-visible, bounded results for the six explicit discovery checks."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, get_args

from pydantic import AwareDatetime, BaseModel, Field

Source = Literal["POSTS", "LINKS", "NATIVE", "SIMILAR", "TGSTAT", "SEARXNG"]
SOURCES = get_args(Source)
Selection = Source | Literal["ALL"]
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
Count = Annotated[int, Field(strict=True, ge=0)]
Handle = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{4,31}$")]


class SourceOption(BaseModel):
    source: Selection
    can_request: bool
    reason: OptionReason | None = None
    retry_at: datetime | None = None


class SourceReport(BaseModel):
    source: Source
    status: Literal["COMPLETED", "SKIPPED", "FAILED"]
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
    attempted: bool | None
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
