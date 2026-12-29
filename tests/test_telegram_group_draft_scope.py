from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.customer_live_opportunities import CustomerLiveOpportunityService
from app.distribution_play_schemas import DistributionPlayView
from app.distribution_policy import DISTRIBUTION_IDENTITY_REQUIRED
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_restrictions import TelegramCommunityRestrictionMemory
from app.telegram_group_draft_scope import GroupReviewResolution, find_group_draft_scope, group_sender_binding

NOW = datetime(2026, 12, 2, 14, tzinfo=UTC)
START = NOW - timedelta(minutes=4)
CHECK = START + timedelta(seconds=2)
END = START + timedelta(seconds=8)
GROUP = "https://t.me/example_group"
OBSERVATION = {
    "member_count": 80, "surface_kind": "GROUP", "group_evidence_version": 1,
    "native_research_status": "VERIFIED", "source_checked_at": CHECK.isoformat(),
    "recent_context": [{"message_id": 10, "text": "The meeting is at our regular venue",
                        "published_at": (CHECK - timedelta(hours=1)).isoformat()}],
}


@pytest.fixture
def candidate():
    store = MemoryRuntimeStateStore()
    product, project, opportunity, icp, identity, slot = (uuid4() for _ in range(6))
    play = DistributionPlayView(
        id=uuid4(),
        product_id=product,
        icp_id=icp,
        opportunity_id=opportunity,
        platform="TELEGRAM",
        opportunity_kind="GROUP",
        opportunity_title="Example group",
        tactic_id="telegram_group_post",
        tactic_class="COMMUNITY",
        action_type="STANDALONE_POST",
        automation_level="APPROVAL_GATED",
        attribution_level="PROFILE",
        identity_required=True,
        status="BLOCKED",
        blockers=[DISTRIBUTION_IDENTITY_REQUIRED],
        hypothesis="Prepare a relevant post for the group",
        execution_steps=["Select group", "Prepare post"],
        success_metric="visits",
        estimated_cost_min=0,
        estimated_cost_max=0,
        effort_hours=1,
        time_to_signal_days=1,
        priority_score=20,
    )
    rows = {
        "customer_acquisition_projects": (
            project,
            {
                "id": str(project),
                "product_id": str(product),
                "channel_preferences": {"TELEGRAM": "AUTO"},
                "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
            },
        ),
        "growth_mandate": (
            product,
            {
                "id": str(uuid4()),
                "version": 2,
                "product_id": str(product),
                "status": "ACTIVE",
                "allowed_platforms": ["TELEGRAM"],
                "allowed_actions": ["STANDALONE_POST"],
                "autonomous_prepare": True,
            },
        ),
        "customer_telegram_connection": (
            project,
            {
                "project_id": str(project),
                "status": "ACTIVE",
                "telegram_user_id": 1234,
                "connected_at": (START - timedelta(days=3)).isoformat(),
            },
        ),
        "distribution_play_generation": (
            product,
            {
                "product_id": str(product),
                "play_count": 1,
                "ready_count": 0,
                "blocked_count": 1,
                "plays": [play.model_dump(mode="json")],
            },
        ),
        "audience_distribution_map": (
            product,
            {
                "product_id": str(product),
                "opportunities": [
                    {
                        "id": str(opportunity),
                        "icp_id": str(icp),
                        "platform": "TELEGRAM",
                        "kind": "GROUP",
                        "url": GROUP,
                        "canonical_key": "telegram:example_group:community",
                        "title": "Example group",
                        "metadata": {
                            **OBSERVATION,
                            "native_research_status": "VERIFIED",
                            "action_target_url": GROUP,
                            "action_target_mode": "STANDALONE_POST",
                            "surface_capabilities": {"standalone_post": "AVAILABLE"},
                            "publisher_participation_preflight": {
                                "status": "READY",
                                "action_target_mode": "STANDALONE_POST",
                                "handle": "example_group",
                                "checked_at": CHECK.isoformat(),
                            },
                        },
                    }
                ],
            },
        ),
        "telegram_community_registry": (
            "registry-row",
            {
                "product_id": str(product),
                "kind": "GROUP",
                "url": GROUP,
                "audience_fit": {"status": "CONFIRMED"},
                "metadata": {**OBSERVATION},
            },
        ),
        "autonomous_opportunity_refresh": (
            product,
            {
                "product_id": str(product),
                "status": "REFRESHED",
                "telegram_preflight_project_id": str(project),
                "attempted_at": START.isoformat(),
                "last_success_at": END.isoformat(),
                "next_attempt_at": (END + timedelta(hours=6)).isoformat(),
            },
        ),
        "campaign_slot": (
            slot,
            {
                "id": str(slot),
                "product_id": str(product),
                "status": "ACTIVE",
                "platform": "TELEGRAM",
                "distribution_identity_id": str(identity),
            },
        ),
        "distribution_identity": (
            identity,
            {
                "id": str(identity),
                "status": "ACTIVE",
                "platform": "TELEGRAM",
                "profile_config": {
                    "publisher_mode": "CLIENT_OWNED",
                    "customer_project_id": str(project),
                    "telegram_user_id": 1234,
                },
                "eligibility": {"allowed_opportunity_kinds": ["CHANNEL"], "allowed_actions": ["COMMENT"]},
            },
        ),
        "telegram_publisher_access": (
            f"{project}:example_group",
            {
                "project_id": str(project),
                "community_handle": "example_group", "group_message_free": True,
                "publisher_account_key": TelegramCommunityRestrictionMemory.account_key_from_user_id(1234),
                "checked_at": (START + timedelta(seconds=1)).isoformat(),
                "status": "READY",
            },
        ),
    }
    for namespace, (key, payload) in rows.items():
        store.put(namespace, str(key), payload)
    return store, product, project, play, rows


