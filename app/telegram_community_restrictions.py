from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_paid_messages import PRICE_FAILURES, star_amount

TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE = "telegram_community_restriction"
TELEGRAM_PUBLISHER_ACCESS_NAMESPACE = "telegram_publisher_access"
_HARD_RESTRICTION_CODES = {"ACCOUNT_BANNED_IN_COMMUNITY", "WRITE_FORBIDDEN"}
_HARD_RESTRICTION_SIGNALS = {"ACCOUNT_RESTRICTED", "WRITE_RESTRICTED"}


class TelegramCommunityRestrictionMemory:
    """Retain observed write denials for the publisher account, separately from audience fit.

    Generic WRITE_FORBIDDEN means an observed denial, not proof of a permanent ban.
    Same-account reconnects do not erase it. Unscoped legacy records require review;
    a different account never inherits a denial that has a known account scope.
    """

    def __init__(self, store: RuntimeStateStore | None = None) -> None:
        self._store = store or get_runtime_store()

    @staticmethod
    def account_key_from_user_id(value: object) -> str | None:
        try:
            user_id = int(value)
        except (TypeError, ValueError):
            return None
        return sha256(f"telegram:{user_id}".encode()).hexdigest() if user_id > 0 else None

    def account_key(self, project_id: UUID) -> str | None:
        connection = self._store.get("customer_telegram_connection", str(project_id)) or {}
        if connection.get("status") != "ACTIVE":
            return None
        return self.account_key_from_user_id(connection.get("telegram_user_id"))

    def get(self, project_id: UUID, community_handle: str) -> dict | None:
        base = self._key(project_id, community_handle)
        account = self.account_key(project_id)
        scoped = (
            self._store.get(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, f"{base}:{account}")
            if account
            else None
        )
        row = scoped or self._store.get(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, base)
        if row is None:
            return None
        saved = row.get("publisher_account_key")
        if account and saved and saved != account:
            return None
        if not account or not saved:
            return {**row, "account_scope_unverified": True}
        return row

    def latest_access(self, project_id: UUID, community_handle: str) -> dict | None:
        row = self._store.get(TELEGRAM_PUBLISHER_ACCESS_NAMESPACE, self._key(project_id, community_handle))
        account = self.account_key(project_id)
        return row if row and account and row.get("publisher_account_key") == account else None

    def observe_preflight(self, project_id: UUID, result: Any, *, account_key: str | None) -> None:
        if self.account_key(project_id) != account_key:
            return
        handle = getattr(result, "handle", None)
        if not handle:
            return
        status = str(getattr(result, "status", "PRECHECK_FAILED"))
        reason = str(getattr(result, "reason", "") or "")
        post_id = getattr(result, "post_id", None)
        price = {}
        # Legacy READY results predate tariff checks. Only a new group preflight
        # can supply this proof to the manual path that reuses the saved search.
        if status == "READY" and getattr(result, "action_target_mode", None) in {
            "GROUP_REPLY", "STANDALONE_POST",
        }:
            price["group_message_free"] = True
        if status == "PRECHECK_FAILED" and reason in PRICE_FAILURES:
            price = self._price_fields(
                reason, getattr(result, "peer_id", None), getattr(result, "required_stars", None),
            )
        self._store.put(
            TELEGRAM_PUBLISHER_ACCESS_NAMESPACE,
            self._key(project_id, handle),
            {
                "project_id": str(project_id),
                "community_handle": self._normalize_handle(handle),
                "publisher_account_key": account_key,
                "status": status,
                "post_id": post_id if type(post_id) is int and post_id > 0 else None,
                "reason": reason or None,
                "checked_at": datetime.now(UTC).isoformat(),
                **price,
            },
        )
        # Only explicit provider write denials/rights evidence become durable.
        # ChannelPrivateError, unknown access flags, FloodWait and transport errors do not.
        if status == "NO_WRITE_ACCESS" and reason in {
            "UserBannedInChannelError",
            "ChatWriteForbiddenError",
            "PARTICIPANT_SEND_MESSAGES_BLOCKED",
            "DEFAULT_SEND_MESSAGES_BLOCKED",
            "WRITE_ACCESS_RIGHTS_BLOCKED",
        }:
            self.remember(
                project_id,
                handle,
                reason=(
                    "ACCOUNT_BANNED_IN_COMMUNITY"
                    if reason == "UserBannedInChannelError"
                    else "WRITE_FORBIDDEN"
                ),
                source="PREFLIGHT",
                publisher_account_key=account_key,
                restriction_signal="ACCOUNT_RESTRICTED"
                if reason == "UserBannedInChannelError"
                else "WRITE_RESTRICTED",
            )

    def remember(
        self,
        project_id: UUID,
        community_handle: str,
        *,
        reason: str,
        source_action_id: UUID | str | None = None,
        restriction_signal: str | None = None,
        source: str = "USER_REPORTED",
        publisher_account_key: str | None = None,
        bind_current_account: bool = True,
    ) -> dict:
        normalized = self._normalize_handle(community_handle)
        if not normalized:
            raise ValueError("community_handle is required")
        account = publisher_account_key or (self.account_key(project_id) if bind_current_account else None)
        base = self._key(project_id, normalized)
        key = f"{base}:{account}" if account else base
        existing = self._store.get(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, key) or {}
        now = datetime.now(UTC).isoformat()
        record = {
            "project_id": str(project_id),
            "community_handle": normalized,
            "reason": str(reason or "NO_WRITE_ACCESS"),
            "publisher_account_key": account,
            "source": source,
            "restriction_signal": str(restriction_signal)
            if restriction_signal
            else existing.get("restriction_signal"),
            "source_action_id": str(source_action_id)
            if source_action_id is not None
            else existing.get("source_action_id"),
            "first_observed_at": existing.get("first_observed_at") or now,
            "last_observed_at": now,
        }
        self._store.put(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, key, record)
        # Preserve the historical lookup/export key; the scoped copy survives account switches.
        self._store.put(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, base, record)
        if account == self.account_key(project_id):
            self._invalidate_targets(project_id, normalized, record)
        return record

    def _invalidate_targets(self, project_id: UUID, handle: str, record: dict) -> None:
        for row in self._store.list_namespace("customer_live_opportunities"):
            if str(row.get("project_id")) != str(project_id) or row.get("status") == "PUBLISHED":
                continue
            if self._url_handle(row.get("url")) == handle:
                row.update(
                    status="STALE",
                    publishability="NO_WRITE_ACCESS",
                    publishability_detail="This publisher account has a recorded write restriction.",
                    last_checked_at=record["last_observed_at"],
                )
                self._store.put("customer_live_opportunities", f"{project_id}:{row['opportunity_id']}", row)
        project = self._store.get("customer_acquisition_projects", str(project_id)) or {}
        product_id = project.get("product_id")
        if not product_id:
            return
        owners = [
            p
            for p in self._store.list_namespace("customer_acquisition_projects")
            if not p.get("deleted_at") and str(p.get("product_id")) == str(product_id)
        ]
        if len(owners) != 1:
            return  # A product-shared play must not inherit another account's denial.
        payload = self._store.get("distribution_play_generation", str(product_id))
        if not payload:
            return
        opportunity_ids = set()
        for play in payload.get("plays") or []:
            opportunity_id = str(play.get("opportunity_id"))
            row = self._store.get("audience_distribution_opportunity", opportunity_id) or {}
            if str(row.get("product_id") or product_id) != str(product_id):
                continue
            metadata = row.get("metadata") or {}
            if (
                self._url_handle(row.get("url")) == handle
                or self._normalize_handle(metadata.get("handle")) == handle
            ):
                opportunity_ids.add(opportunity_id)
        changed = False
        for play in payload.get("plays") or []:
            if str(play.get("opportunity_id")) in opportunity_ids and play.get("status") == "READY":
                play["status"] = "BLOCKED"
                play["blockers"] = [
                    *(play.get("blockers") or []),
                    "Publisher account has a recorded Telegram write restriction",
                ]
                changed = True
        if changed:
            payload["ready_count"] = sum(p.get("status") == "READY" for p in payload["plays"])
            payload["blocked_count"] = sum(p.get("status") == "BLOCKED" for p in payload["plays"])
            self._store.put("distribution_play_generation", str(product_id), payload)

    @staticmethod
    def _price_fields(reason, peer, amount):
        price = {}
        if type(peer) is int and peer > 0:
            price["peer_id"] = peer
        if reason == "PAID_MESSAGE_REQUIRED" and star_amount(amount):
            price["required_stars"] = amount
        return price

    def _observe_price_failure(self, project_id, receipt, code, metadata):
        # The publisher can return an existing receipt. Its timestamp must never
        # refresh an old price or overwrite newer rights for this account.
        handle = self._normalize_handle(metadata.get("target_username"))
        account = self.account_key_from_user_id(metadata.get("telegram_user_id"))
        observed = getattr(receipt, "created_at", None)
        if (
            not handle or not account or account != self.account_key(project_id)
            or not isinstance(observed, datetime) or observed.utcoffset() is None
            or observed > datetime.now(UTC)
        ):
            return
        key = self._key(project_id, handle)
        previous = self._store.get(TELEGRAM_PUBLISHER_ACCESS_NAMESPACE, key)
        if previous:
            try:
                if datetime.fromisoformat(previous["checked_at"]) >= observed:
                    return
            except (KeyError, ValueError, TypeError):
                return
        post_id = metadata.get("reply_to_message_id")
        row = {
            "project_id": str(project_id), "community_handle": handle,
            "publisher_account_key": account, "status": "PRECHECK_FAILED",
            "post_id": post_id if type(post_id) is int and post_id > 0 else None,
            "reason": code, "checked_at": observed.astimezone(UTC).isoformat(),
            **self._price_fields(code, metadata.get("source_community_id"), metadata.get("required_stars")),
        }
        self._store.replace_snapshots([(TELEGRAM_PUBLISHER_ACCESS_NAMESPACE, key, previous, row)])

    def observe_publish_receipt(self, project_id: UUID, receipt: Any) -> dict | None:
        outcome = getattr(getattr(receipt, "outcome", None), "value", None)
        if str(outcome or getattr(receipt, "outcome", "")).upper() != "FAILED":
            return None
        metadata = getattr(receipt, "metadata", None)
        if not isinstance(metadata, dict):
            return None
        code = str(metadata.get("error_code") or "").upper()
        if code in PRICE_FAILURES:
            self._observe_price_failure(project_id, receipt, code, metadata)
            return None
        signal = str(metadata.get("restriction_signal") or "").upper()
        if code not in _HARD_RESTRICTION_CODES and signal not in _HARD_RESTRICTION_SIGNALS:
            return None
        handle = self._normalize_handle(metadata.get("target_username"))
        if not handle:
            return None
        return self.remember(
            project_id,
            handle,
            reason=code or "NO_WRITE_ACCESS",
            restriction_signal=signal or None,
            source_action_id=getattr(receipt, "action_id", None),
            source="PUBLISH_REJECTION",
            publisher_account_key=self.account_key_from_user_id(metadata.get("telegram_user_id")),
            bind_current_account=False,
        )

    def clear(self, project_id: UUID, community_handle: str) -> None:
        base, account = self._key(project_id, community_handle), self.account_key(project_id)
        if account:
            self._store.delete(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, f"{base}:{account}")
        self._store.delete(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, base)

    def reset(self) -> None:
        if self._store.ephemeral:
            self._store.clear_namespace(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE)
            self._store.clear_namespace(TELEGRAM_PUBLISHER_ACCESS_NAMESPACE)

    @classmethod
    def _key(cls, project_id: UUID, community_handle: str) -> str:
        return f"{project_id}:{cls._normalize_handle(community_handle)}"

    @staticmethod
    def _normalize_handle(value: object) -> str:
        return str(value or "").strip().lstrip("@").casefold()

    @staticmethod
    def _url_handle(value: object) -> str:
        parts = urlsplit(str(value or ""))
        return (
            parts.path.strip("/").split("/")[0].casefold() if parts.netloc in {"t.me", "telegram.me"} else ""
        )


telegram_community_restriction_memory = TelegramCommunityRestrictionMemory()
