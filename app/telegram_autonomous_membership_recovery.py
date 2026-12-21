"""Bounded Telegram membership recovery, separate from sending a message."""
from __future__ import annotations

import re
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID

from telethon.tl.functions.channels import JoinChannelRequest

from app.database_advisory_lock import postgres_session_advisory_lock
from app.distribution_schemas import AudienceDistributionMapView, DistributionActionView
from app.distribution_types import (
    DistributionActionStatus,
    DistributionActionType,
    DistributionPlatform,
    OpportunityKind,
)
from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_comment_access import preflight_comment_access
from app.telegram_community_promotion_rules import explicitly_prohibits_promotion
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_suitability import group_suitability
from app.telegram_group_target_guard import group_target_allowed
from app.telegram_opportunity_preflight import (
    TelegramOpportunityPreflightService,
    public_join_aliases,
    telegram_opportunity_preflight_service,
)
from app.telegram_participation_target import latest_linked_comment_target
from app.telegram_review_policy import telegram_review_policy
from app.telegram_search_languages import search_languages

AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS = "telegram_autonomous_join_attempts_v1"
_AUTONOMOUS_MAX_JOINS_PER_DAY = 3
_MAX_NATIVE_EVIDENCE_AGE = timedelta(hours=24)


class TelegramAutonomousJoinBlocked(ValueError):
    """Expected no-join result. Does not grant permission to retry."""