def test_scope_uses_retained_group_target_and_only_the_current_customer_account(candidate):
    store, product, project, play, rows = candidate
    scope = find_group_draft_scope(store, product, play, now=NOW)
    assert (scope.project_id, scope.target_url, scope.identity_id, scope.campaign_slot_id) == (
        project,
        GROUP,
        rows["distribution_identity"][0],
        rows["campaign_slot"][0],
    )
    assert scope.telegram_user_id == 1234 and scope.mandate_version == 2
    assert play.status == "BLOCKED" and play.selected_identity_id is None


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"status": "COMPLETED"}, "ASSIGNMENT_INACTIVE"),
        ({"ends_at": NOW.isoformat()}, "ASSIGNMENT_INACTIVE"),
        ({"starts_at": (NOW + timedelta(hours=1)).isoformat()}, "ASSIGNMENT_INACTIVE"),
        ({"product_id": str(uuid4())}, "ASSIGNMENT_MISSING"),
        ({"metadata": {"customer_project_id": str(uuid4())}}, "ASSIGNMENT_UNVERIFIED"),
        ({"id": "invalid-slot"}, "ASSIGNMENT_UNVERIFIED"),
    ],
)
def test_assignment_issues_take_precedence_over_a_comment_only_profile(candidate, changes, expected):
    store, product, project, play, rows = candidate
    key, slot = rows["campaign_slot"]
    store.put("campaign_slot", str(key), {**slot, **changes})
    assert group_sender_binding(store, product, project, 1234, NOW) == expected
    assert find_group_draft_scope(store, product, play, now=NOW) is None


def test_ambiguous_and_foreign_assignments_reveal_no_sender_privileges(candidate):
    store, product, project, play, rows = candidate
    extra = str(uuid4())
    slot = {**rows["campaign_slot"][1], "id": extra}
    store.put("campaign_slot", extra, slot)
    assert group_sender_binding(store, product, project, 1234, NOW) == "ASSIGNMENT_AMBIGUOUS"
    assert find_group_draft_scope(store, product, play, now=NOW) is None
    store.put("campaign_slot", extra, {**slot, "product_id": str(uuid4())})
    assert group_sender_binding(store, product, project, 1234, NOW) == "ASSIGNMENT_UNVERIFIED"
    assert group_sender_binding(store, product, uuid4(), 1234, NOW) == "ASSIGNMENT_MISSING"
    assert group_sender_binding(store, product, project, 4321, NOW) == "ASSIGNMENT_MISSING"


def test_group_format_and_sender_in_the_current_plan_are_separate(candidate):
    store, product, project, _, rows = candidate
    key, identity = rows["distribution_identity"]
    blocked = GroupReviewResolution("GROUP_IDENTITY_REQUIRED", planned_senders=frozenset({None}))
    mismatch = GroupReviewResolution("GROUP_IDENTITY_REQUIRED", planned_senders=frozenset({uuid4()}))
    store.put("distribution_identity", str(key), {**identity, "eligibility": {"allowed_actions": ["REPLY"]}})
    restricted = group_sender_binding(store, product, project, 1234, NOW)
    assert blocked.sender_reason(restricted) == "GROUP_FORMAT_NOT_ALLOWED"
    # Empty allowlists match the selector. Never infer a channel-only grant
    # from the historical rollout label when the current eligibility differs.
    store.put("distribution_identity", str(key), {
        **identity, "eligibility": {},
        "profile_config": {**identity["profile_config"], "rollout_scope": "CHANNEL_COMMENT_ONLY"},
    })
    current = group_sender_binding(store, product, project, 1234, NOW)
    assert blocked.sender_reason(current) == "PLAN_SENDER_MISSING"
    assert mismatch.sender_reason(current) == "PLAN_SENDER_MISMATCH"
    assert blocked.assignment is mismatch.assignment is None


