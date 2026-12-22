"""Select the manual group's target before preflight and explain it after planning."""

from dataclasses import dataclass
from datetime import UTC, datetime

from app.customer_live_opportunities import (
    CUSTOMER_LIVE_OPPORTUNITY_NAMESPACE,
    CUSTOMER_PROJECT_NAMESPACE,
    CustomerLiveOpportunityService,
)
from app.customer_telegram_communities import telegram_handle, timestamp
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_group_draft_history import (
    group_destination,
    group_is_reserved,
    group_peer_key,
    group_review_decision,
    pending_group_review_scopes,
)
from app.telegram_group_draft_scope import find_group_draft_scope, ready_group_review_scope
from app.telegram_group_format import (
    GROUP_REPLY_WINDOW,
    choose_group_format_with_reason,
    latest_group_message,
    meaningful_group_message,
)
from app.telegram_group_suitability import group_suitability, retain_group_language
from app.telegram_opportunity_preflight import GroupMessageSnapshot
from app.telegram_publication_language import project_languages
from app.telegram_review_policy import telegram_review_policy
from app.telegram_search_surfaces import target_language_allowed


@dataclass(frozen=True, repr=False)
class MovedGroupTarget:
    original: dict
    message: GroupMessageSnapshot
    metadata: dict
    reason: str
    saved: dict
    context: dict


def _excluded(store, project_id, url, now):
    key = CustomerLiveOpportunityService.canonical_opportunity_id("TELEGRAM", url)
    live = store.get(CUSTOMER_LIVE_OPPORTUNITY_NAMESPACE, f"{project_id}:{key}")
    if not live:
        return False
    expires = timestamp(live.get("expires_at"))
    return (
        live.get("project_id") != str(project_id) or live.get("status") != "ACTIVE"
        or (expires is not None and expires <= now)
        or live.get("publishability") in {
            "NO_WRITE_ACCESS", "NO_DISCUSSION", "JOIN_REQUIRED", "JOIN_FAILED", "PRECHECK_FAILED",
        }
    )


def _manual_group_selection(store, project_id, mandate):
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) or {}
    return (
        getattr(mandate, "autonomous_prepare", False)
        and {"REPLY", "STANDALONE_POST"} <= set(mandate.allowed_actions)
        and (project.get("channel_preferences") or {}).get("TELEGRAM") == "AUTO"
        and (project.get("channel_publisher_modes") or {}).get("TELEGRAM") == "CLIENT_OWNED"
        and telegram_review_policy(project) == "REQUIRE_APPROVAL"
        and str(project.get("product_id")) == str(mandate.product_id)
    )


