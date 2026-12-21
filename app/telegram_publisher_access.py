"""Publisher-account gates for customer discovery and drafting; never sends or joins."""

from urllib.parse import urlsplit
from uuid import UUID

from app.runtime_store import get_runtime_store
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_format import latest_group_message
from app.telegram_group_target_guard import group_target_allowed


class TelegramPublisherAccessError(ValueError):
    """The selected target failed its access check before any text generation."""


class TelegramPublisherAccessGate:
    def __init__(self, store=None, preflight=None):
        self.store = store or get_runtime_store()
        self.preflight = preflight
        self.restrictions = TelegramCommunityRestrictionMemory(self.store)

    def project_id(self, product_id, explicit=None):
        rows = [
            row
            for row in self.store.list_namespace("customer_acquisition_projects")
            if not row.get("deleted_at") and str(row.get("product_id")) == str(product_id)
        ]
        if explicit is not None:
            selected = [row for row in rows if str(row.get("id")) == str(explicit)]
            if rows and not selected:
                raise ValueError("Telegram publisher project does not belong to this product")
            rows = selected
        if not rows:
            return None  # Generic operator/offline research has no customer publisher account.
        owned = [
            row
            for row in rows
            if (row.get("channel_publisher_modes") or {}).get("TELEGRAM") == "CLIENT_OWNED"
        ]
        if not owned:
            return None
        if len(rows) != 1:
            raise ValueError("Telegram publisher access requires one explicit customer project")
        return UUID(str(owned[0]["id"]))

    def restricted_handles(self, product_id):
        selected = self.project_id(product_id)
        if selected is None:
            return set()
        return {
            str(row.get("community_handle"))
            for row in self.store.list_namespace("telegram_community_restriction")
            if str(row.get("project_id")) == str(selected)
            and self.restrictions.get(selected, str(row.get("community_handle") or "")) is not None
        }

    async def target(self, product_id, target_url, mode, *, require_latest=False):
        selected = self.project_id(product_id)
        if selected is None:
            return None
        options = {"require_latest": True} if require_latest else {}
        return await self._service().check_target(selected, target_url, mode, **options)

    def _service(self):
        if self.preflight is None:
            from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService

            self.preflight = TelegramOpportunityPreflightService(restriction_memory=self.restrictions)
        return self.preflight

    async def community(self, product_id, handle, *, project_id=None):
        selected = self.project_id(product_id, project_id)
        if selected is None:
            return None
        return await self._service().check_community(selected, handle)

    async def require_target(self, product_id, play, opportunity, *, project_id=None):
        platform = getattr(play.platform, "value", play.platform)
        action_type = str(getattr(play.action_type, "value", play.action_type))
        mode = {
            "COMMENT": "CHANNEL_COMMENT",
            "REPLY": "GROUP_REPLY",
            "STANDALONE_POST": "STANDALONE_POST",
        }.get(action_type)
        if platform != "TELEGRAM" or mode is None:
            return
        selected = self.project_id(product_id, project_id)
        if selected is None:
            return
        metadata = opportunity.metadata or {}
        target = str(metadata.get("action_target_url") or getattr(opportunity, "url", None) or "")
        handle = str(metadata.get("handle") or "").strip().lstrip("@").casefold()
        target_handle = urlsplit(target).path.strip("/").split("/")[0].casefold()
        handle = handle or target_handle
        if mode in {"GROUP_REPLY", "STANDALONE_POST"} and (
            handle != target_handle
            or not group_target_allowed(self.store, product_id, handle, metadata.get("telegram_entity_id"))
        ):
            raise TelegramPublisherAccessError(
                "Telegram group needs a current suitability check before drafting."
            )
        access = await self._service().check_community(selected, handle)
        if access.status != "READY":
            raise TelegramPublisherAccessError(
                f"Telegram publisher access {access.status}: "
                f"{access.reason or 'review access before drafting'}"
            )
        options = {}
        if mode == "GROUP_REPLY" and metadata.get("contextual_group_reply"):
            latest = latest_group_message(metadata, str(opportunity.url)) or {}
            options["expected_group_message"] = metadata.get("telegram_entity_id"), latest.get("text")
        access = await self._service().check_target(selected, target, mode, require_latest=True, **options)
        expected_link = metadata.get("linked_discussion_id")
        if (mode == "CHANNEL_COMMENT" and expected_link and access.status == "READY"
                and access.linked_chat_id != expected_link):
            raise TelegramPublisherAccessError("Telegram publisher access changed linked discussion")
        if access.status != "READY":
            raise TelegramPublisherAccessError(
                f"Telegram publisher access {access.status}: "
                f"{access.reason or 'review access before drafting'}"
            )
