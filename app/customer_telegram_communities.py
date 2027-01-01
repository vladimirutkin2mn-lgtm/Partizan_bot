"""Read-only customer projection of the same registry used by Telegram research."""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, Field

from app.community_first_live_opportunities import RECHECK_INTERVAL
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_access_failure import AccessFailure, ChannelReason, access_failure_code, discussion_reason
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_suitability import (
    GROUP_ACTIVITY_DAYS,
    MIN_GROUP_MEMBERS,
    GroupSuitability,
    group_activity_at,
    group_language,
    group_suitability,
)
from app.telegram_paid_messages import PRICE_FAILURES, star_amount
from app.telegram_participation_target import outdated_channel_post
from app.telegram_public_post_links import canonical_public_post
from app.telegram_search_languages import search_languages
from app.telegram_search_rotation import saved_message_language

# Presentation only: the normal discovery cadence. Never grants execution permission.
SNAPSHOT_DISPLAY_WINDOW = timedelta(hours=6)


def public_telegram_url(value: object) -> str | None:
    try:
        parts = urlsplit(str(value or ""))
        if parts.scheme != "https" or parts.netloc.lower() not in {"t.me", "telegram.me"}:
            return None
        path = parts.path.strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_]{5,32}(?:/[0-9]+)?", path):
            return None
        if path.split("/")[0].lower() in {"joinchat", "share", "proxy", "login"}:
            return None
        return f"https://t.me/{path}"
    except ValueError:
        return None


def telegram_handle(value: object) -> str | None:
    url = public_telegram_url(value)
    return urlsplit(url).path.strip("/").split("/")[0].lower() if url else None