def choose_manual_group_targets(
    store, project_id, mandate, distribution, restrictions, *, failed, evidence, moved=None,
):
    """Do not broaden an automatic campaign or opt a project into a new action type."""
    if not _manual_group_selection(store, project_id, mandate):
        return distribution, {}
    now = datetime.now(UTC)
    replies = dict(failed)
    candidates = []
    for item in distribution.opportunities:
        meta = item.metadata or {}
        if item.platform != "TELEGRAM" or item.kind != "GROUP":
            continue
        url = str(item.url)
        handle = telegram_handle(url)
        if not handle:
            continue
        latest = latest_group_message(meta, url) or {}
        # Adaptive discovery can merge the exact old standalone template again.
        # Carry forward only the newer observations, never permissions or eligibility.
        peer = meta.get("telegram_entity_id")
        replacement = moved.get(peer) if moved and type(peer) is int else None
        if (
            replacement and latest == replacement.original
            and meta.get("action_target_mode") == "STANDALONE_POST"
            and (checked := timestamp(meta.get("source_checked_at")))
            and checked <= timestamp(replacement.context["source_checked_at"])
        ):
            meta = {**meta, **replacement.context}
            item = item.model_copy(update={"metadata": meta})
            latest = meta["recent_context"][0]
        if handle in failed:
            selected = {
                **meta, "action_target_mode": "GROUP_REPLY", "action_target_specific": True,
                "action_target_url": failed[handle],
                "surface_capabilities": {
                    **(meta.get("surface_capabilities") or {}), "publisher_permission_verified": False,
                },
            }
        elif meta.get("audience_decision") == "CONFIRMED" and meta.get("community_fit_pass") is True:
            selected, reason = choose_group_format_with_reason(meta, url, now=now)
            if meta.get("action_target_mode") == "STANDALONE_POST":
                number = None if reason in {"FORMAT_UNAVAILABLE", "NO_CONTEXT"} else latest.get("message_id")
                evidence[item.id] = (reason, number)
                # Select the same native message for ranking, reporting and writing.
                # An empty copy of this group in another segment must not win by order.
                if selected is meta and number:
                    score = (False, number, False, item.relevance_score or 0)
                    candidates.append((score, handle, item))
            if selected is meta and not (
                meta.get("action_target_mode") == "GROUP_REPLY" and meta.get("contextual_group_reply")
            ):
                continue
            if (
                restrictions.get(project_id, handle) or not selected.get("action_target_url")
                or _excluded(store, project_id, url, now)
                or _excluded(store, project_id, selected["action_target_url"], now)
            ):
                if meta.get("action_target_mode") == "STANDALONE_POST":
                    evidence[item.id] = ("EXCLUDED", None)
                continue
        else:
            continue
        selected = {**selected, "contextual_group_reply": True}
        if handle not in failed and latest and latest.get("url") == selected.get("action_target_url"):
            signals = selected.get("conversation_signals")
            if signals == ["QUESTION"] or signals == ["REQUEST"]:
                evidence[item.id] = ("REPLY_" + signals[0], latest["message_id"])
        score = (handle in failed, latest.get("message_id", 0), True, item.relevance_score or 0)
        candidates.append((score, handle, item.model_copy(update={"metadata": selected})))
    if not candidates:
        return distribution, replies

    # Keep all research segments in the saved map. Preflight and plan one target per chat,
    # even if another segment has only a standalone template or an older question.
    winners = {}
    peers = set()
    handles = set()
    for _, handle, item in sorted(candidates, key=lambda row: row[0], reverse=True):
        peer = group_peer_key(item.metadata.get("telegram_entity_id"))
        if handle in handles or peer in peers:
            continue
        winners[item.id] = item
        if item.metadata.get("action_target_mode") == "GROUP_REPLY":
            replies[handle] = item.metadata["action_target_url"]
        handles.add(handle)
        if peer:
            peers.add(peer)
    chosen = []
    for item in distribution.opportunities:
        if item.id in winners:
            chosen.append(winners[item.id])
        elif not (
            item.platform == "TELEGRAM" and item.kind == "GROUP"
            and (telegram_handle(str(item.url)) in handles
                 or group_peer_key(item.metadata.get("telegram_entity_id")) in peers)
        ):
            chosen.append(item)
    return distribution.model_copy(update={
        "opportunities": chosen, "opportunity_count": len(chosen),
    }), replies


