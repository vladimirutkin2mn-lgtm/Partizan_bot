"""Check retained evidence before drafting a group message or a reply for review."""

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID

from app.action_preparation_basis import content_fingerprint
from app.customer_live_opportunities import CustomerLiveOpportunityService
from app.customer_telegram_communities import public_telegram_url, timestamp
from app.distribution_play_schemas import DistributionPlayView
from app.distribution_play_service import InMemoryDistributionPlayService
from app.distribution_policy import DISTRIBUTION_IDENTITY_REQUIRED
from app.distribution_schemas import DistributionOpportunityView
from app.product_revisions import require_current_result
from app.runtime_store import RuntimeStateStore
from app.telegram_community_registry import TelegramCommunityRegistry
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_format import GROUP_REPLY_WINDOW, latest_group_message, meaningful_group_message
from app.telegram_group_suitability import group_suitability
from app.telegram_public_post_links import canonical_public_post
from app.telegram_review_policy import telegram_review_policy
from app.telegram_search_languages import search_languages


@dataclass(frozen=True)
class TelegramGroupDraftScope:
    project_id: UUID
    identity_id: UUID
    campaign_slot_id: UUID
    telegram_user_id: int
    target_url: str
    mandate_id: UUID
    mandate_version: int
    # A reply needs a checked message. For a standalone post the same evidence
    # is optional, but needed before an earlier preview can be superseded.
    peer_id: int | None = None
    reply_context_hash: str | None = None


GroupReviewBlocker = Literal[
    "WAITING_FOR_GROUP_ACCESS",
    "TELEGRAM_ACCOUNT_CHANGED",
    "TELEGRAM_ACCOUNT_REQUIRED",
    "TELEGRAM_ACCOUNT_UNVERIFIED",
    "GROUP_IDENTITY_REQUIRED",
    "GROUP_PLAN_REQUIRED",
    "GROUP_TARGET_UNVERIFIED",
    "GROUP_TARGET_CHANGED",
    "GROUP_DRAFT_OUTDATED",
]

GroupSenderReason = Literal[
    "CHANNEL_COMMENTS_ONLY",
    "GROUP_FORMAT_NOT_ALLOWED",
    "ASSIGNMENT_MISSING",
    "ASSIGNMENT_AMBIGUOUS",
    "ASSIGNMENT_INACTIVE",
    "ASSIGNMENT_UNVERIFIED",
    "PLAN_SENDER_MISMATCH",
    "PLAN_SENDER_MISSING",
]


@dataclass(frozen=True)
class GroupSenderBinding:
    identity_id: UUID
    slot_id: UUID
    format_blocker: GroupSenderReason | None


@dataclass(frozen=True)
class GroupReviewResolution:
    blocker: GroupReviewBlocker | None
    assignment: tuple[DistributionPlayView, TelegramGroupDraftScope] | None = None
    # Internal evidence for read-only diagnostics. Never select a sender from it.
    planned_senders: frozenset[UUID | None] = frozenset()

    def sender_reason(self, binding: GroupSenderBinding | GroupSenderReason) -> GroupSenderReason:
        if isinstance(binding, str):
            return binding
        if binding.format_blocker:
            return binding.format_blocker
        if self.planned_senders == {None}:
            return "PLAN_SENDER_MISSING"
        if len(self.planned_senders) == 1 and binding.identity_id not in self.planned_senders:
            return "PLAN_SENDER_MISMATCH"
        return "ASSIGNMENT_UNVERIFIED"


def _public_group(value: object) -> str | None:
    url = public_telegram_url(value)
    if not url or "?" in str(value) or "#" in str(value):
        return None
    handle = url.removeprefix("https://t.me/").lower()
    return f"https://t.me/{handle}" if "/" not in handle and handle[0].isalpha() else None