def timestamp(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        return None


class CustomerTelegramCommunityView(BaseModel):
    community_id: str
    title: str
    community_url: str | None = None
    handle: str | None = None
    audience_decision: Literal["CONFIRMED", "REJECTED", "UNKNOWN"]
    decision_detail: str
    last_post_url: str | None = None
    standalone_target_url: str | None = None
    last_checked_at: datetime | None = None
    last_message_language: Literal["ru", "en", "uk"] | None = None
    member_count: int | None = None
    last_activity_at: datetime | None = None
    group_language: Literal["ru", "en", "uk"] | None = None
    group_language_matches: bool | None = None
    group_suitability: GroupSuitability | None = None
    group_min_members: int | None = None
    group_activity_days: int | None = None
    snapshot_state: Literal["CHECKED", "OLDER", "UNVERIFIED"] = "UNVERIFIED"
    source: Literal["SAVED_REGISTRY"] = "SAVED_REGISTRY"
    discovery_source: Literal["TAVILY"] | None = Field(default=None, exclude_if=lambda value: value is None)
    write_access_state: Literal[
        "UNKNOWN", "READY", "JOIN_REQUIRED", "BLOCKED", "RECHECK_REQUIRED"
    ] = "UNKNOWN"
    write_access_detail: str = "Writing access for the connected account has not been confirmed."
    write_access_checked_at: datetime | None = None
    write_access_failure: AccessFailure | None = None
    required_stars: int | None = Field(default=None, exclude_if=lambda value: value is None)
    channel_reason: ChannelReason | None = Field(default=None, exclude_if=lambda value: value is None)


def _source_reason(metadata, handle, target, current) -> ChannelReason | None:
    """Explain the saved post separately from the sender's last access check."""
    if metadata.get("audience_decision") != "CONFIRMED":
        return "AUDIENCE_UNCONFIRMED"
    checked = timestamp(metadata.get("source_checked_at"))
    if (not handle or not checked or checked > current or metadata.get("native_research_status") != "VERIFIED"
            or str(metadata.get("handle") or "").casefold() != handle):
        return "SOURCE_UNVERIFIED"
    if current - checked >= RECHECK_INTERVAL:
        return "SOURCE_EXPIRED"
    if not target or telegram_handle(target) != handle:
        reason = metadata.get("community_only_reason")
        if reason in (
            "NO_COMMENT_SURFACE", "NO_RECENT_POST", "LATEST_POST_URL_UNKNOWN", "LATEST_POST_BLOCKED",
        ):
            return reason
        return "POST_UNVERIFIED"
    if outdated_channel_post(metadata, target, current):
        return "POST_OUTDATED"
    if metadata.get("comment_surface") == "UNAVAILABLE":
        return "NO_COMMENT_SURFACE"
    return None


class CustomerTelegramCommunityService:
    def __init__(self, store: RuntimeStateStore | None = None):
        self._store = store or get_runtime_store()
        self._registry = TelegramCommunityRegistry(self._store)
        self._restrictions = TelegramCommunityRestrictionMemory(self._store)

    def _write_access(self, project_id, handle, current, *, channel=None, peer_id=None):
        if not handle:
            return {"channel_reason": "SOURCE_UNVERIFIED"} if channel is not None else {}
        restriction = self._restrictions.get(project_id, handle)
        if restriction:
            legacy = restriction.get("account_scope_unverified") is True
            checked = timestamp(restriction.get("last_observed_at"))
            reason = None
            if channel is not None:
                reason = "ACCOUNT_UNVERIFIED" if legacy else (
                    "ACCOUNT_RESTRICTED" if restriction.get("reason") == "ACCOUNT_BANNED_IN_COMMUNITY"
                    else "NO_WRITE_ACCESS"
                )
            return dict(
                channel_reason=reason,
                write_access_state="RECHECK_REQUIRED" if legacy else "BLOCKED",
                write_access_detail=(
                    "A saved writing restriction needs review for the connected account. "
                    "This community is not a publishing target."
                    if legacy else
                    "Writing is restricted for this connected account. "
                    "This community is excluded from publishing until the restriction is reviewed."
                ),
                write_access_checked_at=checked if checked and checked <= current else None,
            )
        access = self._restrictions.latest_access(project_id, handle) or {}
        checked = timestamp(access.get("checked_at"))
        target = canonical_public_post(channel.get("action_target_url")) if channel is not None else None
        reason = _source_reason(channel, handle, target, current) if channel is not None else None
        if not checked or checked > current:
            return {"channel_reason": reason or "ACCESS_NOT_CHECKED"} if channel is not None else {}
        state = access.get("status") or access.get("state")
        failure = access_failure_code(access.get("reason")) if state == "PRECHECK_FAILED" else None
        if failure in PRICE_FAILURES and (
            current - checked > SNAPSHOT_DISPLAY_WINDOW
            or type(peer_id) is not int or peer_id != access.get("peer_id")
        ):
            failure = None
        if channel is not None:
            post_id = access.get("post_id")
            if target and post_id is not None and post_id != int(target.rsplit("/", 1)[1]):
                # A denial or permission for an older post cannot describe the new post.
                state, failure, reason = "RECHECK_REQUIRED", None, "CHECKED_OTHER_POST"
            elif state == "NO_DISCUSSION":
                reason = discussion_reason(access.get("reason"))
            elif state in ("JOIN_REQUIRED", "NO_WRITE_ACCESS"):
                reason = state
            elif state == "PRECHECK_FAILED":
                reason = failure or "ACCESS_FAILED"
            elif state == "READY" and current - checked > SNAPSHOT_DISPLAY_WINDOW:
                reason = reason or "ACCESS_EXPIRED"
            elif state != "READY":
                reason = reason or "ACCESS_NOT_CHECKED"
        stars = star_amount(access.get("required_stars")) if failure == "PAID_MESSAGE_REQUIRED" else None
        if failure in PRICE_FAILURES:
            state = "RECHECK_REQUIRED"
            if failure == "MESSAGE_PRICE_UNKNOWN":
                detail = "The price of sending a message could not be verified."
            else:
                detail = f"Sending a message requires {stars or 'Telegram'} Stars."
        elif state == "READY" and current - checked <= SNAPSHOT_DISPLAY_WINDOW:
            state, detail = "READY", (
                "The last saved check allowed this account to write. "
                "Access is checked again before drafting and sending."
            )
        elif state == "JOIN_REQUIRED":
            state, detail = "JOIN_REQUIRED", (
                "This account must join the discussion before writing. "
                "No message is prepared until access is verified."
            )
        else:
            state, detail = "RECHECK_REQUIRED", (
                "Writing access needs a fresh check. "
                "This is not a confirmed permanent ban or a publishing target."
            )
        return dict(
            channel_reason=reason,
            write_access_state=state, write_access_detail=detail,
            write_access_checked_at=checked, write_access_failure=failure, required_stars=stars,
        )

    def channel_reason(self, project_id, handle, metadata, current) -> ChannelReason | None:
        """Take a diagnostic snapshot only. Never restore access from a saved decision."""
        return self._write_access(
            project_id, handle, current, channel=metadata, peer_id=metadata.get("telegram_entity_id"),
        ).get("channel_reason")

    def _rows(self, project_id: UUID) -> list[dict]:
        project = self._store.get("customer_acquisition_projects", str(project_id)) or {}
        if project.get("deleted_at") or not project.get("product_id"):
            return []
        return self._registry.list_for_product(project["product_id"])

    def _group_languages(self, project_id: UUID) -> tuple[str, ...]:
        project = self._store.get("customer_acquisition_projects", str(project_id)) or {}
        if project.get("deleted_at") or not project.get("product_id"):
            return ()
        intake = self._store.get("product_intake", str(project["product_id"])) or {}
        return search_languages(intake.get("product"))

    @staticmethod
    def _group_evidence(metadata, languages, current):
        # Reading a snapshot never requires joining the community. A historical
        # observation can still explain an exclusion even if its target expired.
        count = metadata.get("member_count")
        language = group_language(metadata, now=current)
        reason = group_suitability(metadata, languages, now=current)
        return dict(
            member_count=count if type(count) is int and 0 <= count < 2**31 else None,
            last_activity_at=group_activity_at(metadata, now=current),
            group_language=language,
            group_language_matches=language in languages if language and languages else None,
            group_suitability=reason,
            group_min_members=MIN_GROUP_MEMBERS if reason == "TOO_SMALL" else None,
            group_activity_days=GROUP_ACTIVITY_DAYS if reason == "INACTIVE" else None,
        )

    def _channel_post(self, project_id, handle, metadata, now):
        """An old card cannot restore a post after its source or access stopped matching."""
        target = canonical_public_post(metadata.get("action_target_url"))
        checked = timestamp(metadata.get("source_checked_at"))
        if (not handle or not target or telegram_handle(target) != handle
                or metadata.get("native_research_status") != "VERIFIED"
                or metadata.get("audience_decision") != "CONFIRMED"
                or not checked or not timedelta(0) <= now - checked < RECHECK_INTERVAL
                or outdated_channel_post(metadata, target, now)):
            return None
        latest = self._restrictions.latest_access(project_id, handle) or {}
        observed = timestamp(latest.get("checked_at"))
        same_target = latest.get("post_id") in (None, int(target.rsplit("/", 1)[1]))
        if (observed and observed >= checked and same_target
                and latest.get("status") in {"PRECHECK_FAILED", "NO_DISCUSSION", "NO_WRITE_ACCESS"}):
            # The regular registry rotation may read this channel again. An
            # unavailable message is not a durable community or account ban.
            return None
        return target

    def preflight_targets(
        self, project_id: UUID, items: list, *, channel_posts: dict[str, str | None] | None = None,
    ) -> list:
        """Use the same registry verdict for live cards and the adaptive distribution."""
        known = {}
        current = datetime.now(UTC)
        languages = self._group_languages(project_id)
        posts = {} if channel_posts is None else channel_posts
        posts.clear()
        for row in self._rows(project_id):
            metadata = self._registry.hydrate_metadata(row)
            handle = telegram_handle(row.get("url"))
            keys = {handle or str(row.get("url") or "").rstrip("/")}
            keys.update(str(alias)[7:] for alias in row.get("aliases", [])
                        if str(alias).startswith("handle:"))
            kind = row.get("kind")
            if kind == "CHANNEL":
                post = self._channel_post(project_id, handle, metadata, current)
                for key in keys:
                    posts[key] = post if key == handle else None
            for key in keys:
                known[key] = metadata, kind
        result = []
        for item in items:
            if item.platform == "TELEGRAM":
                url = str(item.url).rstrip("/")
                key = telegram_handle(url) or url
                metadata, kind = known.get(key, ({}, None))
                if metadata.get("audience_decision") == "REJECTED":
                    continue
                if kind == "GROUP" and group_suitability(metadata, languages, now=current) != "ELIGIBLE":
                    continue
                if self._restrictions.get(project_id, telegram_handle(url) or ""):
                    continue
                latest = str(metadata.get("action_target_url") or "").rstrip("/")
                if kind == "CHANNEL":
                    if not posts[key] or posts[key] != canonical_public_post(url):
                        continue
                elif (metadata.get("audience_decision") == "CONFIRMED"
                        and metadata.get("native_research_status") == "VERIFIED"
                        and latest and latest != url):
                    continue
            result.append(item)
        return result

    def for_project(
        self, project_id: UUID, *, now: datetime | None = None,
    ) -> list[CustomerTelegramCommunityView]:
        current = now or datetime.now(UTC)
        languages = self._group_languages(project_id)
        result = []
        for row in self._rows(project_id):
            metadata = self._registry.hydrate_metadata(row)
            decision = metadata.get("audience_decision", "UNKNOWN")
            if decision not in {"CONFIRMED", "REJECTED"}:
                decision = "UNKNOWN"
            community_url = public_telegram_url(row.get("url"))
            handle = telegram_handle(community_url)
            # Never expose invite tokens, private peer IDs or arbitrary registry metadata.
            community_url = f"https://t.me/{handle}" if handle else None
            verified = metadata.get("native_research_status") == "VERIFIED"
            target = public_telegram_url(metadata.get("action_target_url"))
            post = standalone = None
            if target and handle and telegram_handle(target) == handle and decision == "CONFIRMED":
                mode = metadata.get("action_target_mode")
                if mode == "STANDALONE_POST":
                    capabilities = metadata.get("surface_capabilities")
                    if (
                        verified and row.get("kind") == "GROUP"
                        and target.casefold() == community_url
                        and metadata.get("action_target_specific") is False
                        and isinstance(capabilities, dict)
                        and capabilities.get("standalone_post") == "AVAILABLE"
                    ):
                        standalone = community_url
                elif len(urlsplit(target).path.strip("/").split("/")) == 2:
                    post = target
            checked = timestamp(metadata.get("source_checked_at"))
            if checked and checked > current:
                checked = None
            # A dated snapshot can describe one message even while the audience
            # is pending. This is separate from eligible search coverage.
            language = None
            group = {}
            peer = metadata.get("telegram_entity_id")
            if (
                decision != "REJECTED" and checked and verified and handle
                and str(metadata.get("handle") or "").casefold() == handle
                and type(peer) is int and peer > 0
            ):
                language = saved_message_language(metadata, now=current)
                if row.get("kind") == "GROUP" and metadata.get("surface_kind") in (None, "GROUP"):
                    group = self._group_evidence(metadata, languages, current)
            if row.get("kind") == "GROUP" and group.get("group_suitability") != "ELIGIBLE":
                post = standalone = None
                if handle and decision != "REJECTED":
                    group.setdefault("group_suitability", "RECHECK_REQUIRED")
            access = self._write_access(
                project_id, handle, current, peer_id=peer,
                channel=metadata if row.get("kind") == "CHANNEL" and decision != "REJECTED" else None,
            )
            if access.get("write_access_failure") in PRICE_FAILURES:
                post = standalone = None
            state = "UNVERIFIED"
            if (post or standalone) and checked and verified:
                state = "CHECKED" if timedelta(0) <= current - checked <= SNAPSHOT_DISPLAY_WINDOW else "OLDER"
            reason = str(metadata.get("community_fit_reason") or "")
            detail = (
                "Rejected by you" if decision == "REJECTED" and reason.startswith("USER_")
                else "Audience does not match this product" if decision == "REJECTED"
                else "Audience fit is already confirmed" if decision == "CONFIRMED"
                else "Audience fit needs verification"
            )
            result.append(CustomerTelegramCommunityView(
                community_id=sha256(str(
                    row.get("id") or row.get("canonical_key") or row.get("url") or "unknown"
                ).encode()).hexdigest()[:24],
                title=str(row.get("title") or "Saved Telegram community")[:300],
                community_url=community_url, handle=handle, audience_decision=decision,
                decision_detail=detail, last_post_url=post, standalone_target_url=standalone,
                last_checked_at=checked, last_message_language=language,
                snapshot_state=state,
                discovery_source="TAVILY" if metadata.get("discovery_source") == "TAVILY" else None,
                **group,
                **access,
            ))
        return sorted(result, key=lambda item: (item.title.casefold(), item.community_id))

    def live_for_project(self, project_id: UUID, items: list) -> list:
        """Old operational cards cannot override a current decision or native snapshot."""
        by_handle = {row.handle: row for row in self.for_project(project_id) if row.handle}
        result = []
        for item in items:
            if item.platform != "TELEGRAM":
                result.append(item)
                continue
            row = by_handle.get(telegram_handle(item.url))
            if row and row.audience_decision == "REJECTED":
                continue
            target = public_telegram_url(item.url)
            matches = row is not None and target is not None and target == row.last_post_url
            if row is not None and item.kind == "STANDALONE_POST":
                matches = (
                    target is not None and target.casefold() == row.standalone_target_url
                    and row.write_access_state == "READY" and item.publishability == "READY"
                )
            if row and row.write_access_state in {"BLOCKED", "RECHECK_REQUIRED", "JOIN_REQUIRED"}:
                item = item.model_copy(update={
                    "status": "STALE", "freshness": "STALE", "publishability": "NEEDS_REVIEW",
                    "publishability_detail": row.write_access_detail,
                })
            elif (not row or row.audience_decision != "CONFIRMED"
                    or row.snapshot_state != "CHECKED"
                    or not matches):
                item = item.model_copy(update={
                    "status": "STALE", "freshness": "STALE", "publishability": "NEEDS_REVIEW",
                    "publishability_detail": "Saved historical snapshot; not a current publishing target.",
                })
            result.append(item)
        return result

    def research_for_project(self, project_id: UUID, items: list) -> list:
        excluded = {row.handle for row in self.for_project(project_id)
                    if row.audience_decision == "REJECTED" and row.handle}
        return [item for item in items if telegram_handle(item.community_url) not in excluded]


customer_telegram_community_service = CustomerTelegramCommunityService()
