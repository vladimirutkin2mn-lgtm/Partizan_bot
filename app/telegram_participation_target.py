from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from app.action_preparation_basis import content_fingerprint
from app.telegram_public_post_links import canonical_public_post
from app.telegram_research import (
    ACTION_TARGET_FRESHNESS_SECONDS,
    SurfaceAvailability,
    TelegramCommunitySnapshot,
    TelegramSurfaceKind,
)


class TelegramParticipationMode(StrEnum):
    CHANNEL_COMMENT = "CHANNEL_COMMENT"
    GROUP_REPLY = "GROUP_REPLY"
    STANDALONE_POST = "STANDALONE_POST"


@dataclass(frozen=True, slots=True)
class TelegramParticipationTarget:
    mode: TelegramParticipationMode | None
    target_url: str | None
    target_specific: bool
    resolution: str
    actionability: str
    reason: str | None = None
    target_published_at: datetime | None = None

    def metadata(self, *, now: datetime | None = None) -> dict:
        checked_now = now or datetime.now(UTC)
        published_at = self.target_published_at
        return {
            "action_target_url": self.target_url,
            "action_target_specific": self.target_specific,
            "action_target_resolution": self.resolution,
            "action_target_mode": self.mode.value if self.mode is not None else None,
            "action_target_quality": (
                "LATEST_COMMUNITY_SURFACE"
                if self.target_specific
                else "COMMUNITY_WRITE_SURFACE"
                if self.mode == TelegramParticipationMode.STANDALONE_POST
                else None
            ),
            "actionability": self.actionability,
            "community_only_reason": self.reason,
            "target_published_at": (
                published_at.isoformat() if published_at is not None else None
            ),
            "target_age_days": (
                None
                if published_at is None
                else round(
                    max(0.0, (checked_now - _aware(published_at)).total_seconds()) / 86400,
                    2,
                )
            ),
        }


def channel_post_fingerprint(peer, number, text, published) -> str | None:
    """Bind a channel post to a Telegram peer, body and publication time, not just a reusable handle."""
    if (
        type(peer) is not int or peer <= 0 or type(number) is not int or number <= 0
        or not isinstance(text, str) or not text.strip()
    ):
        return None
    if isinstance(published, str):
        try:
            published = datetime.fromisoformat(published)
        except ValueError:
            return None
    if not isinstance(published, datetime) or published.utcoffset() is None:
        return None
    return content_fingerprint(f"{peer}:{number}:{published.astimezone(UTC).isoformat()}:{text.strip()}")


def saved_channel_post_fingerprint(metadata: dict, url) -> str | None:
    target = canonical_public_post(url)
    if not target or metadata.get("native_research_status") != "VERIFIED":
        return None
    rows = [
        row for row in metadata.get("recent_context") or []
        if isinstance(row, dict) and canonical_public_post(row.get("url")) == target
    ]
    if len(rows) != 1 or rows[0].get("message_id") != int(target.rsplit("/", 1)[1]):
        return None
    row = rows[0]
    return channel_post_fingerprint(
        metadata.get("telegram_entity_id"), row["message_id"], row.get("text"), row.get("published_at"),
    )


def outdated_channel_post(metadata: dict, target: str, now: datetime) -> bool:
    """A recent source read does not make a known old publication fresh."""
    dates = []
    if canonical_public_post(metadata.get("action_target_url")) == target:
        dates.append(metadata.get("target_published_at"))
    for row in metadata.get("recent_context") or []:
        if isinstance(row, dict) and canonical_public_post(row.get("url")) == target:
            dates.append(row.get("published_at"))
    for raw in dates:
        if raw is None:
            continue
        try:
            published = _aware(datetime.fromisoformat(str(raw)))
            if not 0 <= (now - published).total_seconds() <= ACTION_TARGET_FRESHNESS_SECONDS:
                return True
        except (ValueError, OverflowError):
            return True
    return False


def latest_linked_comment_target(metadata: dict, handle: str) -> str | None:
    """Recover the latest native post for read-only checks when write capability is masked."""
    linked = metadata.get("linked_discussion_id")
    if (
        metadata.get("surface_kind") != TelegramSurfaceKind.CHANNEL.value
        or metadata.get("native_research_status") != "VERIFIED"
        or type(linked) is not int or linked <= 0 or linked == metadata.get("telegram_entity_id")
    ):
        return None
    messages = [
        item for item in metadata.get("recent_context") or []
        if isinstance(item, dict) and type(item.get("message_id")) is int
    ]
    latest = max(messages, key=lambda item: item["message_id"], default=None)
    if not latest:
        return None
    url = canonical_public_post(latest.get("url"))
    if url != f"https://t.me/{handle}/{latest['message_id']}" or outdated_channel_post(
        metadata, url, datetime.now(UTC),
    ):
        return None
    return url


