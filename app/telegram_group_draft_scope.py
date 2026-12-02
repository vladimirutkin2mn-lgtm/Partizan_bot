"""Read retained evidence for drafting a group post that cannot be executed."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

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
from app.telegram_review_policy import telegram_review_policy


@dataclass(frozen=True)
class TelegramGroupDraftScope:
    project_id: UUID
    identity_id: UUID
    campaign_slot_id: UUID
    telegram_user_id: int
    target_url: str
    mandate_id: UUID
    mandate_version: int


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


def _group_target(store, product_id, play):
    if not (
        play.product_id == product_id
        and play.platform == "TELEGRAM"
        and play.opportunity_kind == "GROUP"
        and play.action_type == "STANDALONE_POST"
        and play.tactic_class == "COMMUNITY"
        and play.status == "BLOCKED"
        and play.identity_required
        and play.selected_identity_id is None
        and play.blockers == [DISTRIBUTION_IDENTITY_REQUIRED]
    ):
        return None
    try:
        generation = InMemoryDistributionPlayService(store).get(product_id)
        if generation.product_id != product_id or play not in generation.plays:
            return None
        row = current_group_draft_opportunity(store, product_id, play)
    except (KeyError, ValueError):
        return None
    target_url = _public_group(row.url)
    metadata = row.metadata
    capabilities = metadata.get("surface_capabilities")
    preflight = metadata.get("publisher_participation_preflight")
    if not (
        target_url
        and _public_group(metadata.get("action_target_url")) == target_url
        and metadata.get("action_target_mode") == "STANDALONE_POST"
        and metadata.get("native_research_status") == "VERIFIED"
        and isinstance(capabilities, dict)
        and capabilities.get("standalone_post") == "AVAILABLE"
        and isinstance(preflight, dict)
    ):
        return None
    registry = TelegramCommunityRegistry(store)
    groups = [
        row for row in registry.list_for_product(product_id) if _public_group(row.get("url")) == target_url
    ]
    if len(groups) != 1 or groups[0].get("kind") != "GROUP":
        return None
    group = registry.hydrate_metadata(groups[0])
    if group.get("audience_decision") != "CONFIRMED":
        return None
    return target_url, preflight


def _restricted_binding(store, product_id, project_id, user_id, now):
    active = [slot for slot in store.list_namespace("campaign_slot") if slot.get("status") == "ACTIVE"]
    bound = []
    for slot in active:
        if slot.get("product_id") != str(product_id) or slot.get("platform") != "TELEGRAM":
            continue
        identity_id = slot.get("distribution_identity_id")
        if not isinstance(identity_id, str):
            continue
        identity = store.get("distribution_identity", identity_id) or {}
        profile = identity.get("profile_config")
        if (
            identity.get("id") == identity_id
            and identity.get("status") == "ACTIVE"
            and identity.get("platform") == "TELEGRAM"
            and isinstance(profile, dict)
            and profile.get("publisher_mode") == "CLIENT_OWNED"
            and profile.get("customer_project_id") == str(project_id)
            and profile.get("telegram_user_id") == user_id
        ):
            bound.append((slot, identity))
    if len(bound) != 1:
        return None
    slot, identity = bound[0]
    slot_meta = slot.get("metadata") or {}
    if not isinstance(slot_meta, dict) or slot_meta.get("customer_project_id") not in (None, str(project_id)):
        return None
    if any(
        s.get("id") != slot.get("id") and s.get("distribution_identity_id") == identity["id"] for s in active
    ):
        return None
    if not _in_window(slot, now, "starts_at", "ends_at"):
        return None
    eligibility = identity.get("eligibility")
    if not isinstance(eligibility, dict):
        return None
    kinds, actions = eligibility.get("allowed_opportunity_kinds", []), eligibility.get("allowed_actions", [])
    if not isinstance(kinds, list) or not isinstance(actions, list):
        return None
    kinds = {str(kind).upper() for kind in kinds}
    actions = {str(action).upper() for action in actions}
    # An empty allowlist in DistributionIdentitySelector means unrestricted.
    if (kinds and "GROUP" not in kinds) or (actions and "STANDALONE_POST" not in actions):
        return identity["id"], slot.get("id")
    return None


def _in_window(record, now, start_key, end_key):
    start, end = timestamp(record.get(start_key)), timestamp(record.get(end_key))
    return (record.get(start_key) is None or start is not None and start <= now) and (
        record.get(end_key) is None or end is not None and now < end
    )


def _checked_for_connection(store, project_id, product_id, connection, target, preflight, now):
    handle = target.removeprefix("https://t.me/")
    live_id = CustomerLiveOpportunityService.canonical_opportunity_id("TELEGRAM", target)
    live = store.get("customer_live_opportunities", f"{project_id}:{live_id}")
    if live and (
        live.get("project_id") != str(project_id)
        or live.get("status") in {"DISMISSED", "STALE"}
        or not _in_window(live, now, "discovered_at", "expires_at")
    ):
        return False
    memory = TelegramCommunityRestrictionMemory(store)
    access = memory.latest_access(project_id, handle) or {}
    if not (
        preflight.get("status") == "READY"
        and preflight.get("action_target_mode") == "STANDALONE_POST"
        and str(preflight.get("handle") or "").casefold() == handle
        and preflight.get("post_id") is None
        and access.get("status") == "READY"
        and access.get("project_id") == str(project_id)
        and access.get("community_handle") == handle
        and memory.get(project_id, handle) is None
    ):
        return False
    # The retained target verdict has no account identifier. Bind it to a completed
    # search of this project, during one uninterrupted connection for that account.
    refresh = store.get("autonomous_opportunity_refresh", str(product_id)) or {}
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
) -> TelegramGroupDraftScope | None:
    """Return the exact customer account, target and mandate eligible for preparation only."""
    now = now or datetime.now(UTC)
    target = _group_target(store, product_id, play)
    if target is None:
        return None
    projects = [
        p
        for p in store.list_namespace("customer_acquisition_projects")
        if p.get("product_id") == str(product_id) and not p.get("deleted_at")
    ]
    if len(projects) != 1:
        return None
    project = projects[0]
    if not (
        (project.get("channel_preferences") or {}).get("TELEGRAM") == "AUTO"
        and (project.get("channel_publisher_modes") or {}).get("TELEGRAM") == "CLIENT_OWNED"
        and telegram_review_policy(project) == "REQUIRE_APPROVAL"
    ):
        return None
    mandate = store.get("growth_mandate", str(product_id)) or {}
    if not (
        mandate.get("product_id") == str(product_id)
        and mandate.get("status") == "ACTIVE"
        and mandate.get("autonomous_prepare") is True
        and "TELEGRAM" in (mandate.get("allowed_platforms") or [])
        and "STANDALONE_POST" in (mandate.get("allowed_actions") or [])
        and type(mandate.get("version")) is int
        and mandate["version"] > 0
        and _in_window(mandate, now, "effective_from", "effective_until")
    ):
        return None
    try:
        project_id, mandate_id = UUID(project["id"]), UUID(mandate["id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    connection = store.get("customer_telegram_connection", str(project_id)) or {}
    user_id = connection.get("telegram_user_id")
    if not (
        connection.get("project_id") == str(project_id)
        and connection.get("status") == "ACTIVE"
        and type(user_id) is int
        and user_id > 0
        and _checked_for_connection(store, project_id, product_id, connection, *target, now)
    ):
        return None
    binding = _restricted_binding(store, product_id, project_id, user_id, now)
    if not binding:
        return None
    try:
        identity_id, slot_id = (UUID(value) for value in binding)
    except (TypeError, ValueError, AttributeError):
        return None
    return TelegramGroupDraftScope(
        project_id, identity_id, slot_id, user_id, target[0], mandate_id, mandate["version"]
    )
