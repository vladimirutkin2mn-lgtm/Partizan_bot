"""Search priorities only. A missing format never grants permission to draft or publish."""

from __future__ import annotations

from datetime import UTC, datetime

from app.community_first_live_opportunities import RECHECK_INTERVAL
from app.customer_telegram_communities import SNAPSHOT_DISPLAY_WINDOW, telegram_handle, timestamp
from app.telegram_group_draft_history import group_is_reserved, pending_group_review_scopes
from app.telegram_participation_target import outdated_channel_post
from app.telegram_processed_targets import (
    processed_telegram_target_keys,
    telegram_target_keys,
    telegram_target_peer,
)
from app.telegram_public_post_links import canonical_public_post
from app.telegram_publication_language import TelegramTargetLanguageError, language_for_target
from app.telegram_search_requests import TelegramSearchRequests
from app.telegram_target_selection import TelegramTargetSelection

_ACTION = {"CHANNEL_COMMENT": "COMMENT", "GROUP_REPLY": "REPLY", "STANDALONE_POST": "STANDALONE_POST"}


def missing_surfaces(actions, channels: int, groups: int) -> tuple[str, ...]:
    """Keep a floor of one free target for each enabled type, within the shared goal."""
    gaps = []
    if "COMMENT" in actions and not channels:
        gaps.append("CHANNEL")
    if {"STANDALONE_POST", "REPLY"}.intersection(actions) and not groups:
        gaps.append("GROUP")
    return tuple(gaps)


def preferred_surface(gaps, last):
    """Start with a channel when both are missing, then alternate on successful reservations."""
    return next((kind for kind in gaps if kind != last), gaps[0] if gaps else None)


def previous_shortage(store, product_id, project_id, surface) -> bool:
    """Corroborate a registry estimate with a completed search for this active project."""
    if not project_id or surface not in {"CHANNEL", "GROUP"}:
        return False
    key = str(product_id)
    project = store.get("customer_acquisition_projects", str(project_id)) or {}
    mandate = store.get("growth_mandate", key) or {}
    run = store.get("autonomous_opportunity_refresh", key) or {}
    eligible = run.get("telegram_draftable_target_count")
    last_success = timestamp(run.get("last_success_at"))
    now = datetime.now(UTC)
    if (
        project.get("product_id") != key or project.get("id") != str(project_id)
        or (project.get("channel_publisher_modes") or {}).get("TELEGRAM") != "CLIENT_OWNED"
        or not TelegramSearchRequests(store).discovery_allowed(project_id, product_id, now=now)
        or surface not in missing_surfaces(mandate.get("allowed_actions") or [], 0, 0)
        or run.get("product_id") != key or run.get("status") != "REFRESHED"
        or not last_success or not now - RECHECK_INTERVAL < last_success <= now
        or run.get("telegram_preflight_project_id") != str(project_id) or type(eligible) is not int
    ):
        return False
    selection = TelegramTargetSelection.from_saved(run.get("telegram_target_selection"), eligible)
    if not selection:
        return False
    return (selection.draftable_channels if surface == "CHANNEL" else selection.draftable_groups) == 0


def target_language_allowed(metadata, languages) -> bool:
    """Use the writer's local language check on the exact post, reply or group conversation."""
    if not languages:
        return True
    action = _ACTION.get(str(metadata.get("action_target_mode")))
    text = None
    if action != "STANDALONE_POST":
        target = canonical_public_post(metadata.get("action_target_url"))
        context = metadata.get("recent_context")
        if target and isinstance(context, (list, tuple)):
            texts = [
                row.get("text") for row in context
                if isinstance(row, dict) and canonical_public_post(row.get("url")) == target
            ]
            if len(texts) == 1:
                text = texts[0]
    try:
        language_for_target(action, text, metadata, languages)
    except TelegramTargetLanguageError:
        return False
    return True


def registry_gaps(store, product_id, confirmed, languages, publisher) -> tuple[str, ...]:
    """Estimate availability before this round's preflight. Later rounds use its exact counts."""
    mandate = store.get("growth_mandate", str(product_id)) or {}
    actions = mandate.get("allowed_actions") or []
    enabled = missing_surfaces(actions, 0, 0)
    if not enabled or not confirmed:
        return enabled
    project = publisher.project_id(product_id)
    connection = store.get("customer_telegram_connection", str(project)) if project else None
    account = (connection or {}).get("telegram_user_id")
    identities = [
        row["id"] for row in store.list_namespace("distribution_identity", match={"platform": "TELEGRAM"})
        if row.get("id") and isinstance(row.get("profile_config"), dict)
        and row["profile_config"].get("customer_project_id") == str(project)
        and row["profile_config"].get("telegram_user_id") == account
    ] if account else []
    handled = (
        processed_telegram_target_keys(store, product_id, identity_id=identities[0]) if len(identities) == 1
        else processed_telegram_target_keys(store, product_id)
    )
    pending = pending_group_review_scopes(store, product_id)
    now = datetime.now(UTC)
    channels, groups = set(), set()
    for item in confirmed:
        meta = item.metadata
        peer = telegram_target_peer(meta)
        mode, url = meta.get("action_target_mode"), meta.get("action_target_url")
        handle = telegram_handle(url)
        action = _ACTION.get(str(mode))
        checked = timestamp(meta.get("source_checked_at"))
        if (
            not peer or not handle or action not in actions
            or handle != str(meta.get("handle") or "").casefold()
            or not checked or checked > now or now - checked > RECHECK_INTERVAL
            or (action != "STANDALONE_POST" and meta.get("action_target_specific") is not True)
            or handled.intersection(telegram_target_keys(mode, url, peer))
        ):
            continue
        access = {}
        if project:
            access = publisher.restrictions.latest_access(project, handle) or {}
            observed = timestamp(access.get("checked_at"))
            if (
                access.get("status") != "READY" or not observed or observed > now
                or now - observed > SNAPSHOT_DISPLAY_WINDOW or publisher.restrictions.get(project, handle)
            ):
                continue
        if action == "COMMENT":
            target = canonical_public_post(url)
            if (
                not target or item.kind != "CHANNEL" or outdated_channel_post(meta, target, now)
                or access.get("post_id") not in (None, int(target.rsplit("/", 1)[1]))
            ):
                continue
        elif item.kind != "GROUP" or group_is_reserved(pending, project, account, url, peer):
            continue
        if not target_language_allowed(meta, languages):
            continue
        (channels if action == "COMMENT" else groups).add(peer)
    return missing_surfaces(actions, len(channels), len(groups))
