from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from random import Random

import pytest

from app.community_catalog import CommunityIdentity
from app.community_targets import (
    AccountIdentity,
    TargetCandidate,
    TargetEligibility,
    TargetKey,
    TargetSnapshot,
)
from app.profile_allocation_planner import ProfileSlot, plan_allocation
from app.project_growth_planner import MeasurementStatus, PlanningRequest, PlanningSnapshot

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)
PROJECT = "00000000-0000-0000-0000-000000000001"
A, B, C = (AccountIdentity(number) for number in (100, 200, 300))
CHANNEL = CommunityIdentity(123, "CHANNEL", "CHANNEL")
GROUP = CommunityIdentity(456, "GROUP", "CHAT")


def post(post_id, peer=CHANNEL):
    candidate = TargetCandidate(peer, "COMMENT", post_id)
    target = TargetKey(PROJECT, peer, "POST", post_id)
    return candidate, target


def row(account, pair, *, allowed=True, reasons=()):
    candidate, target = pair
    return TargetEligibility(account, candidate, target, allowed, reasons)


def slot(account, pairs, *, day=0, seconds=0):
    return ProfileSlot(account, NOW + timedelta(days=day, seconds=seconds), tuple(p[1].key for p in pairs))


def snapshot(rows):
    return TargetSnapshot(PROJECT, NOW, tuple(rows))


def price(*, per_day=1, project_limit=90, unique_targets=None):
    return PlanningSnapshot(
        available_profiles=0, actions_per_profile_day=per_day,
        unique_targets=unique_targets, project_limit=project_limit,
        fixed_cost_usd="0", price_per_action_usd="2", customers_per_action="0.2",
        measurement_status=MeasurementStatus.RELIABLE,
    )


def allocation(
    profiles, pairs, slots, *, limits=None, request=None, pricing=None, existing=(),
):
    return plan_allocation(
        request or PlanningRequest(1, "new_customer", budget_usd="120"),
        pricing or price(), evidence=snapshot(pairs), profiles=profiles, slots=slots,
        community_limits={CHANNEL.key: 200} if limits is None else limits,
        existing_profiles=existing,
    )


def test_handoff_budget_goal_three_profiles_marginal_and_no_duplicate_targets():
    targets = tuple(post(i) for i in range(1, 41))
    # First author has thirty different opportunities; adding either other
    # compatible author finds ten more, not forty more. Third adds none.
    rows = tuple(
        row(author, pair) for author in (A, B, C)
        for pair in targets[:30 if author == A else 40]
    )
    slots = tuple(
        slot(author, targets[:30 if author == A else 40], day=day)
        for author in (A, B, C) for day in range(30)
    )
    result = allocation(
        (C, A, B), rows, slots,
        request=PlanningRequest(30, "new_customer", budget_usd="120", target_customers=12),
        existing=(A,),
    )
    assert [item.max_capacity for item in result.options] == [0, 30, 40, 40]
    assert result.selected.profiles == (A, B)
    assert len(result.selected.schedule) == 40
    assert len({item.target_key for item in result.selected.schedule}) == 40
    assert result.quote.options[1].expected_customers == Decimal("6")
    assert result.quote.options[2].expected_customers == Decimal("8")
    assert result.quote.options[2].incremental_customers == Decimal("2")
    assert result.quote.options[2].incremental_spend_usd == Decimal("20")
    assert result.quote.options[2].incremental_cac_usd == Decimal("10")
    assert result.quote.options[3].incremental_customers == Decimal("0")
    assert result.quote.options[3].incremental_cac_usd is None
    assert result.quote.required_actions == 60
    assert result.quote.minimum_profiles == 2
    assert result.quote.selected.goal_gap == Decimal("4")
    assert result.quote.selected.unspent_usd == Decimal("40")
    assert result.execution_authorized is result.quote.execution_authorized is False
    assert result.summary()["execution_authorized"] is False
    assert PROJECT not in str(result.summary())
    assert "TELEGRAM:" not in str(result.summary())
    # Reordering caller inputs does not alter a schedule or its identity tie.
    repeated = allocation(
        (B, C, A), tuple(reversed(rows)), tuple(reversed(slots)),
        request=PlanningRequest(30, "new_customer", budget_usd="120", target_customers=12),
        existing=(A,),
    )
    assert repeated == result