def current_group_draft_opportunity(
    store: RuntimeStateStore,
    product_id: UUID,
    play: DistributionPlayView,
) -> DistributionOpportunityView:
    """Resolve the play against the current product map instead of the opportunity archive."""
    mapping = store.get("audience_distribution_map", str(product_id)) or {}
    if mapping.get("product_id") != str(product_id):
        raise ValueError("Current Telegram group opportunity map is missing")
    require_current_result(store, product_id, mapping.get("product_revision_id"))
    rows = mapping.get("opportunities")
    if not isinstance(rows, list):
        raise ValueError("Current Telegram group opportunity map is unreadable")
    matches = [row for row in rows if isinstance(row, dict) and row.get("id") == str(play.opportunity_id)]
    if len(matches) != 1:
        raise ValueError("Telegram group opportunity is outside the current product map")
    target = DistributionOpportunityView.model_validate(matches[0])
    if target.icp_id != play.icp_id or target.platform != "TELEGRAM" or target.kind != "GROUP":
        raise ValueError("Current Telegram group opportunity does not match the play")
    return target


def _verified_message(metadata, group, group_url, now, *, reply=False):
    """Pin the exact latest native observation across the selection and completion of a draft."""
    latest = latest_group_message(metadata, group_url)
    saved = latest_group_message(group, group_url)
    if not latest or not saved or latest["message_id"] != saved["message_id"]:
        return None
    published = timestamp(latest.get("published_at"))
    preflight = metadata.get("publisher_participation_preflight")
    if not isinstance(preflight, dict):
        return None
    checked = timestamp(preflight.get("checked_at"))
    if (
        not published or timestamp(saved.get("published_at")) != published
        or not checked or not published <= checked <= now or now - published >= GROUP_REPLY_WINDOW
        or (reply and not (meaningful_group_message(latest) and meaningful_group_message(saved)))
    ):
        return None
    text = latest.get("text")
    if not isinstance(text, str) or not text.strip() or saved.get("text") != text:
        return None
    marker = f"{latest['message_id']}:{published.isoformat()}:{text}"
    return f"{group_url}/{latest['message_id']}", sha256(marker.encode()).hexdigest()


def _standalone_message_hash(store, product_id, metadata, group, group_url, now, refresh):
    verified = _verified_message(metadata, group, group_url, now)
    if not verified or metadata.get("registry_refresh_status") not in (None, "VERIFIED", "DEFERRED"):
        return None
    # A later adaptive pass may defer this group after the first pass inspected it.
    # Yesterday's saved native snapshot and today's access check cannot prove a change.
    if refresh is None:
        refresh = store.get("autonomous_opportunity_refresh", str(product_id)) or {}
    start, end = timestamp(refresh.get("attempted_at")), timestamp(refresh.get("last_success_at"))
    source = timestamp(metadata.get("source_checked_at"))
    if not start or not end or not source or not start <= source <= end <= now:
        return None
    return verified[1]


def _group_target(store, product_id, play, now, *, executable=False, refresh=None):
    reply = play.action_type == "REPLY"
    if not (
        play.product_id == product_id
        and play.platform == "TELEGRAM"
        and play.opportunity_kind == "GROUP"
        and (play.action_type == "STANDALONE_POST" or (reply and play.tactic_id == "telegram_group_reply"))
        and play.tactic_class == "COMMUNITY"
        and play.identity_required
    ):
        return None
    if executable:
        if play.status != "READY" or not play.selected_identity_id or play.blockers:
            return None
    elif (
        play.status != "BLOCKED"
        or play.selected_identity_id
        or play.blockers != [DISTRIBUTION_IDENTITY_REQUIRED]
    ):
        return None
    try:
        generation = InMemoryDistributionPlayService(store).get(product_id)
        if generation.product_id != product_id or play not in generation.plays:
            return None
        row = current_group_draft_opportunity(store, product_id, play)
    except (KeyError, ValueError):
        return None
    group_url = _public_group(row.url)
    metadata = row.metadata
    capabilities = metadata.get("surface_capabilities")
    preflight = metadata.get("publisher_participation_preflight")
    if not (
        group_url
        and metadata.get("action_target_mode") == ("GROUP_REPLY" if reply else "STANDALONE_POST")
        and metadata.get("native_research_status") == "VERIFIED"
        and isinstance(capabilities, dict)
        and capabilities.get("reply" if reply else "standalone_post") == "AVAILABLE"
        and isinstance(preflight, dict)
    ):
        return None
    registry = TelegramCommunityRegistry(store)
    groups = [
        row for row in registry.list_for_product(product_id) if _public_group(row.get("url")) == group_url
    ]
    if len(groups) != 1 or groups[0].get("kind") != "GROUP":
        return None
    group = registry.hydrate_metadata(groups[0])
    product = (store.get("product_intake", str(product_id)) or {}).get("product")
    if (group.get("audience_decision") != "CONFIRMED"
            or group_suitability(group, search_languages(product), now=now) != "ELIGIBLE"):
        return None
    # Older standalone records can lack a native ID on both sides. A reply
    # always requires positive native IDs on both records.
    peer, saved_peer = metadata.get("telegram_entity_id"), group.get("telegram_entity_id")
    if reply or peer is not None or saved_peer is not None:
        if type(peer) is not int or peer <= 0 or type(saved_peer) is not int or saved_peer != peer:
            return None
    if reply:
        if metadata.get("action_target_specific") is not True:
            return None
        target = _verified_message(metadata, group, group_url, now, reply=True)
        if not target or str(metadata.get("action_target_url") or "").casefold() != target[0]:
            return None
        return target[0], preflight, peer, target[1]
    if _public_group(metadata.get("action_target_url")) != group_url:
        return None
    marker = None
    if peer:
        marker = _standalone_message_hash(store, product_id, metadata, group, group_url, now, refresh)
    return group_url, preflight, peer, marker