@pytest.mark.parametrize(
    ("namespace", "path", "value"),
    [
        ("customer_acquisition_projects", "channel_preferences.TELEGRAM", "RESEARCH_ONLY"),
        ("customer_acquisition_projects", "telegram_review_policy", "AUTOMATIC"),
        ("growth_mandate", "status", "PAUSED"),
        ("growth_mandate", "autonomous_prepare", False),
        ("growth_mandate", "allowed_actions", ["COMMENT"]),
        ("distribution_identity", "profile_config.customer_project_id", str(uuid4())),
        ("distribution_identity", "profile_config.telegram_user_id", 4321),
        ("distribution_identity", "eligibility", {"allowed_actions": [], "allowed_opportunity_kinds": []}),
        ("campaign_slot", "metadata", {"customer_project_id": str(uuid4())}),
        ("campaign_slot", "ends_at", START.isoformat()),
        ("customer_telegram_connection", "connected_at", (CHECK + timedelta(seconds=1)).isoformat()),
        ("telegram_publisher_access", "publisher_account_key", "another-account"),
        ("telegram_publisher_access", "status", "NO_WRITE_ACCESS"),
        ("telegram_publisher_access", "group_message_free", None),
        ("autonomous_opportunity_refresh", "next_attempt_at", NOW.isoformat()),
        ("autonomous_opportunity_refresh", "telegram_preflight_project_id", str(uuid4())),
        ("telegram_community_registry", "audience_fit.status", "REJECTED"),
        (
            "audience_distribution_map",
            "opportunities.0.metadata.publisher_participation_preflight.status",
            "JOIN_REQUIRED",
        ),
        (
            "audience_distribution_map",
            "opportunities.0.metadata.publisher_participation_preflight.handle",
            "other_group",
        ),
        (
            "audience_distribution_map",
            "opportunities.0.metadata.publisher_participation_preflight.action_target_mode",
            "GROUP_REPLY",
        ),
        (
            "audience_distribution_map",
            "opportunities.0.metadata.publisher_participation_preflight.checked_at",
            (START - timedelta(days=1)).isoformat(),
        ),
        ("audience_distribution_map", "opportunities.0.metadata.action_target_url", GROUP + "/123"),
        ("distribution_play_generation", "plays.0.id", str(uuid4())),
    ],
)
def test_stale_foreign_or_ineligible_evidence_prevents_drafting(candidate, namespace, path, value):
    store, product, _, play, rows = candidate
    key, payload = rows[namespace]
    current = payload
    *parents, field = path.split(".")
    for segment in parents:
        current = current[int(segment)] if isinstance(current, list) else current[segment]
    current[field] = value
    store.put(namespace, str(key), payload)
    assert find_group_draft_scope(store, product, play, now=NOW) is None


def test_readable_permission_values_follow_the_execution_selectors_normalization(candidate):
    store, product, _, play, rows = candidate
    identity_id, row = rows["distribution_identity"]
    store.put(
        "distribution_identity",
        str(identity_id),
        {
            **row,
            "eligibility": {
                "allowed_actions": ["standalone_post"],
                "allowed_opportunity_kinds": ["group"],
            },
        },
    )
    assert find_group_draft_scope(store, product, play, now=NOW) is None


def test_scope_rejects_multiple_active_project_owners(candidate):
    store, product, _, play, rows = candidate
    project_id = str(uuid4())
    store.put(
        "customer_acquisition_projects",
        project_id,
        {**rows["customer_acquisition_projects"][1], "id": project_id},
    )
    assert find_group_draft_scope(store, product, play, now=NOW) is None


def test_scope_does_not_share_an_account_or_accept_an_extra_blocker(candidate):
    store, product, _, play, rows = candidate
    assert (
        find_group_draft_scope(
            store,
            product,
            play.model_copy(
                update={
                    "blockers": [DISTRIBUTION_IDENTITY_REQUIRED, "Additional blocker"],
                }
            ),
            now=NOW,
        )
        is None
    )
    foreign_slot = str(uuid4())
    store.put(
        "campaign_slot",
        foreign_slot,
        {**rows["campaign_slot"][1], "id": foreign_slot, "product_id": str(uuid4())},
    )
    assert find_group_draft_scope(store, product, play, now=NOW) is None


def test_dismissed_live_group_is_not_selected(candidate):
    store, product, project, play, _ = candidate
    live_id = CustomerLiveOpportunityService.canonical_opportunity_id("TELEGRAM", GROUP)
    store.put(
        "customer_live_opportunities",
        f"{project}:{live_id}",
        {"project_id": str(project), "status": "DISMISSED"},
    )
    assert find_group_draft_scope(store, product, play, now=NOW) is None
