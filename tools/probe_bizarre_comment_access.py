"""One bounded read-only check using the deployed publisher; no session export."""
from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from uuid import UUID

from telethon.errors import UserNotParticipantError
from telethon.tl.functions.channels import GetFullChannelRequest, GetParticipantRequest
from telethon.tl.functions.messages import GetDiscussionMessageRequest

from app.telegram_opportunity_preflight import TelegramOpportunityPreflightService

RELEASE = "256aeaea5222f3b9765eb37a88fb1229387b6ab6"
PROJECT = UUID("124cdd70-49b0-48b3-aee0-a037dda4bcd0")
TARGET = "https://t.me/bizarreclubmsk/8706"


def rights(entity):
    return {
        name: bool(getattr(entity, name, False))
        for name in ("view_messages", "send_messages", "send_plain")
    }


async def probe():
    report = {
        "checked_at": datetime.now(UTC).isoformat(),
        "release_sha": os.environ.get("PARTIZAN_RELEASE_SHA"),
        "target_url": TARGET,
        "messages_sent": 0,
        "joins": 0,
        "database_writes": 0,
        "llm_calls": 0,
    }
    if report["release_sha"] != RELEASE:
        report["status"] = "RELEASE_MISMATCH"
        return report

    class ReadOnlyClient:
        def __init__(self, inner):
            self.inner = inner
            self.inner.flood_sleep_threshold = 0

        async def connect(self):
            await self.inner.connect()

        async def disconnect(self):
            await self.inner.disconnect()

        async def is_user_authorized(self):
            authorized = await self.inner.is_user_authorized()
            report["publisher_authorized"] = authorized
            return authorized

        async def get_entity(self, peer):
            assert peer == "@bizarreclubmsk" or isinstance(peer, int)
            return await self.inner.get_entity(peer)

        async def get_messages(self, entity, *, ids):
            assert ids == 8706
            message = await self.inner.get_messages(entity, ids=ids)
            report["post_found"] = bool(message and message.id == ids)
            reply_info = getattr(message, "replies", None)
            report["post_comments_flag"] = bool(getattr(reply_info, "comments", False))
            report["post_reply_count"] = getattr(reply_info, "replies", None)
            try:
                discussion = await self.inner(GetDiscussionMessageRequest(entity, ids))
                report["discussion_thread_resolved"] = bool(getattr(discussion, "messages", None))
            except Exception as exc:
                report["discussion_thread_resolved"] = False
                report["discussion_thread_error"] = type(exc).__name__
            return message

        async def __call__(self, request):
            if not isinstance(request, (GetFullChannelRequest, GetParticipantRequest)):
                raise RuntimeError("READ_ONLY_REQUEST_ALLOWLIST")
            try:
                result = await self.inner(request)
            except UserNotParticipantError:
                report["discussion_membership"] = "NOT_MEMBER"
                raise
            if isinstance(request, GetFullChannelRequest):
                linked_id = getattr(result.full_chat, "linked_chat_id", None)
                linked = next((c for c in result.chats if c.id == linked_id), None)
                report["discussion"] = {
                    "linked_chat_id": linked_id,
                    "entity_present": linked is not None,
                    "megagroup": bool(getattr(linked, "megagroup", False)),
                    "min": bool(getattr(linked, "min", False)),
                    "left": bool(getattr(linked, "left", False)),
                    "join_to_send": bool(getattr(linked, "join_to_send", False)),
                    "default_banned_rights": rights(getattr(linked, "default_banned_rights", None)),
                    "account_banned_rights": rights(getattr(linked, "banned_rights", None)),
                }
            else:
                participant = getattr(result, "participant", None)
                report["discussion_membership"] = type(participant).__name__
                report["participant_banned_rights"] = rights(getattr(participant, "banned_rights", None))
            return result

    checker = TelegramOpportunityPreflightService(
        client_factory=lambda session: ReadOnlyClient(checker._default_client(session)),
    )
    try:
        result = await asyncio.wait_for(checker.check_comment_target(PROJECT, TARGET), timeout=60)
        report["preflight"] = result.public_dict()
        report["status"] = "READ_ONLY_PROBE_COMPLETE"
    except Exception as exc:
        report["status"] = "READ_ONLY_PROBE_FAILED"
        report["error_type"] = type(exc).__name__
    return report


if __name__ == "__main__":
    print(json.dumps(asyncio.run(probe()), ensure_ascii=False))