def group_sender_binding(
    store, product_id, project_id, user_id, now, *, action_type="STANDALONE_POST",
) -> GroupSenderBinding | GroupSenderReason:
    """Inspect this project's connected sender without changing a slot or its permissions."""
    if type(user_id) is not int or user_id <= 0:
        return "ASSIGNMENT_UNVERIFIED"
    slots = store.list_namespace("campaign_slot")
    bound = []
    inactive = False
    for slot in slots:
        if slot.get("product_id") != str(product_id) or slot.get("platform") != "TELEGRAM":
            continue
        identity_id = slot.get("distribution_identity_id")
        if not isinstance(identity_id, str):
            continue
        identity = store.get("distribution_identity", identity_id) or {}
        profile = identity.get("profile_config")
        if (
            identity.get("id") == identity_id
            and identity.get("platform") == "TELEGRAM"
            and isinstance(profile, dict)
            and profile.get("publisher_mode") == "CLIENT_OWNED"
            and profile.get("customer_project_id") == str(project_id)
            and profile.get("telegram_user_id") == user_id
        ):
            if identity.get("status") == "ACTIVE" and slot.get("status") == "ACTIVE":
                bound.append((slot, identity))
            else:
                metadata = slot.get("metadata") or {}
                if isinstance(metadata, dict) and metadata.get("customer_project_id") in (
                    None, str(project_id),
                ):
                    inactive = True
    if not bound:
        return "ASSIGNMENT_INACTIVE" if inactive else "ASSIGNMENT_MISSING"
    if len(bound) != 1:
        return "ASSIGNMENT_AMBIGUOUS"
    slot, identity = bound[0]
    if type(identity["profile_config"]["telegram_user_id"]) is not int:
        return "ASSIGNMENT_UNVERIFIED"
    slot_meta = slot.get("metadata") or {}
    if not isinstance(slot_meta, dict) or slot_meta.get("customer_project_id") not in (None, str(project_id)):
        return "ASSIGNMENT_UNVERIFIED"
    if any(
        s.get("status") == "ACTIVE" and s.get("id") != slot.get("id")
        and s.get("distribution_identity_id") == identity["id"] for s in slots
    ):
        return "ASSIGNMENT_UNVERIFIED"
    if not _in_window(slot, now, "starts_at", "ends_at"):
        return "ASSIGNMENT_INACTIVE"
    try:
        identity_id, slot_id = UUID(identity["id"]), UUID(slot.get("id"))
    except (TypeError, ValueError, AttributeError):
        return "ASSIGNMENT_UNVERIFIED"
    if str(identity_id) != identity["id"]:
        return "ASSIGNMENT_UNVERIFIED"
    eligibility = identity.get("eligibility")
    if not isinstance(eligibility, dict):
        return "ASSIGNMENT_UNVERIFIED"
    kinds, actions = eligibility.get("allowed_opportunity_kinds", []), eligibility.get("allowed_actions", [])
    if not isinstance(kinds, list) or not isinstance(actions, list):
        return "ASSIGNMENT_UNVERIFIED"
    kinds = {str(kind).upper() for kind in kinds}
    actions = {str(action).upper() for action in actions}
    # An empty allowlist in DistributionIdentitySelector means unrestricted.
    required_kind = "CHANNEL" if action_type == "COMMENT" else "GROUP"
    can_post = (not kinds or required_kind in kinds) and (not actions or action_type in actions)
    restriction = None
    if not can_post:
        restriction = (
            "CHANNEL_COMMENTS_ONLY" if kinds == {"CHANNEL"} and actions == {"COMMENT"}
            else "GROUP_FORMAT_NOT_ALLOWED"
        )
    return GroupSenderBinding(identity_id, slot_id, restriction)