def test_sparse_access_cannot_be_added_as_interchangeable_slots():
    p1, p2, p3 = post(1), post(2), post(3)
    rows = (row(A, p1), row(B, p2), row(B, p3))
    slots = (slot(A, (p1,)), slot(A, (p1,), seconds=1), slot(B, (p2, p3)))
    result = allocation((A, B), rows, slots, pricing=price(per_day=2))
    assert result.options[2].capacity == 2
    assert len(result.selected.schedule) == 2
    assert len({item.target_key for item in result.selected.schedule}) == 2


def test_budget_without_tracking_schedules_only_permitted_unique_work():
    targets = tuple(post(i) for i in range(1, 41))
    rows = tuple(row(author, pair) for author in (A, B, C) for pair in targets)
    slots = tuple(
        slot(author, targets, day=day)
        for author in (A, B, C) for day in range(30)
    )
    pricing = replace(price(), measurement_status=MeasurementStatus.DISCONNECTED, customers_per_action=None)
    request = PlanningRequest(30, None, budget_usd="120")
    result = allocation((A, B, C), rows, slots, request=request, pricing=pricing, existing=(C,))
    assert result.quote.status == "tracking_required"
    assert [len(option.schedule) for option in result.options] == [0, 30, 40, 40]
    assert result.selected.profiles == (A, C)
    assert len({item.target_key for item in result.selected.schedule}) == 40
    assert result.quote.selected.spend_usd == Decimal("80")
    assert result.quote.selected.unspent_usd == Decimal("40")
    assert result.quote.selected.expected_customers is None
    assert result.quote.selected.cac_usd is None
    assert result.summary()["schedule_is_hypothetical"] is True
    assert result.execution_authorized is result.quote.execution_authorized is False

    # The same snapshot with a hard CAC constraint has no feasible schedule.
    blocked = allocation(
        (A, B, C), rows, slots, pricing=pricing,
        request=replace(request, goal_event="BOT_START", max_cac_usd="100"),
    )
    assert blocked.selected is None
    assert not any(item.schedule for item in blocked.options)


def test_augmenting_assignment_frees_the_scarce_target():
    p1, p2 = post(1), post(2)
    rows = (row(A, p1), row(A, p2), row(B, p1))
    result = allocation((A, B), rows, (slot(A, (p1, p2)), slot(B, (p1,))))
    assert {(item.account, item.target.key) for item in result.selected.schedule} == {
        (A, p2[1].key), (B, p1[1].key),
    }


def test_project_and_community_quotas_are_shared_and_existing_profile_wins_economic_tie():
    p1, p2, p3 = post(1), post(2), post(3, CommunityIdentity(124, "CHANNEL", "CHANNEL"))
    rows = (row(A, p1), row(B, p1), row(B, p2), row(C, p3))
    slots = (slot(A, (p1,)), slot(B, (p1, p2)), slot(B, (p1, p2), seconds=1), slot(C, (p3,)))
    quotas = {CHANNEL.key: 1, p3[1].community.key: 5}
    result = allocation((A, B, C), rows, slots, pricing=price(per_day=2, project_limit=1), limits=quotas)
    assert [option.capacity for option in result.options] == [0, 1, 1, 1]
    result = allocation((A, B, C), rows, slots, pricing=price(per_day=2, project_limit=9), limits=quotas)
    assert result.options[3].capacity == 2
    assert sum(item.community_key == CHANNEL.key for item in result.selected.schedule) == 1
    # B can do more than A with relaxed quotas; A already assigned and can fill
    # the actual budget of one action, so don't consume another account.
    result = allocation(
        (A, B), rows[:3], slots[:3], pricing=price(per_day=2), existing=(A,),
        request=PlanningRequest(1, "customer", budget_usd="2"), limits={CHANNEL.key: 2},
    )
    assert result.selected.profiles == (A,)
    assert result.selected.capacity == 1 and result.selected.max_capacity == 2


@pytest.mark.parametrize("reason", [
    "account_restriction", "project_restriction", "platform_restriction", "unknown_restriction",
    "target_claimed", "target_processed", "target_outcome_unknown", "human_rejected", "alias_conflict",
])
def test_any_saved_restriction_blocks_same_canonical_target_across_all_profiles(reason):
    p1, p2 = post(1), post(2)
    result = allocation(
        (A, B, C), (row(A, p1, allowed=False, reasons=(reason,)), row(B, p1), row(C, p1), row(C, p2)),
        (slot(A, (p1,)), slot(B, (p1,)), slot(C, (p1, p2))),
    )
    assert result.options[-1].capacity == 1
    assert result.selected.profiles == (C,)
    assert result.selected.schedule[0].target == p2[1]
    assert dict(result.exclusions)["target_restricted_or_ambiguous"] == 2