def select_telegram_participation_target(
    snapshot: TelegramCommunitySnapshot,
    *,
    blocked_urls: set[str] | None = None,
    prefer_contextual_reply: bool = False,
) -> TelegramParticipationTarget:
    """Default to native group conversation; only explicit replies need a message ID.

    Channels still target the exact latest post. Groups can be joined and
    addressed directly without fabricating a reply to the most recent chat
    message. Opt in to replies only when conversation context warrants one.
    """
    blocked = {_normalize_url(value) for value in (blocked_urls or set()) if value}
    # Telegram message IDs are monotonic within one peer. A post without a
    # publication date (e.g. a media post) is still the newest if its ID is highest.
    latest = max(snapshot.recent_context, key=lambda item: item.message_id, default=None)
    latest_url = str(latest.url or "").strip() if latest is not None else ""
    latest_blocked = bool(latest_url and _normalize_url(latest_url) in blocked)
    latest_usable = bool(latest_url and not latest_blocked)
    unavailable_reason = (
        "NO_RECENT_POST"
        if latest is None
        else "LATEST_POST_URL_UNKNOWN"
        if not latest_url
        else "LATEST_POST_BLOCKED"
        if latest_blocked
        else None
    )

    if snapshot.kind == TelegramSurfaceKind.CHANNEL:
        if snapshot.comment_surface != SurfaceAvailability.AVAILABLE:
            return TelegramParticipationTarget(
                mode=None,
                target_url=None,
                target_specific=False,
                resolution="COMMUNITY_ONLY",
                actionability="RESEARCH_ONLY",
                reason="NO_COMMENT_SURFACE",
            )
        if not latest_usable:
            return TelegramParticipationTarget(
                mode=None,
                target_url=None,
                target_specific=False,
                resolution="COMMUNITY_ONLY",
                actionability="RESEARCH_ONLY",
                reason=unavailable_reason,
            )
        return TelegramParticipationTarget(
            mode=TelegramParticipationMode.CHANNEL_COMMENT,
            target_url=latest_url,
            target_specific=True,
            resolution="LATEST_COMMUNITY_TARGET",
            actionability="NEEDS_PREFLIGHT",
            target_published_at=_aware(latest.published_at),
        )

    if snapshot.kind == TelegramSurfaceKind.GROUP:
        if (
            snapshot.standalone_post_surface == SurfaceAvailability.AVAILABLE
            and not prefer_contextual_reply
        ):
            return TelegramParticipationTarget(
                mode=TelegramParticipationMode.STANDALONE_POST,
                target_url=snapshot.url,
                target_specific=False,
                resolution="COMMUNITY_STANDALONE_POST",
                actionability="NEEDS_PREFLIGHT",
            )
        if snapshot.reply_surface == SurfaceAvailability.AVAILABLE and latest_usable:
            return TelegramParticipationTarget(
                mode=TelegramParticipationMode.GROUP_REPLY,
                target_url=latest_url,
                target_specific=True,
                resolution="LATEST_COMMUNITY_TARGET",
                actionability="NEEDS_PREFLIGHT",
                target_published_at=_aware(latest.published_at),
            )
        # Standalone posting is a different action against the group itself,
        # not a reply to an older message.
        if snapshot.standalone_post_surface == SurfaceAvailability.AVAILABLE:
            return TelegramParticipationTarget(
                mode=TelegramParticipationMode.STANDALONE_POST,
                target_url=snapshot.url,
                target_specific=False,
                resolution="COMMUNITY_STANDALONE_POST",
                actionability="NEEDS_PREFLIGHT",
            )
        return TelegramParticipationTarget(
            mode=None,
            target_url=None,
            target_specific=False,
            resolution="COMMUNITY_ONLY",
            actionability="RESEARCH_ONLY",
            reason=(
                unavailable_reason
                if snapshot.reply_surface == SurfaceAvailability.AVAILABLE
                else "NO_GROUP_WRITE_SURFACE"
            ),
        )

    return TelegramParticipationTarget(
        mode=None,
        target_url=None,
        target_specific=False,
        resolution="COMMUNITY_ONLY",
        actionability="RESEARCH_ONLY",
        reason="UNSUPPORTED_TELEGRAM_ENTITY",
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _normalize_url(value: str) -> str:
    return str(value or "").strip().rstrip("/").split("?", 1)[0]
