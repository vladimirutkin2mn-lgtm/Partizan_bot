"""Bounded evidence for Telegram draft selection. Never return a write target or sender."""

from __future__ import annotations

import re
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.distribution_policy import DISTRIBUTION_IDENTITY_REQUIRED, TELEGRAM_SLOT_REQUIRED
from app.telegram_access_failure import (
    AccessFailure,
    ChannelReason,
    DiscussionReason,
    access_failure_code,
    discussion_reason,
)
from app.telegram_group_draft_history import GroupReviewDecision
from app.telegram_group_format import GroupFormatReason
from app.telegram_paid_messages import MAX_STARS, star_amount

_MAX_ROWS = 50
CommentReview = Literal[
    "RESTORED", "ARCHIVED_POST_UNVERIFIED", "ARCHIVED_POST_CHANGED", "ARCHIVED_RECHECK", "ARCHIVED_LANGUAGE",
    "ARCHIVED_POLICY", "ARCHIVED_ACCOUNT", "ARCHIVED_SENDER", "ARCHIVED_SLOT", "ARCHIVED_BASIS",
    "ARCHIVED_REVISION", "ARCHIVED_NO_PLAN", "ARCHIVED_AMBIGUOUS", "ARCHIVED_OPPORTUNITY",
    "ARCHIVED_REGISTRY", "ARCHIVED_ACCESS", "ARCHIVED_ACCESS_SCOPE", "ARCHIVED_ACCESS_REPLACED",
    "ARCHIVED_CONFLICT", "ARCHIVED_INVALID",
]
_HANDLE = re.compile(r"[a-z][a-z0-9_]{4,31}")
_RESERVED = {
    "joinchat", "share", "proxy", "login", "confirmphone", "addstickers", "addemoji", "invoice",
    "socks", "resolve", "addlist", "boost", "contact", "setlanguage", "privatepost", "giftcode",
}
_PUBLIC = re.compile(r"https://(?:t\.me|telegram\.me)/([a-z][a-z0-9_]{4,31})(?:/[1-9][0-9]{0,14})?/?")
_Mode = Literal["CHANNEL_COMMENT", "STANDALONE_POST", "GROUP_REPLY", "UNKNOWN"]
_Access = Literal[
    "READY", "JOIN_REQUIRED", "NO_WRITE_ACCESS", "NO_DISCUSSION", "PRECHECK_FAILED", "NOT_CHECKED", "UNKNOWN",
]
# For the same target in several segments, prefer the path that got furthest.
# A blocked duplicate must never hide a viable path or count as another target.
_Reason = Literal[
    "ELIGIBLE", "GROUP_DRAFT_PENDING", "GROUP_DRAFT_AVAILABLE", "PENDING", "PROCESSED",
    "TARGET_LANGUAGE_MISMATCH", "SENDER_UNAVAILABLE", "ACTION_NOT_ALLOWED", "POLICY_BLOCKED",
    "PLAN_BLOCKED", "NOT_IN_PLAN", "JOIN_REQUIRED", "NO_WRITE_ACCESS", "NO_DISCUSSION", "PRECHECK_FAILED",
    "ACCESS_UNVERIFIED", "TARGET_UNVERIFIED", "AUDIENCE_UNCONFIRMED",
]
_REASON_PRIORITY = {reason: index for index, reason in enumerate(get_args(_Reason))}