def moved_group_target(
    store, project_id, mandate, item, restrictions, message, checked_at,
) -> MovedGroupTarget | None:
    """Reconsider only a newer native text, never a fallback after an access denial."""
    group = str(item.url).rstrip("/")
    handle = telegram_handle(group)
    old = latest_group_message(item.metadata, group)
    now = datetime.now(UTC)
    checked = timestamp(checked_at)
    if (
        not _manual_group_selection(store, project_id, mandate) or not checked or not old
        or not handle or item.kind != "GROUP" or item.metadata.get("telegram_entity_id") != message.peer
        or old["url"] != item.metadata.get("action_target_url") or old["message_id"] >= message.number
        or not message.published <= checked <= now or now - message.published >= GROUP_REPLY_WINDOW
        or restrictions.get(project_id, handle) or _excluded(store, project_id, group, now)
    ):
        return None
    row = {
        "url": f"{group}/{message.number}", "message_id": message.number,
        "text": message.text, "published_at": message.published.isoformat(),
    }
    if not meaningful_group_message(row) or _excluded(store, project_id, row["url"], now):
        return None
    registry = TelegramCommunityRegistry(store)
    records = [
        r for r in registry.list_for_product(mandate.product_id)
        if str(r.get("url") or "").casefold().rstrip("/") == group.casefold()
    ]
    if len(records) != 1 or records[0].get("kind") != "GROUP":
        return None
    saved = records[0]
    previous = registry.hydrate_metadata(saved)
    latest = latest_group_message(previous, group)
    languages = project_languages(store, mandate.product_id)
    if (
        previous.get("audience_decision") != "CONFIRMED" or previous.get("telegram_entity_id") != message.peer
        or group_suitability(previous, languages, now=now) != "ELIGIBLE"
        or not latest or latest["message_id"] != old["message_id"] or latest.get("text") != old.get("text")
        or timestamp(previous.get("source_checked_at")) > checked
    ):
        return None
    # Retain the native standalone template for subsequent searches. Only the selected opportunity
    # may switch to a reply. The new text doesn't renew older member-count or language evidence.
    context = {
        "recent_context": [row], "last_activity_at": row["published_at"],
        "source_checked_at": checked_at, "source_post_category": "OTHER", "conversation_signals": [],
        "group_size_checked_at": checked_at,
        "member_count": message.member_count,
    }
    if message.member_count is None:
        context["member_count"] = previous["member_count"]
        context["group_size_checked_at"] = previous.get(
            "group_size_checked_at", previous["source_checked_at"],
        )
    fresh = {**previous, **context}
    retain_group_language(previous, fresh, now=now)
    context["group_language_evidence"] = fresh.get("group_language_evidence")
    if group_suitability(fresh, languages, now=now) != "ELIGIBLE":
        return None
    selected, reason = choose_group_format_with_reason(fresh, group, now=now)
    if reason not in {"REPLY_QUESTION", "REPLY_REQUEST", "NO_CUE"} or not target_language_allowed(
        selected, languages,
    ):
        return None
    meta = {**item.metadata, **context, **selected, "contextual_group_reply": reason.startswith("REPLY_")}
    meta["surface_capabilities"] = {
        **selected["surface_capabilities"], "publisher_permission_verified": False,
    }
    for key in (
        "publisher_participation_preflight", "publisher_comment_preflight", "autonomous_join_recoverable",
    ):
        meta.pop(key, None)
    return MovedGroupTarget(old, message, meta, reason, saved, context)


def explain_group_drafts(store, product_id, generation, selection, refresh):
    """Annotate only verified review paths. These rows must not increase executable capacity."""
    if not selection:
        return
    rows = {
        (row.handle, row.mode): row for row in selection.targets
        if row.mode in {"GROUP_REPLY", "STANDALONE_POST"} and row.access == "READY"
        and row.reason in {"SENDER_UNAVAILABLE", "PENDING"} and row.handle
    }
    if not rows:
        return
    pending = pending_group_review_scopes(store, product_id)
    has_open_drafts = any(row.reason == "PENDING" for row in rows.values())
    for play in getattr(generation, "plays", ()):
        if play.platform != "TELEGRAM" or play.action_type not in {"REPLY", "STANDALONE_POST"}:
            continue
        mode = "GROUP_REPLY" if play.action_type == "REPLY" else "STANDALONE_POST"
        if play.status == "READY" and has_open_drafts:
            # A replaceable preview still occupies the conversation. Do not count
            # another target or label the sender ineligible.
            scope = ready_group_review_scope(store, product_id, play, refresh=refresh)
            if scope:
                row = rows.get((telegram_handle(scope.target_url), mode))
                if row and row.reason == "PENDING":
                    decision = group_review_decision(store, play, scope)
                    if decision in {"REPLACE", "RECENT", "UNCHANGED", "NO_FRESH_CONTEXT"}:
                        row.draft_reason = decision
            continue
        if play.status != "BLOCKED":
            continue
        scope = find_group_draft_scope(store, product_id, play, refresh=refresh)
        if not scope:
            continue
        target = group_destination(scope.target_url)
        row = rows.get((telegram_handle(target), mode))
        if not row or row.reason != "SENDER_UNAVAILABLE":
            continue
        row.draft_reason = group_review_decision(store, play, scope)
        if row.draft_reason in {"NEW", "REPLACE"}:
            row.reason = "GROUP_DRAFT_AVAILABLE"
        elif group_is_reserved(pending, scope.project_id, scope.telegram_user_id, target, scope.peer_id):
            row.reason = "GROUP_DRAFT_PENDING"
        else:
            row.reason = "PROCESSED"