def _in_window(record, now, start_key, end_key):
    start, end = timestamp(record.get(start_key)), timestamp(record.get(end_key))
    return (record.get(start_key) is None or start is not None and start <= now) and (
        record.get(end_key) is None or end is not None and now < end
    )


def _checked_for_connection(
    store, project_id, product_id, connection, target, preflight, now, *, refresh=None, channel=False,
):
    handle, _, message = target.removeprefix("https://t.me/").partition("/")
    post_id = preflight.get("post_id")
    if message:
        if type(post_id) is not int or post_id != int(message):
            return False
    elif post_id is not None:
        return False
    # An exact message cannot re-open a community dismissed by the owner.
    for url in (target, target.rsplit("/", 1)[0]) if message else (target,):
        live_id = CustomerLiveOpportunityService.canonical_opportunity_id("TELEGRAM", url)
        live = store.get("customer_live_opportunities", f"{project_id}:{live_id}")
        if live and (
            live.get("project_id") != str(project_id)
            or live.get("status") in {"DISMISSED", "STALE"}
            or (message and live.get("status") != "ACTIVE")
            or not _in_window(live, now, "discovered_at", "expires_at")
        ):
            return False
    memory = TelegramCommunityRestrictionMemory(store)
    access = memory.latest_access(project_id, handle) or {}
    if not (
        preflight.get("status") == "READY"
        and preflight.get("action_target_mode") == (
            "CHANNEL_COMMENT" if channel and message
            else "GROUP_REPLY" if message else "STANDALONE_POST"
        )
        and str(preflight.get("handle") or "").casefold() == handle
        and access.get("status") == "READY"
        and (channel or access.get("group_message_free") is True)
        and (not channel or access.get("post_id") == post_id)
        and access.get("project_id") == str(project_id)
        and access.get("community_handle") == handle
        and memory.get(project_id, handle) is None
    ):
        return False
    # The retained target verdict has no account identifier. Bind it to a completed
    # search of this project, during one uninterrupted connection for that account.
    if refresh is None:
        refresh = store.get("autonomous_opportunity_refresh", str(product_id)) or {}
    elif refresh.get("product_id") != str(product_id):
        return False
    if refresh.get("status") != "REFRESHED" or refresh.get("telegram_preflight_project_id") != str(
        project_id
    ):
        return False
    connected = timestamp(connection.get("connected_at"))
    start, end = timestamp(refresh.get("attempted_at")), timestamp(refresh.get("last_success_at"))
    checked, latest = timestamp(preflight.get("checked_at")), timestamp(access.get("checked_at"))
    due = timestamp(refresh.get("next_attempt_at"))
    return (
        None not in (connected, start, end, checked, latest, due)
        and connected <= start <= checked <= end <= now < due
        and start <= latest <= now
    )


def find_group_draft_scope(
    store: RuntimeStateStore,
    product_id: UUID,
    play: DistributionPlayView,
    *,
    now: datetime | None = None,
    executable: bool = False,
    refresh: dict | None = None,
) -> TelegramGroupDraftScope | None:
    """Read the saved scope or project it for diagnostics before a refresh is persisted."""
    if executable and refresh is not None:
        return None
    result = _resolve_scope(
        store, product_id, play, now or datetime.now(UTC), executable=executable, refresh=refresh,
    )
    return result if isinstance(result, TelegramGroupDraftScope) else None