class TelegramSelectionRow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    handle: str | None
    mode: _Mode
    access: _Access
    reason: _Reason
    duplicates: int = Field(default=0, ge=0)
    access_failure: AccessFailure | None = Field(default=None, exclude_if=lambda value: value is None)
    required_stars: int | None = Field(
        default=None, gt=0, le=MAX_STARS, exclude_if=lambda value: value is None,
    )
    channel_reason: ChannelReason | None = Field(default=None, exclude_if=lambda value: value is None)
    comment_review: CommentReview | None = Field(default=None, exclude_if=lambda value: value is None)
    format_reason: GroupFormatReason | Literal["EXCLUDED"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    draft_reason: GroupReviewDecision | None = Field(default=None, exclude_if=lambda value: value is None)
    latest_message_id: int | None = Field(
        default=None, ge=1, le=999_999_999_999_999, exclude_if=lambda value: value is None,
    )

    def valid_group_evidence(self) -> bool:
        if not (self.format_reason or self.draft_reason or self.latest_message_id):
            return True  # Existing snapshots have no group evidence.
        if not self.handle or self.mode not in {"STANDALONE_POST", "GROUP_REPLY"}:
            return False
        if self.format_reason and (self.format_reason.startswith("REPLY_") != (self.mode == "GROUP_REPLY")):
            return False
        if self.latest_message_id and self.format_reason in {
            None, "EXCLUDED", "NO_CONTEXT", "FORMAT_UNAVAILABLE",
        }:
            return False
        if self.draft_reason:
            if self.reason == "PENDING":
                return self.access == "READY" and self.draft_reason in {
                    "REPLACE", "RECENT", "UNCHANGED", "NO_FRESH_CONTEXT",
                }
            if self.draft_reason == "UNSUITABLE_CONTEXT" and (
                self.mode != "STANDALONE_POST" or self.reason != "GROUP_DRAFT_PENDING"
            ):
                return False
            if self.access != "READY" or self.reason not in {
                "GROUP_DRAFT_AVAILABLE", "GROUP_DRAFT_PENDING", "PROCESSED",
            }:
                return False
            return (self.draft_reason in {"NEW", "REPLACE"}) == (self.reason == "GROUP_DRAFT_AVAILABLE")
        return True

    @field_validator("handle")
    @classmethod
    def public_handle(cls, value: str | None) -> str | None:
        if value is not None and (not _HANDLE.fullmatch(value) or value in _RESERVED):
            raise ValueError("Unexpected community label")
        return value


class TelegramTargetSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    total: int = Field(ge=0)
    partial: bool
    targets: list[TelegramSelectionRow] = Field(max_length=_MAX_ROWS)
    draftable_channels: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    draftable_groups: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)

    @classmethod
    def from_saved(cls, payload: object, eligible: int) -> TelegramTargetSelection | None:
        """Untrusted legacy rows, including free-form reasons, cannot become customer copy."""
        try:
            result = cls.model_validate(payload)
        except ValidationError:
            return None
        expected = min(result.total, _MAX_ROWS)
        if len(result.targets) != expected or result.partial != (result.total > expected):
            return None
        shown = sum(row.reason == "ELIGIBLE" for row in result.targets)
        if not shown <= eligible <= shown + result.total - len(result.targets):
            return None
        channels, groups = result.draftable_channels, result.draftable_groups
        if channels is not None or groups is not None:
            if channels is None or groups is None or channels + groups != eligible:
                return None
            visible_channels = sum(
                row.reason == "ELIGIBLE" and row.mode == "CHANNEL_COMMENT" for row in result.targets
            )
            if channels < visible_channels or groups < shown - visible_channels:
                return None
        for row in result.targets:
            if row.comment_review and (
                not row.handle or row.mode != "CHANNEL_COMMENT"
                or row.access != "READY" or row.reason != "PENDING"
            ):
                return None
            if row.channel_reason:
                if row.mode != "CHANNEL_COMMENT" or not row.handle:
                    return None
                if row.access == "NO_DISCUSSION":
                    if (row.reason not in {"NO_DISCUSSION", "AUDIENCE_UNCONFIRMED"}
                            or row.channel_reason not in get_args(DiscussionReason)):
                        return None
                elif row.access != "NOT_CHECKED" or row.reason not in {
                    "TARGET_UNVERIFIED", "ACCESS_UNVERIFIED", "AUDIENCE_UNCONFIRMED",
                }:
                    return None
            if row.required_stars is not None and row.access_failure != "PAID_MESSAGE_REQUIRED":
                return None
            if row.access_failure and (
                row.access != "PRECHECK_FAILED"
                or row.reason not in {"PRECHECK_FAILED", "AUDIENCE_UNCONFIRMED"}
            ):
                return None
            if not row.valid_group_evidence():
                return None
            if row.reason in {"ELIGIBLE", "TARGET_LANGUAGE_MISMATCH"} and (
                row.access != "READY" or row.mode == "UNKNOWN"
            ):
                return None
            if row.reason in {"GROUP_DRAFT_AVAILABLE", "GROUP_DRAFT_PENDING"} and (
                row.mode not in {"GROUP_REPLY", "STANDALONE_POST"} or row.access != "READY"
            ):
                return None
        return result


def selection_row(mode, url, observed, *, reason=None) -> TelegramSelectionRow:
    """Use the checked destination only. Ignore titles, raw handles and provider messages."""
    raw = str(url or "").strip()
    match = _PUBLIC.fullmatch(raw.lower()) if raw.isascii() else None
    handle = match[1] if match and match[1] not in _RESERVED else None
    access = observed.status if observed is not None else "NOT_CHECKED"
    if access not in get_args(_Access):
        access = "UNKNOWN"
    if reason is None:
        if access == "READY":
            reason = "NOT_IN_PLAN"
        elif access in ("NOT_CHECKED", "UNKNOWN"):
            reason = "ACCESS_UNVERIFIED"
        else:
            reason = access
    failure = access_failure_code(getattr(observed, "reason", None)) if access == "PRECHECK_FAILED" else None
    return TelegramSelectionRow(
        handle=handle, mode=mode if mode in get_args(_Mode) else "UNKNOWN", access=access, reason=reason,
        channel_reason=discussion_reason(getattr(observed, "reason", None))
        if handle and mode == "CHANNEL_COMMENT" and access == "NO_DISCUSSION" else None,
        access_failure=failure,
        required_stars=star_amount(getattr(observed, "required_stars", None))
        if failure == "PAID_MESSAGE_REQUIRED" else None,
    )


def plan_blocker(play) -> _Reason:
    blockers = getattr(play, "blockers", ()) or ()
    if DISTRIBUTION_IDENTITY_REQUIRED in blockers or TELEGRAM_SLOT_REQUIRED in blockers:
        return "SENDER_UNAVAILABLE"
    if getattr(play, "community_policy_required", False):
        return "POLICY_BLOCKED"
    return "PLAN_BLOCKED"


class SelectionTrace:
    """Keys are transient, using exactly the identities of the draftable count."""

    def __init__(self):
        self._rows: dict[tuple[str, str], TelegramSelectionRow] = {}

    def include(self, key, row: TelegramSelectionRow) -> None:
        previous = self._rows.get(key)
        if previous:
            winner = min((previous, row), key=lambda item: _REASON_PRIORITY[item.reason])
            row = winner.model_copy(update={"duplicates": previous.duplicates + 1})
        self._rows[key] = row

    @property
    def eligible_count(self) -> int:
        return sum(row.reason == "ELIGIBLE" for row in self._rows.values())

    def snapshot(self) -> TelegramTargetSelection:
        # Count the complete deduplicated trace, before the UI's row limit.
        channels = sum(
            row.reason == "ELIGIBLE" and row.mode == "CHANNEL_COMMENT" for row in self._rows.values()
        )
        return TelegramTargetSelection(
            total=len(self._rows), partial=len(self._rows) > _MAX_ROWS,
            draftable_channels=channels, draftable_groups=self.eligible_count - channels,
            targets=sorted(self._rows.values(), key=lambda row: _REASON_PRIORITY[row.reason])[:_MAX_ROWS],
        )