def test_technical_unknown_does_not_manufacture_a_slot_or_a_ban():
    p1, p2 = post(1), post(2)
    result = allocation(
        (A, B), (row(A, p1, allowed=False, reasons=("write_unknown",)), row(B, p1)),
        (slot(A, (p1, p2)), slot(B, (p1, p2))),
    )
    assert result.selected.capacity == 1
    assert result.selected.profiles == (B,)
    assert dict(result.exclusions)["no_eligible_saved_path"] == 3


def test_alias_target_counts_once_and_linked_actual_peer_shares_quota():
    p1, p2 = post(1), post(2, CommunityIdentity(124, "CHANNEL", "CHANNEL"))
    d1, d2 = (TargetCandidate(GROUP, "DISCUSSION", id_) for id_ in (10, 20))
    # Two different canonical posts in two channels use the same actual group.
    # Reuse the distinction from P4 and never count the linked group twice.
    aliases = ((d1, p1[1]), (d2, p2[1]))
    rows = (row(A, aliases[0]), row(A, aliases[1]), row(B, p1), row(B, aliases[0]))
    slots = (slot(A, aliases), slot(A, aliases, seconds=1), slot(B, (p1,)))
    limits = {CHANNEL.key: 4, p2[1].community.key: 5, GROUP.key: 1}
    result = allocation((A, B), rows, slots, pricing=price(per_day=2), limits=limits)
    assert result.options[-1].capacity == 1
    # Without the group quota no comment through it is promoted.
    assert allocation(
        (A, B), rows, slots, pricing=price(per_day=2), limits={CHANNEL.key: 4, p2[1].community.key: 5},
    ).options[-1].capacity == 1
    # With independent sufficient quota, alias and original still count once.
    result = allocation((A, B), rows, slots, pricing=price(per_day=2), limits={**limits, GROUP.key: 6})
    assert result.options[-1].capacity == 2
    assert len({item.target_key for item in result.selected.schedule}) == 2


def test_missing_quota_and_unknown_price_do_not_create_ready_schedule():
    p1 = post(1)
    rows = (row(A, p1),)
    slots = (slot(A, (p1,)),)
    missing_community = allocation((A,), rows, slots, limits={})
    assert dict(missing_community.exclusions)["community_limit_unknown"] == 1
    assert missing_community.options[-1].capacity == 0
    missing_project = allocation((A,), rows, slots, pricing=price(project_limit=None))
    assert missing_project.quote.status == "capacity_required"
    assert missing_project.selected is None
    assert not missing_project.options[-1].schedule
    unknown_price = allocation((A,), rows, slots, pricing=replace(price(), price_per_action_usd=None))
    assert unknown_price.quote.status == "price_required"
    assert unknown_price.selected is None
    assert not unknown_price.options[-1].schedule


def test_day_buckets_anchor_snapshot_and_caps_count_remaining_slots():
    p1, p2, p3 = post(1), post(2), post(3)
    pairs = (p1, p2, p3)
    rows = tuple(row(A, pair) for pair in pairs)
    slots = (
        slot(A, pairs, seconds=3600),
        slot(A, pairs, seconds=23 * 3600),
        slot(A, pairs, day=1),
    )
    result = allocation((A,), rows, slots, request=PlanningRequest(2, "customer", budget_usd="12"))
    assert result.selected.capacity == 2
    assert len(result.selected.schedule) == 2
    assert {(item.at - NOW).days for item in result.selected.schedule} == {0, 1}
    result = allocation(
        (A,), rows, slots, request=PlanningRequest(2, "customer", budget_usd="12"),
        pricing=price(unique_targets=1),
    )
    assert result.selected.capacity == 1