def ready_group_review_scope(store, product_id, play, *, refresh=None) -> TelegramGroupDraftScope | None:
    """A READY plan may replace a stale preview only through the same manual review path.

    During discovery the in-progress refresh is diagnostic only. Preparation
    and the final write must independently resolve the persisted evidence.
    """
    if (
        play.status != "READY" or play.platform != "TELEGRAM"
        or play.action_type not in {"REPLY", "STANDALONE_POST"}
    ):
        return None
    scope = _resolve_scope(store, product_id, play, datetime.now(UTC), executable=True, refresh=refresh)
    return None if isinstance(scope, str) else scope


def ready_group_replacement_scope(store, product_id, play, *, refresh=None) -> TelegramGroupDraftScope | None:
    from app.telegram_group_draft_history import group_review_decision

    scope = ready_group_review_scope(store, product_id, play, refresh=refresh)
    return scope if scope and group_review_decision(store, play, scope) == "REPLACE" else None


def ready_group_replacements(store, product_id, pending: set[UUID]) -> dict[UUID, UUID]:
    """Identify only the specific replacement play, never free a group for general execution."""
    if not pending:
        return {}
    try:
        generation = InMemoryDistributionPlayService(store).get(product_id)
    except (KeyError, ValueError):
        return {}
    matches = {}
    for play in generation.plays:
        if play.opportunity_id in pending and ready_group_replacement_scope(store, product_id, play):
            matches.setdefault(play.opportunity_id, []).append(play.id)
    return {key: ids[0] for key, ids in matches.items() if len(ids) == 1}