class TelegramAutonomousMembershipRecovery:
    def __init__(
        self, store: RuntimeStateStore | None = None, *,
        preflight: TelegramOpportunityPreflightService | None = None,
        restriction_checker=None,
        joiner=None,
    ) -> None:
        self.store = store or get_runtime_store()
        self.preflight = preflight or telegram_opportunity_preflight_service
        self.restrictions = TelegramCommunityRestrictionMemory(self.store)
        self.restriction_checker = restriction_checker or self.restrictions.get
        self.joiner = joiner or self._join_once

    @staticmethod
    async def _join_once(client, entity):
        await client(JoinChannelRequest(entity))

    @staticmethod
    def _mode(action_type: DistributionActionType) -> str:
        return {
            DistributionActionType.COMMENT: "CHANNEL_COMMENT",
            DistributionActionType.REPLY: "GROUP_REPLY",
            DistributionActionType.STANDALONE_POST: "STANDALONE_POST",
        }.get(action_type, "")

    def _check_group_quality(self, product_id: UUID, metadata: dict, entity=None) -> None:
        intake = self.store.get("product_intake", str(product_id)) or {}
        languages = search_languages(intake.get("product"))
        # A fresh count from the publisher can veto a previously adequate size.
        # It cannot supply evidence missing from the original public inspection.
        current_count = getattr(entity, "participants_count", None)
        if (
            group_suitability(metadata, languages) != "ELIGIBLE"
            or (current_count is not None and group_suitability(
                {**metadata, "member_count": current_count}, languages,
            ) != "ELIGIBLE")
        ):
            raise TelegramAutonomousJoinBlocked("GROUP_SUITABILITY_NOT_VERIFIED")

    def _mapped_metadata(self, product_id: UUID, action: DistributionActionView, mode: str) -> dict:
        raw = self.store.get("audience_distribution_map", str(product_id))
        if not isinstance(raw, dict):
            raise TelegramAutonomousJoinBlocked("AUDIENCE_MAP_MISSING")
        mapping = AudienceDistributionMapView.model_validate(raw)
        selected = [opp for opp in mapping.opportunities if opp.id == action.opportunity_id]
        if len(selected) != 1 or selected[0].platform != DistributionPlatform.TELEGRAM:
            raise TelegramAutonomousJoinBlocked("OPPORTUNITY_NOT_VERIFIED")
        opp = selected[0]
        if (mode == "CHANNEL_COMMENT") != (opp.kind == OpportunityKind.CHANNEL):
            raise TelegramAutonomousJoinBlocked("OPPORTUNITY_KIND_MISMATCH")
        if mode != "CHANNEL_COMMENT" and opp.kind != OpportunityKind.GROUP:
            raise TelegramAutonomousJoinBlocked("OPPORTUNITY_KIND_MISMATCH")
        return opp.metadata

    def _verified_opportunity(self, product_id: UUID, action: DistributionActionView,
                              mode: str) -> tuple[str, int, int | None]:
        meta = self._mapped_metadata(product_id, action, mode)
        semantic = meta.get("semantic_audience_fit") or {}
        semantic_direct = (
            isinstance(semantic, dict)
            and semantic.get("verdict") == "DIRECT"
            and float(semantic.get("confidence") or 0) >= 0.8
            and bool(semantic.get("evidence"))
        )
        audience_confirmed = (
            meta.get("research_audience_status") == "DIRECT_CONFIRMED"
            or semantic_direct
        )
        expected_url = str(action.target_url or "").rstrip("/")
        if (
            meta.get("native_research_status") != "VERIFIED"
            or str(meta.get("action_target_mode") or "") != mode
            or str(meta.get("action_target_url") or "").rstrip("/") != expected_url
            or meta.get("community_fit_pass") is not True
            or not audience_confirmed
        ):
            raise TelegramAutonomousJoinBlocked("NATIVE_TARGET_OR_AUDIENCE_NOT_VERIFIED")
        # Membership is a material provider write. Don't infer the rules from
        # the mere presence of comments, or from an LLM audience label.
        rules = meta.get("community_commercial_rules")
        if not (
            isinstance(rules, dict)
            and rules.get("status") == "VERIFIED_ALLOWED"
            and rules.get("allows_participation") is True
            and rules.get("allows_promotion") is True
            and str(rules.get("source_url") or "").startswith("https://")
        ):
            raise TelegramAutonomousJoinBlocked("COMMERCIAL_COMMUNITY_RULES_UNVERIFIED")

        checked = meta.get("research_last_native_checked_at") or meta.get("source_checked_at")
        try:
            date = datetime.fromisoformat(str(checked))
            date = date if date.tzinfo else date.replace(tzinfo=UTC)
            if not timedelta(0) <= datetime.now(UTC) - date <= _MAX_NATIVE_EVIDENCE_AGE:
                raise ValueError("Out of window")
        except (TypeError, ValueError) as exc:
            raise TelegramAutonomousJoinBlocked("LATEST_NATIVE_EVIDENCE_STALE") from exc

        handle = str(meta.get("handle") or "").lstrip("@").lower()
        entity_id = int(meta.get("telegram_entity_id") or 0)
        if entity_id <= 0:
            raise TelegramAutonomousJoinBlocked("NATIVE_ENTITY_ID_MISSING")
        parts = urlsplit(expected_url)
        segments = [p for p in parts.path.split("/") if p]
        if (
            parts.scheme != "https" or parts.netloc not in {"t.me", "telegram.me"}
            or not segments or segments[0].lower() != handle
            or (mode == "STANDALONE_POST" and len(segments) != 1)
            or (mode != "STANDALONE_POST" and (
                len(segments) != 2 or not segments[1].isdigit()
            ))
        ):
            raise TelegramAutonomousJoinBlocked("TARGET_HANDLE_OR_URL_CHANGED")
        return handle, entity_id, meta.get("linked_discussion_id")

    async def ensure_ready(
        self, *, project_id: UUID, product_id: UUID,
        action: DistributionActionView, allow_community_joins: bool,
    ) -> str:
        mode = self._mode(action.action_type)
        if (not mode or action.status != DistributionActionStatus.APPROVED
                or action.platform != DistributionPlatform.TELEGRAM):
            raise TelegramAutonomousJoinBlocked("ACTION_NOT_APPROVED_FOR_TELEGRAM")
        target = str(action.target_url or "")
        first = await self.preflight.check_target(project_id, target, mode)

        def check_group(entity=None):
            # A still-valid approved draft can outlive the active map. Its
            # historical snapshot identifies the peer, never its current eligibility.
            saved = None
            if first.status == "READY":
                saved = self.store.get("audience_distribution_opportunity", str(action.opportunity_id))
            meta = (saved.get("metadata") or {}) if saved else self._mapped_metadata(product_id, action, mode)
            peer = meta.get("telegram_entity_id")
            bindings = ("telegram_target_entity_id", "telegram_draft_entity_id")
            if (
                str(meta.get("handle") or "").lstrip("@").casefold() != str(first.handle or "").casefold()
                or meta.get("native_research_status") != "VERIFIED"
                or not group_target_allowed(self.store, product_id, first.handle, peer)
                or any(action.operational_metadata.get(key, peer) != peer for key in bindings)
                or (entity is not None and getattr(entity, "id", None) != peer)
            ):
                raise TelegramAutonomousJoinBlocked("GROUP_SUITABILITY_NOT_VERIFIED")
            if first.status == "JOIN_REQUIRED":
                self._check_group_quality(product_id, meta, entity)

        if first.status == "READY":
            if mode != "CHANNEL_COMMENT":
                check_group()
            return "READY"
        if first.status != "JOIN_REQUIRED":
            raise TelegramAutonomousJoinBlocked(f"WRITE_PREFLIGHT_{first.status}")
        if not allow_community_joins:
            raise TelegramAutonomousJoinBlocked("AUTONOMOUS_JOIN_NOT_AUTHORIZED")

        handle, channel_id, linked = self._verified_opportunity(product_id, action, mode)
        if mode != "CHANNEL_COMMENT":
            check_group()
        if mode == "CHANNEL_COMMENT" and linked is not None and first.linked_chat_id != linked:
            raise TelegramAutonomousJoinBlocked("LINKED_DISCUSSION_CHANGED")
        return await self._join_and_recheck(
            project_id=project_id, target=target, mode=mode, first=first,
            handle=handle, channel_id=channel_id,
            recheck_authority=check_group if mode != "CHANNEL_COMMENT" else None,
        )

    def _review_join_authority(
        self, project_id: UUID, product_id: UUID, action: str,
    ) -> tuple[dict, str, str]:
        project = self.store.get("customer_acquisition_projects", str(project_id)) or {}
        grant = self.store.get("customer_telegram_automation_authorization", str(project_id)) or {}
        mandate = self.store.get("growth_mandate", str(product_id)) or {}
        account = self.restrictions.account_key(project_id)
        if not (
            str(project.get("product_id") or "") == str(product_id)
            and not project.get("deleted_at")
            and not project.get("archived_at")
            and not project.get("autopilot_pause_reason")
            and project.get("status") not in {"PAUSED", "ARCHIVED", "DELETED"}
            and (project.get("channel_preferences") or {}).get("TELEGRAM") == "AUTO"
            and (project.get("channel_publisher_modes") or {}).get("TELEGRAM") == "CLIENT_OWNED"
            and mandate.get("status") == "ACTIVE"
            and "TELEGRAM" in (mandate.get("allowed_platforms") or [])
            and mandate.get("autonomous_prepare") is True
            and action in (mandate.get("allowed_actions") or [])
            and grant.get("status") == "ENABLED"
            and not grant.get("paused_at") and not grant.get("revoked_at")
            and grant.get("allow_community_joins") is True
            and account
        ):
            raise TelegramAutonomousJoinBlocked("REVIEW_JOIN_NOT_AUTHORIZED")
        return grant, account, telegram_review_policy(project)

    def _verified_review_source(
        self, product_id: UUID, handle: str, review_policy: str, kind: str, entity=None,
    ) -> dict:
        registry = TelegramCommunityRegistry(self.store)
        matching = [
            row for row in registry.list_for_product(product_id)
            if str(row.get("url") or "").rstrip("/").lower() == f"https://t.me/{handle}"
        ]
        if len(matching) != 1 or matching[0].get("kind") != kind:
            raise TelegramAutonomousJoinBlocked(f"PUBLIC_{kind}_NOT_VERIFIED")
        meta = registry.hydrate_metadata(matching[0])
        if not (
            meta.get("audience_decision") == "CONFIRMED"
            and meta.get("community_fit_pass") is True
            and meta.get("native_research_status") == "VERIFIED"
            and str(meta.get("handle") or "").lstrip("@").lower() == handle
        ):
            raise TelegramAutonomousJoinBlocked("NATIVE_TARGET_OR_AUDIENCE_NOT_VERIFIED")
        if explicitly_prohibits_promotion(meta.get("about")):
            raise TelegramAutonomousJoinBlocked("COMMUNITY_PROHIBITS_PROMOTION")
        if review_policy == "AUTOMATIC":
            rules = meta.get("community_commercial_rules") or {}
            fit = meta.get("semantic_audience_fit") or {}
            if not (
                isinstance(rules, dict)
                and rules.get("status") == "VERIFIED_ALLOWED"
                and rules.get("allows_participation") is True
                and rules.get("allows_promotion") is True
                and str(rules.get("source_url") or "").rstrip("/").lower() == f"https://t.me/{handle}"
            ):
                raise TelegramAutonomousJoinBlocked("COMMERCIAL_COMMUNITY_RULES_UNVERIFIED")
            if not (meta.get("research_audience_status") == "DIRECT_CONFIRMED" or (
                isinstance(fit, dict) and fit.get("verdict") == "DIRECT"
                and isinstance(fit.get("confidence"), (int, float)) and fit["confidence"] >= 0.8
                and fit.get("evidence")
            )):
                raise TelegramAutonomousJoinBlocked("NATIVE_TARGET_OR_AUDIENCE_NOT_VERIFIED")
        try:
            checked = datetime.fromisoformat(str(meta.get("source_checked_at")))
            checked = checked if checked.tzinfo else checked.replace(tzinfo=UTC)
            if not timedelta(0) <= datetime.now(UTC) - checked <= _MAX_NATIVE_EVIDENCE_AGE:
                raise ValueError("Out of window")
        except (TypeError, ValueError) as exc:
            raise TelegramAutonomousJoinBlocked("LATEST_NATIVE_EVIDENCE_STALE") from exc
        entity_id = meta.get("telegram_entity_id")
        if type(entity_id) is not int or entity_id <= 0:
            raise TelegramAutonomousJoinBlocked("NATIVE_ENTITY_ID_MISSING")
        if kind == "GROUP":
            self._check_group_quality(product_id, meta, entity)
        return meta

    async def prepare_group_for_review(
        self, *, project_id: UUID, product_id: UUID, target_url: str,
    ) -> str:
        """Join a verified public group under the current grant. This step never sends text."""
        match = re.fullmatch(r"https://t\.me/([a-zA-Z][a-zA-Z0-9_]{4,31})/?", target_url)
        if not match:
            raise TelegramAutonomousJoinBlocked("PUBLIC_GROUP_TARGET_REQUIRED")
        handle = match[1].lower()
        return await self._prepare_verified_membership(
            project_id, product_id, handle, f"https://t.me/{handle}", "STANDALONE_POST",
        )

    async def prepare_discussion_for_review(
        self, *, project_id: UUID, product_id: UUID, target_url: str,
    ) -> str:
        parsed = TelegramOpportunityPreflightService.parse_comment_target(target_url)
        if not parsed:
            raise TelegramAutonomousJoinBlocked("PUBLIC_POST_TARGET_REQUIRED")
        return await self._prepare_verified_membership(
            project_id, product_id, parsed.handle, target_url, "CHANNEL_COMMENT",
        )

    async def _prepare_verified_membership(self, project_id, product_id, handle, target, mode):
        comment = mode == "CHANNEL_COMMENT"
        action, kind = ("COMMENT", "CHANNEL") if comment else ("STANDALONE_POST", "GROUP")
        grant, account, policy = self._review_join_authority(project_id, product_id, action)

        def verified_ids(entity=None):
            meta = self._verified_review_source(product_id, handle, policy, kind, entity)
            if comment and target != latest_linked_comment_target(meta, handle):
                raise TelegramAutonomousJoinBlocked("LATEST_CHANNEL_POST_NOT_VERIFIED")
            return meta["telegram_entity_id"], meta.get("linked_discussion_id") if comment else None

        channel_id, linked = verified_ids()
        if self.restriction_checker(project_id, handle) is not None:
            raise TelegramAutonomousJoinBlocked("KNOWN_ACCOUNT_COMMUNITY_RESTRICTION")

        def recheck_authority(entity=None):
            if (grant, account, policy) != self._review_join_authority(project_id, product_id, action):
                raise TelegramAutonomousJoinBlocked("REVIEW_JOIN_AUTHORIZATION_CHANGED")
            if (channel_id, linked) != verified_ids(entity):
                raise TelegramAutonomousJoinBlocked("NATIVE_ENTITY_ID_CHANGED")

        first = await self.preflight.check_target(
            project_id, target, mode, **({"require_latest": True} if comment else {})
        )
        recheck_authority()
        if first.status not in {"READY", "JOIN_REQUIRED"}:
            raise TelegramAutonomousJoinBlocked(f"WRITE_PREFLIGHT_{first.status}")
        if comment and first.linked_chat_id != linked:
            raise TelegramAutonomousJoinBlocked("LINKED_DISCUSSION_CHANGED")
        if first.status == "READY":
            return "READY"
        return await self._join_and_recheck(
            project_id=project_id, target=target, mode=mode, first=first,
            handle=handle, channel_id=channel_id, review_product_id=product_id,
            account=account, recheck_authority=recheck_authority,
        )

    def _claim_join(self, project_id: UUID, destination_id: int, record: dict) -> str:
        # Serialize the shared cap and claim across authorizations and worker processes.
        lock_key = int.from_bytes(
            sha256(f"telegram-join:{project_id}".encode()).digest()[:8], "big", signed=True
        )
        lock = nullcontext(True) if self.store.ephemeral else postgres_session_advisory_lock(lock_key)
        with lock as acquired:
            if not acquired:
                raise TelegramAutonomousJoinBlocked("AUTONOMOUS_JOIN_CLAIM_BUSY")
            day = record["at"][:10]
            attempts = [
                row for row in self.store.list_namespace(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS)
                if row.get("project_id") == str(project_id)
                and str(row.get("at") or "").startswith(day)
            ]
            if len(attempts) >= _AUTONOMOUS_MAX_JOINS_PER_DAY:
                raise TelegramAutonomousJoinBlocked("AUTONOMOUS_DAILY_JOIN_LIMIT")
            attempt_key = f"{project_id}:{destination_id}"
            if not self.store.put_if_absent(
                AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS, attempt_key, record
            ):
                raise TelegramAutonomousJoinBlocked("PREVIOUS_JOIN_ATTEMPT_REQUIRES_REVIEW")
        return attempt_key

    async def _join_and_recheck(
        self, *, project_id, target, mode, first, handle, channel_id,
        review_product_id=None, account=None, recheck_authority=None,
    ) -> str:
        if self.restriction_checker(project_id, handle) is not None:
            raise TelegramAutonomousJoinBlocked("KNOWN_ACCOUNT_COMMUNITY_RESTRICTION")
        if mode == "CHANNEL_COMMENT":
            if (type(first.linked_chat_id) is not int or first.linked_chat_id <= 0
                    or first.linked_chat_id == channel_id):
                raise TelegramAutonomousJoinBlocked("LINKED_DISCUSSION_UNRESOLVED")
            destination_id = first.linked_chat_id
        else:
            destination_id = channel_id

        # One irreversible attempt per group/connected project, independent
        # of how many actions reference it. Reserve before any Telegram writes.
        record = {
            "project_id": str(project_id), "target_id": destination_id,
            "at": datetime.now(UTC).isoformat(), "status": "IN_PROGRESS",
        }
        if review_product_id:
            record.update(product_id=str(review_product_id), handle=handle, publisher_account_key=account)
        if review_product_id and mode == "CHANNEL_COMMENT":
            record.update(source_channel_id=channel_id, source_post_url=target)
        attempt_key = None
        client = None
        status = "INDETERMINATE"
        try:
            client, error = self.preflight._client_for_project(project_id, handle, None, mode)
            if error is not None or client is None:
                raise TelegramAutonomousJoinBlocked("ACCOUNT_SESSION_UNAVAILABLE")
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramAutonomousJoinBlocked("ACCOUNT_SESSION_UNAUTHORIZED")
            if account is not None:
                me = await client.get_me()
                if account != self.restrictions.account_key_from_user_id(getattr(me, "id", None)):
                    raise TelegramAutonomousJoinBlocked("PUBLISHER_ACCOUNT_CHANGED")
            entity = await client.get_entity("@" + handle)
            if int(getattr(entity, "id", 0) or 0) != channel_id:
                raise TelegramAutonomousJoinBlocked("NATIVE_ENTITY_ID_CHANGED")
            if mode == "CHANNEL_COMMENT":
                current = await preflight_comment_access(client, entity)
                if current.linked_chat_id != destination_id:
                    raise TelegramAutonomousJoinBlocked("LINKED_DISCUSSION_CHANGED")
                if current.status != "JOIN_REQUIRED":
                    raise TelegramAutonomousJoinBlocked("JOIN_NOT_CURRENTLY_REQUIRED")
                join_entity = current._linked_entity
                if join_entity is None or int(join_entity.id) != destination_id:
                    raise TelegramAutonomousJoinBlocked("LINKED_ENTITY_ID_CHANGED")
                if recheck_authority:
                    if not getattr(entity, "broadcast", False):
                        raise TelegramAutonomousJoinBlocked("LINKED_ENTITY_ID_CHANGED")
                    post = TelegramOpportunityPreflightService.parse_comment_target(target)
                    message = await TelegramOpportunityPreflightService._post_for_check(
                        client, entity, post.post_id, True
                    )
                    replies = getattr(message, "replies", None)
                    if (getattr(message, "id", None) != post.post_id or replies is None
                            or getattr(replies, "comments", None) is False
                            or getattr(replies, "channel_id", None) not in {None, destination_id}):
                        raise TelegramAutonomousJoinBlocked("LATEST_CHANNEL_POST_NOT_VERIFIED")
            else:
                if not bool(getattr(entity, "megagroup", False)):
                    raise TelegramAutonomousJoinBlocked("TARGET_IS_NOT_A_GROUP")
                if recheck_authority and bool(getattr(
                    getattr(entity, "default_banned_rights", None), "send_messages", False
                )):
                    raise TelegramAutonomousJoinBlocked("COMMUNITY_WRITE_RIGHTS_BLOCKED")
                group_status, _reason = await self.preflight._group_write_status(
                    client, entity
                )
                if group_status != "JOIN_REQUIRED":
                    raise TelegramAutonomousJoinBlocked("JOIN_NOT_CURRENTLY_REQUIRED")
                join_entity = entity

            aliases = public_join_aliases(join_entity)
            if recheck_authority:
                recheck_authority(join_entity)
                if not aliases or (mode != "CHANNEL_COMMENT" and handle not in aliases):
                    raise TelegramAutonomousJoinBlocked("PUBLIC_MEMBERSHIP_TARGET_REQUIRED")
            if any(self.restriction_checker(project_id, name) is not None
                   for name in dict.fromkeys((handle, *aliases))):
                raise TelegramAutonomousJoinBlocked("KNOWN_ACCOUNT_COMMUNITY_RESTRICTION")
            # Local checks and read-only Telegram calls cannot have joined the group.
            # Claim the write only once we are actually ready to send it.
            attempt_key = self._claim_join(project_id, destination_id, record)
            await self.joiner(client, join_entity)
            status = "JOIN_ATTEMPTED"
        except Exception as exc:
            status = f"BLOCKED_{type(exc).__name__}"
            raise TelegramAutonomousJoinBlocked(
                str(exc) if isinstance(exc, TelegramAutonomousJoinBlocked)
                else "AUTONOMOUS_JOIN_REMOTE_RESULT_UNCERTAIN" if attempt_key
                else "AUTONOMOUS_JOIN_PREFLIGHT_RETRYABLE"
            ) from exc
        finally:
            if client is not None:
                await self.preflight._disconnect_safely(client)
            if attempt_key is not None:
                record["status"] = status
                self.store.put(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS, attempt_key, record)

        # New read-only session and target-specific preflight; joining is never
        # enough to automatically conclude that content can be published.
        options = {"require_latest": True} if recheck_authority and mode == "CHANNEL_COMMENT" else {}
        second = await self.preflight.check_target(project_id, target, mode, **options)
        if second.status != "READY":
            raise TelegramAutonomousJoinBlocked(
                f"POST_JOIN_WRITE_PREFLIGHT_{second.status}"
            )
        if mode == "CHANNEL_COMMENT" and second.linked_chat_id != destination_id:
            raise TelegramAutonomousJoinBlocked("LINKED_DISCUSSION_CHANGED")
        if recheck_authority:
            recheck_authority()
            record.update(status="JOINED_AND_READY", ready_at=datetime.now(UTC).isoformat())
            self.store.put(AUTONOMOUS_TELEGRAM_JOIN_ATTEMPTS_NS, attempt_key, record)
        return "JOINED_AND_READY"


telegram_autonomous_membership_recovery = TelegramAutonomousMembershipRecovery()
