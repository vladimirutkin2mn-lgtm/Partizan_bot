"""Read-only customer projection of the same registry used by Telegram research."""

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel

from app.runtime_store import RuntimeStateStore, get_runtime_store
from app.telegram_community_registry import TelegramCommunityRegistry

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
    except (TypeError, ValueError):
        return None


class CustomerTelegramCommunityView(BaseModel):
    community_id: str
    title: str
    community_url: str | None = None
    handle: str | None = None
    audience_decision: Literal["CONFIRMED", "REJECTED", "UNKNOWN"]
    decision_detail: str
    last_post_url: str | None = None
    last_checked_at: datetime | None = None
    snapshot_state: Literal["CHECKED", "OLDER", "UNVERIFIED"] = "UNVERIFIED"
    source: Literal["SAVED_REGISTRY"] = "SAVED_REGISTRY"


class CustomerTelegramCommunityService:
    def __init__(self, store: RuntimeStateStore | None = None):
        self._store = store or get_runtime_store()
        self._registry = TelegramCommunityRegistry(self._store)

    def _rows(self, project_id: UUID) -> list[dict]:
        project = self._store.get("customer_acquisition_projects", str(project_id)) or {}
        if project.get("deleted_at") or not project.get("product_id"):
            return []
        return self._registry.list_for_product(project["product_id"])

    def preflight_targets(self, project_id: UUID, items: list) -> list:
        """Reject settled negative decisions and superseded targets, without a new TTL gate."""
        known = {}
        for row in self._rows(project_id):
            metadata = self._registry.hydrate_metadata(row)
            keys = {telegram_handle(row.get("url")) or str(row.get("url") or "").rstrip("/")}
            keys.update(str(alias)[7:] for alias in row.get("aliases", [])
                        if str(alias).startswith("handle:"))
            for key in keys:
                known[key] = metadata
        result = []
        for item in items:
            if item.platform == "TELEGRAM":
                url = str(item.url).rstrip("/")
                metadata = known.get(telegram_handle(url) or url, {})
                if metadata.get("audience_decision") == "REJECTED":
                    continue
                latest = str(metadata.get("action_target_url") or "").rstrip("/")
                if (metadata.get("audience_decision") == "CONFIRMED"
                        and metadata.get("native_research_status") == "VERIFIED"
                        and latest and latest != url):
                    continue
            result.append(item)
        return result

    def for_project(
        self, project_id: UUID, *, now: datetime | None = None,
    ) -> list[CustomerTelegramCommunityView]:
        current = now or datetime.now(UTC)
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
            post = public_telegram_url(metadata.get("action_target_url"))
            if not handle or telegram_handle(post) != handle or decision != "CONFIRMED":
                post = None
            if post and len(urlsplit(post).path.strip("/").split("/")) != 2:
                post = None
            checked = timestamp(metadata.get("source_checked_at"))
            if checked and checked > current:
                checked = None
            verified = metadata.get("native_research_status") == "VERIFIED"
            state = "UNVERIFIED"
            if post and checked and verified:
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
                decision_detail=detail, last_post_url=post, last_checked_at=checked,
                snapshot_state=state,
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
            if (not row or row.audience_decision != "CONFIRMED"
                    or row.snapshot_state != "CHECKED"
                    or public_telegram_url(item.url) != row.last_post_url):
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