def _resolve_scope(
    store, product_id, play, now, *, executable, refresh=None,
) -> TelegramGroupDraftScope | GroupReviewBlocker:
    target = _group_target(store, product_id, play, now, executable=executable, refresh=refresh)
    if target is None:
        return "GROUP_PLAN_REQUIRED"
    target_url, preflight, peer, reply_context_hash = target
    projects = [
        p
        for p in store.list_namespace("customer_acquisition_projects")
        if p.get("product_id") == str(product_id) and not p.get("deleted_at")
    ]
    if len(projects) != 1:
        return "GROUP_PLAN_REQUIRED"
    project = projects[0]
    if not (
        (project.get("channel_preferences") or {}).get("TELEGRAM") == "AUTO"
        and (project.get("channel_publisher_modes") or {}).get("TELEGRAM") == "CLIENT_OWNED"
        and telegram_review_policy(project) == "REQUIRE_APPROVAL"
    ):
        return "GROUP_PLAN_REQUIRED"
    mandate = store.get("growth_mandate", str(product_id)) or {}
    if not (
        mandate.get("product_id") == str(product_id)
        and mandate.get("status") == "ACTIVE"
        and mandate.get("autonomous_prepare") is True
        and "TELEGRAM" in (mandate.get("allowed_platforms") or [])
        and play.action_type in (mandate.get("allowed_actions") or [])
        and type(mandate.get("version")) is int
        and mandate["version"] > 0
        and _in_window(mandate, now, "effective_from", "effective_until")
    ):
        return "GROUP_PLAN_REQUIRED"
    try:
        project_id, mandate_id = UUID(project["id"]), UUID(mandate["id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return "GROUP_PLAN_REQUIRED"
    connection = store.get("customer_telegram_connection", str(project_id)) or {}
    user_id = connection.get("telegram_user_id")
    if not (
        connection.get("project_id") == str(project_id)
        and connection.get("status") == "ACTIVE"
        and type(user_id) is int
        and user_id > 0
    ):
        return "TELEGRAM_ACCOUNT_REQUIRED"
    if not _checked_for_connection(
        store, project_id, product_id, connection, target_url, preflight, now, refresh=refresh,
    ):
        return "WAITING_FOR_GROUP_ACCESS"
    binding = group_sender_binding(store, product_id, project_id, user_id, now, action_type=play.action_type)
    if isinstance(binding, str) or (binding.format_blocker is None) != executable:
        return "GROUP_IDENTITY_REQUIRED"
    if executable and play.selected_identity_id != binding.identity_id:
        return "GROUP_IDENTITY_REQUIRED"
    return TelegramGroupDraftScope(
        project_id, binding.identity_id, binding.slot_id, user_id, target_url, mandate_id, mandate["version"],
        peer, reply_context_hash,
    )


def publishable_group_review(store, product_id, project_id, action):
    """Only a unique verified assignment can ever be used for execution."""
    return resolve_group_review(store, product_id, project_id, action).assignment


def _saved_reply_hash(store, action, post, basis):
    """Never infer the original question from a later search, even at the same message URL."""
    meta = action.operational_metadata
    text = action.content_payload.get("context_text")
    if (
        basis.get("action_id") != str(action.id)
        or basis.get("target_fingerprint") != content_fingerprint(action.target_url)
        or not isinstance(text, str) or not text.strip()
        or type(meta.get("telegram_group_message_id")) is not int
        or meta.get("telegram_group_message_id") != int(post.rsplit("/", 1)[1])
        or type(meta.get("telegram_draft_entity_id")) is not int
        or meta.get("telegram_target_entity_id") != meta.get("telegram_draft_entity_id")
    ):
        return None
    if "telegram_reply_context_hash" in meta:
        if meta.get("telegram_reply_text_sha256") == content_fingerprint(text.strip()):
            return meta["telegram_reply_context_hash"]
        return None
    # Older previews retained a case-folded text hash, insufficient to detect edits.
    # Require their original native snapshot, dated no later than preparation.
    prior = store.get("audience_distribution_opportunity", str(action.opportunity_id)) or {}
    native = prior.get("metadata")
    if not isinstance(native, dict) or prior.get("id") != str(action.opportunity_id):
        return None
    group = post.rsplit("/", 1)[0]
    checked, prepared = timestamp(native.get("source_checked_at")), timestamp(action.prepared_at)
    if (
        _public_group(prior.get("url")) != group or not checked or not prepared or checked > prepared
        or native.get("telegram_entity_id") != meta.get("telegram_draft_entity_id")
        or native.get("action_target_mode") != "GROUP_REPLY"
        or native.get("action_target_url") != post
    ):
        return None
    original = _verified_message(native, native, group, prepared, reply=True)
    if not original or original[0] != post:
        return None
    message = latest_group_message(native, group)
    if (
        message["text"].strip() != text.strip()
        or meta.get("telegram_group_message_hash") != content_fingerprint(" ".join(text.casefold().split()))
    ):
        return None
    return original[1]


def resolve_group_review(store, product_id, project_id, action) -> GroupReviewResolution:
    """Match saved text to the same Telegram peer and account in the active, fresh plan."""
    meta = action.operational_metadata
    bound = bool(meta.get("telegram_group_review_previous_play"))
    reply = action.action_type == "REPLY"
    if (
        action.status not in {"PREPARED", "APPROVED"}
        or action.action_type not in {"STANDALONE_POST", "REPLY"}
        or meta.get("telegram_group_review_archived") or meta.get("customer_skipped_target")
        or (not bound and action.status != "PREPARED")
        or (bound and meta.get("telegram_group_review_only"))
        or action.platform != "TELEGRAM"
        or not (bound or meta.get("telegram_group_review_only") is True)
        or meta.get("customer_project_id") != str(project_id)
    ):
        return GroupReviewResolution("GROUP_PLAN_REQUIRED")
    if not meta.get("telegram_draft_account_id"):
        return GroupReviewResolution("TELEGRAM_ACCOUNT_UNVERIFIED")
    target_url = _public_group(action.target_url)
    if reply:
        post = canonical_public_post(action.target_url)
        if not post or str(action.target_url).casefold() != post or not meta.get("telegram_draft_entity_id"):
            return GroupReviewResolution("GROUP_TARGET_UNVERIFIED")
        target_url = post.rsplit("/", 1)[0]
    original_entity = meta.get("telegram_draft_entity_id")
    if original_entity is None:
        # Legacy drafts can establish the original peer via their archived opportunity.
        prior = store.get("audience_distribution_opportunity", str(action.opportunity_id)) or {}
        if _public_group(prior.get("url")) != target_url:
            return GroupReviewResolution("GROUP_TARGET_UNVERIFIED")
        prior_meta = prior.get("metadata") or {}
        checked = timestamp(prior_meta.get("source_checked_at"))
        prepared = timestamp(action.prepared_at)
        if not checked or not prepared or checked > prepared:
            return GroupReviewResolution("GROUP_TARGET_UNVERIFIED")
        original_entity = prior_meta.get("telegram_entity_id")
    if not target_url or not str(original_entity).isdecimal() or int(original_entity) <= 0:
        return GroupReviewResolution("GROUP_TARGET_UNVERIFIED")
    basis = store.get("distribution_action_basis", str(action.id)) or {}
    if basis.get("product_id") != str(product_id) or not basis.get("product_revision_id"):
        return GroupReviewResolution("GROUP_PLAN_REQUIRED")
    if reply:
        original_hash = _saved_reply_hash(store, action, post, basis)
        if not original_hash:
            return GroupReviewResolution("GROUP_TARGET_UNVERIFIED")
    try:
        require_current_result(store, product_id, basis["product_revision_id"])
    except (KeyError, ValueError):
        return GroupReviewResolution("GROUP_DRAFT_OUTDATED")
    try:
        generation = InMemoryDistributionPlayService(store).get(product_id)
    except (KeyError, ValueError):
        return GroupReviewResolution("GROUP_PLAN_REQUIRED")
    mapping = store.get("audience_distribution_map", str(product_id)) or {}
    candidates = [
        row for row in mapping.get("opportunities") or []
        if isinstance(row, dict) and _public_group(row.get("url")) == target_url
    ]
    if not candidates:
        return GroupReviewResolution("GROUP_PLAN_REQUIRED")
    # A handle alone is not proof that the original group still owns it.
    peers = {str((row.get("metadata") or {}).get("telegram_entity_id")) for row in candidates}
    if peers != {str(original_entity)}:
        sole_peer = next(iter(peers)) if len(peers) == 1 else ""
        if sole_peer.isdecimal() and int(sole_peer) > 0:
            return GroupReviewResolution("GROUP_TARGET_CHANGED")
        return GroupReviewResolution("GROUP_TARGET_UNVERIFIED")
    target_ids = {row.get("id") for row in candidates}
    matches = []
    reasons: set[GroupReviewBlocker] = set()
    planned_senders = set()
    for play in generation.plays:
        if (
            str(play.opportunity_id) not in target_ids
            or play.action_type != action.action_type or play.platform != "TELEGRAM"
        ):
            continue
        ready = play.status == "READY"
        if not ready and not reply:
            if play.status == "BLOCKED" and play.blockers == [DISTRIBUTION_IDENTITY_REQUIRED]:
                reasons.add("GROUP_IDENTITY_REQUIRED")
                planned_senders.add(play.selected_identity_id)
            continue
        scope = _resolve_scope(store, product_id, play, datetime.now(UTC), executable=ready)
        if isinstance(scope, str):
            reasons.add(scope)
            if scope == "GROUP_IDENTITY_REQUIRED":
                planned_senders.add(play.selected_identity_id)
            continue
        if scope.project_id != project_id or scope.target_url != (post if reply else target_url) or (
            reply and scope.reply_context_hash != original_hash
        ):
            reasons.add("GROUP_TARGET_CHANGED")
            continue
        if str(scope.telegram_user_id) != str(meta.get("telegram_draft_account_id")):
            reasons.add("TELEGRAM_ACCOUNT_CHANGED")
            continue
        if not ready:
            reasons.add("GROUP_IDENTITY_REQUIRED")
            planned_senders.add(None)
            continue
        if (
            meta.get("telegram_group_original_identity") not in (None, str(scope.identity_id))
            or meta.get("telegram_group_original_slot") not in (None, str(scope.campaign_slot_id))
        ):
            reasons.add("GROUP_IDENTITY_REQUIRED")
            continue
        if bound and (
            meta.get("distribution_play_id") != str(play.id)
            or scope.identity_id != action.distribution_identity_id
            or scope.campaign_slot_id != action.campaign_slot_id
            or play.opportunity_id != action.opportunity_id
        ):
            continue
        try:
            opportunity = current_group_draft_opportunity(store, product_id, play)
        except (KeyError, ValueError):
            return GroupReviewResolution("GROUP_PLAN_REQUIRED")
        if str(opportunity.metadata.get("telegram_entity_id")) == str(original_entity):
            matches.append((play, scope))
    if len(matches) == 1:
        return GroupReviewResolution(None, matches[0])
    if not matches and len(reasons) == 1:
        return GroupReviewResolution(reasons.pop(), planned_senders=frozenset(planned_senders))
    return GroupReviewResolution("GROUP_PLAN_REQUIRED")
