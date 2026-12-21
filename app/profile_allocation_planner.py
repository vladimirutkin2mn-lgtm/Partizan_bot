"""P5 hypothetical schedule from one captured, scope-bound eligibility snapshot.

Only supplied compatible slots and saved target identities participate. Per-day
profile capacity, period project/community caps and target uniqueness are hard
constraints. This pure preview neither assigns a profile nor authorizes work.
Actual freshness, rights and financial approvals must be rechecked separately.
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from heapq import heappop, heappush
from itertools import combinations

from app.community_targets import AccountIdentity, TargetCandidate, TargetKey, TargetSnapshot
from app.project_growth_planner import PlanningRequest, PlanningSnapshot, PlanQuote, plan

_MAX_PROFILES = 3
_MAX_TARGETS = 200
_MAX_SLOTS = 4096
_MAX_EDGES = 100_000

# A target with a durable restriction in this captured pool is not work that
# another author in this preview can "recover". Technical access is per profile,
# but a restriction or project/identity ambiguity is kept separate from it.
_BLOCKS_ALL = frozenset({
    "account_restriction", "platform_restriction", "project_restriction", "unknown_restriction",
    "restriction_review_required", "human_rejected", "target_processed", "target_claimed",
    "target_outcome_unknown", "alias_conflict", "theme_window_overlap", "theme_unapproved",
    "theme_window_inactive", "NO_REUSABLE_FACTS", "FILTER_MISMATCH", "FIT_UNKNOWN", "FIT_REJECTED",
})


def _time(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("aware_slot_time_required")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ProfileSlot:
    """One hypothetical permitted slot, not a claimed action or a future entitlement.

    The caller constructs the explicit set of compatible *canonical* keys from
    trusted captured evidence and the applicable strategy/calendar limits.
    """

    account: AccountIdentity
    at: datetime
    target_keys: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.account, AccountIdentity) or not isinstance(self.target_keys, tuple):
            raise ValueError("invalid_profile_slot")
        if len(self.target_keys) > _MAX_TARGETS or any(
            not isinstance(key, str) or not key for key in self.target_keys
        ):
            raise ValueError("invalid_profile_slot")
        object.__setattr__(self, "at", _time(self.at))
        object.__setattr__(self, "target_keys", tuple(sorted(set(self.target_keys))))


@dataclass(frozen=True, slots=True)
class ScheduledTarget:
    account: AccountIdentity
    at: datetime
    target: TargetKey
    candidate: TargetCandidate

    @property
    def target_key(self) -> str:
        return self.target.key

    @property
    def community_key(self) -> str:
        return self.target.community.key


@dataclass(frozen=True, slots=True)
class AllocationOption:
    profiles: tuple[AccountIdentity, ...]
    capacity: int
    max_capacity: int
    planned_actions: int | None
    schedule: tuple[ScheduledTarget, ...]


@dataclass(frozen=True, slots=True)
class AllocationPlan:
    quote: PlanQuote
    options: tuple[AllocationOption, ...]
    exclusions: tuple[tuple[str, int], ...]
    execution_authorized: bool = False
    matched_capacities: tuple[int, ...] | None = None

    @property
    def selected(self) -> AllocationOption | None:
        return self.options[self.quote.selected.profiles] if self.quote.selected is not None else None

    def summary(self) -> dict:
        """Aggregate counts/price only; internal account and target IDs stay out."""

        def decimal(value):
            return None if value is None else str(value)

        selected = self.selected
        return {
            "execution_authorized": False,
            "schedule_is_hypothetical": True,
            "quota_policy": "shared_linked_peers_conservative_min",
            "status": self.quote.status,
            "reasons": list(self.quote.reasons),
            "selected_profiles": None if selected is None else len(selected.profiles),
            "required_actions": self.quote.required_actions,
            "minimum_profiles": self.quote.minimum_profiles,
            "required_budget_usd": decimal(self.quote.required_budget_usd),
            "exclusions": dict(self.exclusions),
            "options": [
                {
                    "profiles": len(allocation.profiles),
                    "capacity": allocation.capacity,
                    "max_capacity": allocation.max_capacity,
                    "planned_actions": allocation.planned_actions,
                    "scheduled_actions": len(allocation.schedule),
                    "expected_customers": decimal(option.expected_customers),
                    "spend_usd": decimal(option.spend_usd),
                    "incremental_customers": decimal(option.incremental_customers),
                    "incremental_spend_usd": decimal(option.incremental_spend_usd),
                    "incremental_cac_usd": decimal(option.incremental_cac_usd),
                    "goal_gap": decimal(option.goal_gap),
                    "unspent_usd": decimal(option.unspent_usd),
                    "feasible": option.feasible,
                    "reasons": list(option.reasons),
                }
                for allocation, option in zip(self.options, self.quote.options, strict=True)
            ],
        }


@dataclass(slots=True)
class _Edge:
    head: int
    inverse: int
    remaining: int
    cost: int


class _Flow:
    """Small deterministic integral flow. Reverse edges allow reassignment."""

    def __init__(self) -> None:
        self.edges: list[list[_Edge]] = []

    def node(self) -> int:
        self.edges.append([])
        return len(self.edges) - 1

    def edge(self, a: int, b: int, capacity: int, cost: int = 0) -> _Edge:
        edge = _Edge(b, len(self.edges[b]), capacity, cost)
        self.edges[b].append(_Edge(a, len(self.edges[a]), 0, -cost))
        self.edges[a].append(edge)
        return edge

    def _augment(self, parents: dict[int, tuple[int, int]], source: int, sink: int, limit: int) -> int:
        if sink not in parents:
            return 0
        at = sink
        while at != source:
            previous, index = parents[at]
            limit = min(limit, self.edges[previous][index].remaining)
            at = previous
        at = sink
        while at != source:
            previous, index = parents[at]
            edge = self.edges[previous][index]
            edge.remaining -= limit
            self.edges[at][edge.inverse].remaining += limit
            at = previous
        return limit

    def maximum(self, source: int, sink: int, limit: int) -> int:
        total = 0
        while total < limit:
            queue = deque([source])
            visited = {source}
            parents = {}
            while queue and sink not in visited:
                current = queue.popleft()
                for index, edge in enumerate(self.edges[current]):
                    if edge.remaining and edge.head not in visited:
                        visited.add(edge.head)
                        parents[edge.head] = (current, index)
                        queue.append(edge.head)
            added = self._augment(parents, source, sink, limit - total)
            if not added:
                break
            total += added
        return total

    def prioritized(self, source: int, sink: int, limit: int) -> int:
        # Successive shortest augmenting paths with potentials. Match maximum
        # requested count first; among equal counts favor scarcer target
        # ranks. Ties are deterministic by node/edge insertion order.
        potential = [0] * len(self.edges)
        total = 0
        while total < limit:
            distance = {source: 0}
            parents = {}
            heap = [(0, source)]
            while heap:
                cost, current = heappop(heap)
                if distance[current] != cost:
                    continue
                for index, edge in enumerate(self.edges[current]):
                    if not edge.remaining:
                        continue
                    next_cost = cost + edge.cost + potential[current] - potential[edge.head]
                    if edge.head not in distance or next_cost < distance[edge.head]:
                        distance[edge.head] = next_cost
                        parents[edge.head] = (current, index)
                        heappush(heap, (next_cost, edge.head))
            added = self._augment(parents, source, sink, limit - total)
            if not added:
                break
            for node, cost in distance.items():
                potential[node] += cost
            total += added
        return total


@dataclass(frozen=True, slots=True)
class _Compatible:
    slot: ProfileSlot
    target: TargetKey
    candidate: TargetCandidate
    day: int


def _quota_groups(
    eligible: tuple[_Compatible, ...], community_limits: dict[str, int],
) -> tuple[dict[str, str], dict[str, int]]:
    """Use shared minimum across linked posting peers, never duplicate their quota.

    This conservative approximation avoids double consumption when the actual
    discussion peer differs from the canonical channel. A route through a
    linked group is not evidence of independent posting capacity.
    """
    adjacency = defaultdict(set)
    for link in eligible:
        canonical = link.target.community.key
        actual = link.candidate.community.key
        adjacency[canonical].add(actual)
        adjacency[actual].add(canonical)
    groups = {}
    limits = {}
    for peer in sorted(adjacency):
        if peer in groups:
            continue
        pending = [peer]
        component = {peer}
        while pending:
            current = pending.pop()
            for neighbor in adjacency[current] - component:
                component.add(neighbor)
                pending.append(neighbor)
        group = min(component)
        limits[group] = min(community_limits[member] for member in component)
        for member in component:
            groups[member] = group
    return groups, limits


def _portfolio_flow(
    profiles: tuple[AccountIdentity, ...],
    eligible: tuple[_Compatible, ...],
    *,
    period_limit: int,
    actions_per_profile_day: int,
    quota_groups: dict[str, str],
    quota_limits: dict[str, int],
    requested: int | None = None,
) -> tuple[int, tuple[ScheduledTarget, ...]]:
    count = period_limit if requested is None else min(requested, period_limit)
    if not profiles or not count or not actions_per_profile_day:
        return 0, ()
    compatible = [link for link in eligible if link.slot.account in profiles]
    if not compatible:
        return 0, ()

    target_links = defaultdict(list)
    slot_links = defaultdict(list)
    for link in compatible:
        target_links[link.target.key].append(link)
        slot_links[link.slot].append(link)
    # Less choice is scheduled first among equal-volume solutions. Compute
    # ranks from the whole candidate subset, not individual account greed.
    ordering = sorted(target_links, key=lambda key: (
        len({link.slot.account for link in target_links[key]}), len(target_links[key]), key,
    ))
    graph = _Flow()
    source = graph.node()
    sink = graph.node()
    community_nodes = {}
    target_nodes = {}
    slot_nodes = {}
    day_nodes = {}
    for rank, key in enumerate(ordering):
        community = quota_groups[target_links[key][0].target.community.key]
        if community not in community_nodes:
            community_nodes[community] = graph.node()
            graph.edge(source, community_nodes[community], min(quota_limits[community], count))
        target_nodes[key] = graph.node()
        graph.edge(community_nodes[community], target_nodes[key], 1, rank)
    for slot in sorted(slot_links, key=lambda value: (value.at, value.account.key)):
        day = slot_links[slot][0].day
        day_key = (slot.account, day)
        if day_key not in day_nodes:
            day_nodes[day_key] = graph.node()
            graph.edge(day_nodes[day_key], sink, min(actions_per_profile_day, count))
        slot_nodes[slot] = graph.node()
        graph.edge(slot_nodes[slot], day_nodes[day_key], 1)
    edges = []
    for key in ordering:
        for link in sorted(target_links[key], key=lambda link: (link.slot.at, link.slot.account.key)):
            edge = graph.edge(target_nodes[key], slot_nodes[link.slot], 1)
            edges.append((link, edge))
    if requested is None:
        return graph.maximum(source, sink, count), ()
    volume = graph.prioritized(source, sink, count)
    schedule = tuple(sorted(
        (
            ScheduledTarget(link.slot.account, link.slot.at, link.target, link.candidate)
            for link, edge in edges if not edge.remaining
        ),
        key=lambda row: (row.at, row.account.key, row.target.key),
    ))
    assert len(schedule) == volume
    return volume, schedule


def _compatible_edges(
    request: PlanningRequest,
    evidence: TargetSnapshot,
    profiles: tuple[AccountIdentity, ...],
    slots: tuple[ProfileSlot, ...],
    community_limits: dict[str, int],
) -> tuple[tuple[_Compatible, ...], tuple[tuple[str, int], ...]]:
    as_of = _time(evidence.as_of)
    end = as_of + timedelta(days=request.days)
    blocked = set()
    targets = {}
    paths = defaultdict(set)
    observations = {}
    for evaluation in evidence.evaluations:
        if evaluation.account not in profiles:
            raise ValueError("snapshot_profile_scope_mismatch")
        observation_key = (evaluation.account, evaluation.candidate.key)
        previous_observation = observations.setdefault(observation_key, evaluation)
        if previous_observation != evaluation:
            raise ValueError("inconsistent_target_path")
        target = evaluation.target
        if target is None:
            continue
        if target.project_id != evidence.project_id:
            raise ValueError("snapshot_project_scope_mismatch")
        previous = targets.setdefault(target.key, target)
        if previous != target or _BLOCKS_ALL.intersection(evaluation.reasons):
            blocked.add(target.key)
        if evaluation.allowed and not evaluation.reasons:
            # Multiple comment/discussion aliases may be positive for one
            # author; keep a single actual format path per canonical target.
            key = (evaluation.account, target.key)
            candidate = evaluation.candidate
            paths[key].add(candidate)
    if len(targets) > _MAX_TARGETS:
        raise ValueError("allocation_snapshot_too_large")
    # Defense in depth: even a malformed internal snapshot must not make
    # overlapping variants of one standalone theme independent objectives.
    themes = defaultdict(list)
    for target in targets.values():
        if target.kind == "STANDALONE":
            themes[(target.community.key, target.theme_key)].append(target)
    for variants in themes.values():
        for first, second in combinations(variants, 2):
            if first.window_start < second.window_end and second.window_start < first.window_end:
                blocked.update((first.key, second.key))

    reasons = Counter()
    result = []
    seen = set()
    for slot in sorted(slots, key=lambda value: (value.at, value.account.key)):
        timestamp = (slot.account, slot.at)
        if slot.account not in profiles or not as_of <= slot.at < end or timestamp in seen:
            raise ValueError("invalid_or_duplicate_profile_slot")
        seen.add(timestamp)
        day = (slot.at - as_of).days  # 24h buckets anchored to the captured instant
        for key in slot.target_keys:
            target = targets.get(key)
            candidates = paths.get((slot.account, key), ())
            if target is None or not candidates:
                reasons["no_eligible_saved_path"] += 1
                continue
            if key in blocked:
                reasons["target_restricted_or_ambiguous"] += 1
                continue
            if target.community.key not in community_limits:
                reasons["community_limit_unknown"] += 1
                continue
            if not community_limits[target.community.key]:
                reasons["community_limit_exhausted"] += 1
                continue
            viable_paths = tuple(
                candidate for candidate in candidates if community_limits.get(candidate.community.key, 0)
            )
            if not viable_paths:
                reason = (
                    "community_limit_unknown" if any(
                        candidate.community.key not in community_limits for candidate in candidates
                    ) else "community_limit_exhausted"
                )
                reasons[reason] += 1
                continue
            candidate = min(viable_paths, key=lambda path: (
                path.community.key != target.community.key, path.key,
            ))
            if target.kind == "STANDALONE" and not target.window_start <= slot.at < target.window_end:
                reasons["outside_theme_window"] += 1
                continue
            result.append(_Compatible(slot, target, candidate, day))
            if len(result) > _MAX_EDGES:
                raise ValueError("allocation_snapshot_too_large")
    return tuple(result), tuple(sorted(reasons.items()))


def plan_allocation(
    request: PlanningRequest,
    pricing: PlanningSnapshot,
    *,
    evidence: TargetSnapshot,
    profiles: tuple[AccountIdentity, ...],
    slots: tuple[ProfileSlot, ...],
    community_limits: dict[str, int],
    existing_profiles: tuple[AccountIdentity, ...] = (),
    compare_until: dict[TargetCandidate, datetime] | None = None,
) -> AllocationPlan:
    """Compare best compatible subsets of size zero to three on one snapshot.

    Caller supplies only trusted, remaining slots/quotas (net of prior usage,
    pauses and reservations). Missing community/project quota cannot unlock
    work. Reuse P1 unchanged for pricing, outcome, CAC and marginal economics;
    derive known unique targets and exact matching capacity here instead of
    assuming interchangeability. No DB or provider access.
    """
    if (
        type(request.days) is not int or not 1 <= request.days <= 366
        or not isinstance(evidence, TargetSnapshot) or evidence.execution_authorized is not False
        or not isinstance(profiles, tuple) or len(profiles) > _MAX_PROFILES
        or any(not isinstance(profile, AccountIdentity) for profile in profiles)
        or len(set(profiles)) != len(profiles)
        or not isinstance(existing_profiles, tuple)
        or any(not isinstance(profile, AccountIdentity) for profile in existing_profiles)
        or len(set(existing_profiles)) != len(existing_profiles)
        or not set(existing_profiles).issubset(profiles)
        or not isinstance(slots, tuple) or len(slots) > _MAX_SLOTS
        or any(not isinstance(slot, ProfileSlot) for slot in slots)
        or not isinstance(community_limits, dict)
        or any(
            not isinstance(community, str) or type(limit) is not int or limit < 0
            for community, limit in community_limits.items()
        )
        or len(evidence.evaluations) > _MAX_PROFILES * _MAX_TARGETS
    ):
        raise ValueError("invalid_allocation_scope")
    for limit in (pricing.project_limit, pricing.unique_targets):
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("invalid_allocation_limit")
    if type(pricing.actions_per_profile_day) is not int or pricing.actions_per_profile_day < 0:
        raise ValueError("invalid_profile_day_limit")

    eligible, exclusions = _compatible_edges(request, evidence, profiles, slots, community_limits)
    max_unique = len({link.target.key for link in eligible})
    if pricing.unique_targets is not None:
        max_unique = min(max_unique, pricing.unique_targets)
    period_limit = 0 if pricing.project_limit is None else min(pricing.project_limit, max_unique)
    profiles = tuple(sorted(profiles, key=lambda profile: profile.key))
    existing = set(existing_profiles)
    by_size = []
    capacities = []
    quota_groups, quota_limits = _quota_groups(eligible, community_limits)
    flow_args = {
        "period_limit": period_limit,
        "actions_per_profile_day": pricing.actions_per_profile_day,
        "quota_groups": quota_groups,
        "quota_limits": quota_limits,
    }
    # A narrower search result cannot detach a discussion group from its
    # channels. Freeze the canonical routing and shared quotas before filtering.
    matched = None if compare_until is None else tuple(
        link for link in eligible
        if link.candidate in compare_until and link.slot.at <= _time(compare_until[link.candidate])
    )
    matched_capacities = []
    for n in range(len(profiles) + 1):
        portfolios = tuple(
            (subset, _portfolio_flow(subset, eligible, **flow_args)[0])
            for subset in combinations(profiles, n)
        )
        by_size.append(portfolios)
        capacities.append(max(capacity for _, capacity in portfolios))
        if matched is not None:
            matched_capacities.append(max(
                _portfolio_flow(subset, matched, **flow_args)[0] for subset, _ in portfolios
            ))

    quote = plan(request, replace(
        pricing, available_profiles=len(profiles), unique_targets=max_unique,
        profile_capacities=tuple(capacities),
    ))
    options = []
    for index, option in enumerate(quote.options):
        maximum = capacities[index]
        # If capacity above the intended action volume has no added economic
        # benefit, retain compatible current accounts rather than consume more
        # pool capacity. This differs from claiming maximum spare capacity for
        # that selected subset, which the two explicit count fields distinguish.
        needed = option.actions if option.actions is not None else maximum
        subset, capacity = min(
            ((candidate, cap) for candidate, cap in by_size[index] if cap >= needed),
            key=lambda row: (-len(existing.intersection(row[0])), -row[1], tuple(p.key for p in row[0])),
        )
        scheduled = ()
        if option.feasible and option.actions:
            actual, scheduled = _portfolio_flow(subset, eligible, requested=option.actions, **flow_args)
            assert actual == option.actions
        options.append(AllocationOption(subset, capacity, maximum, option.actions, scheduled))
    return AllocationPlan(
        quote, tuple(options), exclusions,
        matched_capacities=tuple(matched_capacities) if matched is not None else None,
    )


def match_draft_slots(
    slots: tuple[ProfileSlot, ...], paths: tuple[tuple[TargetKey, TargetCandidate, int], ...],
    *, remaining: int,
) -> tuple[ScheduledTarget, ...]:
    """Schedule a fixed roster using P5 without a synthetic tariff or conversion rate.

    The third item in each verified path is the actual discussion peer. Linked
    channels share one quota even when they have different public handles.
    A group reply and a standalone preview share the same latest message and quota.
    """
    if not 0 < remaining or not slots or not paths:
        return ()
    if len(paths) > _MAX_TARGETS or len(slots) > _MAX_SLOTS:
        raise ValueError("allocation_snapshot_too_large")
    links = []
    discussions = {}
    projects = {target.project_id for target, _, _ in paths}
    peers = {}
    for target, candidate, discussion in paths:
        if (
            len(projects) != 1 or target.kind != "POST"
            or not (candidate.format == "COMMENT" or (
                candidate.format == "DISCUSSION" and target.community.kind == "GROUP"
                and target.community.peer_type == "CHANNEL" and target.community.peer_id == discussion
            ))
            or target.community != candidate.community or target.post_id != candidate.post_id
            or type(discussion) is not int or discussion <= 0
            or discussions.setdefault(target.community.key, str(discussion)) != str(discussion)
            or peers.setdefault(target.community.key, target.key) != target.key
        ):
            raise ValueError("inconsistent_draft_scope")
        for slot in slots:
            if target.key in slot.target_keys:
                links.append(_Compatible(slot, target, candidate, 0))
    profiles = tuple(dict.fromkeys(slot.account for slot in slots))
    if len(profiles) > 2 or len({(s.account, s.at) for s in slots}) != len(slots):
        raise ValueError("invalid_draft_slots")
    return _portfolio_flow(
        profiles, tuple(links), period_limit=remaining, actions_per_profile_day=remaining,
        quota_groups=discussions, quota_limits=dict.fromkeys(discussions.values(), 1), requested=remaining,
    )[1]