def test_standalone_exact_window_is_not_extended_for_scheduling():
    begin, end = NOW, NOW + timedelta(minutes=2)
    theme_key = "a" * 64
    candidate = TargetCandidate(
        GROUP, "STANDALONE", theme_key=theme_key, window_start=begin, window_end=end, approved_theme=True,
    )
    target = TargetKey(PROJECT, GROUP, "STANDALONE", theme_key=theme_key, window_start=begin, window_end=end)
    pair = (candidate, target)
    result = allocation(
        (A,), (row(A, pair),), (slot(A, (pair,), seconds=120),), limits={GROUP.key: 3},
    )
    assert result.options[-1].capacity == 0
    assert dict(result.exclusions)["outside_theme_window"] == 1


def test_scope_and_slot_time_validation_fail_closed():
    p1 = post(1)
    rows = (row(A, p1),)
    duplicate = ProfileSlot(A, NOW.astimezone(timezone(timedelta(hours=4))), (p1[1].key,))
    with pytest.raises(ValueError, match="duplicate_profile_slot"):
        allocation((A,), rows, (slot(A, (p1,)), duplicate))
    with pytest.raises(ValueError, match="invalid_or_duplicate_profile_slot"):
        allocation((A,), rows, (slot(A, (p1,), day=1),))
    with pytest.raises(ValueError, match="snapshot_profile_scope_mismatch"):
        allocation((B,), rows, (slot(B, (p1,)),))
    with pytest.raises(ValueError, match="snapshot_project_scope_mismatch"):
        allocation((A,), (row(A, (p1[0], replace(p1[1], project_id="foreign"))),), (slot(A, (p1,)),))
    with pytest.raises(ValueError, match="invalid_allocation_scope"):
        allocation((A, A), rows, (slot(A, (p1,)),))
    with pytest.raises(ValueError, match="invalid_allocation_scope"):
        allocation((A,), rows, (slot(A, (p1,)),), limits={CHANNEL.key: True})


def test_flow_matches_bruteforce_for_small_random_unequal_access_and_quotas():
    rng = Random(37)
    peer2 = CommunityIdentity(124, "CHANNEL", "CHANNEL")
    pairs = (post(1), post(2), post(1, peer2), post(2, peer2))
    for _ in range(20):
        rows = []
        slots = []
        for account in (A, B, C):
            accepted = tuple(pair for pair in pairs if rng.choice((True, False)))
            rows.extend(row(account, pair) for pair in accepted)
            for second in range(2):
                available = tuple(pair for pair in accepted if rng.choice((True, False)))
                slots.append(slot(account, available, seconds=second))
        limits = {CHANNEL.key: rng.randrange(3), peer2.key: rng.randrange(3)}
        total_limit = rng.randrange(4)
        result = allocation((A, B, C), tuple(rows), tuple(slots), pricing=price(
            per_day=1, project_limit=total_limit,
        ), limits=limits)
        peers = {pair[1].key: pair[1].community.key for pair in pairs}

        def brute_force(pending, used, authors, total_limit=total_limit, peers=peers, limits=limits):
            if not pending or len(used) == total_limit:
                return len(used)
            first, *rest = pending
            best = brute_force(rest, used, authors)
            if first.account in authors:
                return best
            for key in first.target_keys:
                peer = peers[key]
                if key not in used and sum(peers[old] == peer for old in used) < limits[peer]:
                    best = max(best, brute_force(rest, used | {key}, authors | {first.account}))
            return best

        assert result.options[-1].max_capacity == brute_force(slots, set(), set())


def test_inconsistent_path_and_overlapping_theme_cannot_create_supply():
    p1 = post(1)
    with pytest.raises(ValueError, match="inconsistent_target_path"):
        allocation(
            (A,), (row(A, p1), row(A, p1, allowed=False, reasons=("read_unknown",))),
            (slot(A, (p1,)),),
        )
    variants = []
    for seconds in (0, 10):
        begin = NOW - timedelta(seconds=seconds)
        end = NOW + timedelta(minutes=1, seconds=seconds)
        candidate = TargetCandidate(
            GROUP, "STANDALONE", theme_key="a" * 64, window_start=begin, window_end=end, approved_theme=True,
        )
        target = TargetKey(
            PROJECT, GROUP, "STANDALONE", theme_key="a" * 64, window_start=begin, window_end=end,
        )
        variants.append((candidate, target))
    result = allocation(
        (A, B), (row(A, variants[0]), row(B, variants[1])),
        (slot(A, (variants[0],)), slot(B, (variants[1],))), limits={GROUP.key: 2},
    )
    assert not result.options[-1].capacity
    assert dict(result.exclusions)["target_restricted_or_ambiguous"] == 2
