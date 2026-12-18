"""P9b: read-only telemetry source for growth learning.

Legacy customer events and confirmed publication receipts are useful observations,
but not a closed P7 inventory. Do not turn this report into SyntheticCoverage,
approved planning evidence, a new rate, or execution permission.
"""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Protocol
from uuid import UUID

from sqlalchemy import select, text

from app.db import get_sync_engine
from app.project_growth_cost_reconciliation import PlacementCostRef, reconcile_placement_costs
from app.runtime_models import RuntimeSnapshot
from app.runtime_store import DatabaseRuntimeStateStore, RuntimeStateStore

_PROJECTS = "customer_acquisition_projects"
_PRODUCTS = "product_intake"
_SELECTION = "customer_results_connection"
_KEY = "distribution_event_ingestion_key"
_TEST = "customer_results_connection_test"
_EXPERIMENTS = "distribution_experiment"
_ACTIONS = "distribution_action"
_EVENTS = "distribution_analytics_event"
_RECEIPTS = "customer_telegram_publish_receipt"
_SCOPES = "profile_assignment_scopes_v1"
_PLATFORMS = frozenset({"TELEGRAM", "INSTAGRAM", "REDDIT", "TIKTOK"})
_COMMUNITY = frozenset({"COMMENT", "REPLY", "STANDALONE_POST"})
_GOALS = {
    "website": {"SIGNUP", "ACTIVATED", "PAID"},
    "bot": {"BOT_START", "ACTIVATED", "PAID"},
    "group": {"JOIN"},
    "channel": {"JOIN"},
}
_MAX_EXPERIMENTS = 2_000
_MAX_EVENTS = 50_000


class ResultSourceError(ValueError):
    """Sanitized reason only, never raw input, IDs, or credentials."""


class _Reader(Protocol):
    def get(self, namespace: str, key: str) -> dict | None: ...
    def list(self, namespace: str, match: dict, limit: int) -> list[dict]: ...


class _DatabaseReader:
    """One MVCC snapshot; SQL-level read-only and bounded database reads."""

    def __init__(self, connection):
        self._connection = connection
        self._deadline = monotonic() + 20

    def _check_deadline(self):
        if monotonic() > self._deadline:
            raise ResultSourceError("SOURCE_LIMIT_EXCEEDED")

    def get(self, namespace, key):
        self._check_deadline()
        query = select(RuntimeSnapshot.payload).where(
            RuntimeSnapshot.namespace == namespace, RuntimeSnapshot.entity_key == key
        )
        return self._connection.execute(query).scalar_one_or_none()

    def list(self, namespace, match, limit):
        self._check_deadline()
        query = (
            select(RuntimeSnapshot.payload)
            .where(RuntimeSnapshot.namespace == namespace, RuntimeSnapshot.payload.contains(match))
            .order_by(RuntimeSnapshot.entity_key)
            .limit(limit + 1)
        )
        rows = list(self._connection.execute(query).scalars())
        if len(rows) > limit:
            raise ResultSourceError("SOURCE_LIMIT_EXCEEDED")
        return rows


class _FixtureReader:
    """No write methods; only test/ephemeral data, never live proof."""

    def __init__(self, store):
        self._store = store

    def get(self, namespace, key):
        return deepcopy(self._store.get(namespace, key))

    def list(self, namespace, match, limit):
        rows = self._store.list_namespace(namespace, match=match)
        if len(rows) > limit:
            raise ResultSourceError("SOURCE_LIMIT_EXCEEDED")
        return deepcopy(rows)


def _id(value):
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return None


def _at(value):
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return result.astimezone(UTC) if result.utcoffset() is not None else None
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def _obj(value):
    return value if isinstance(value, dict) else {}


def _active(row):
    return (
        row
        and not row.get("deleted_at")
        and not row.get("archived_at")
        and row.get("status") not in {"DELETED", "ARCHIVED"}
    )


def _evidence(row):
    props = row.get("properties")
    return (
        isinstance(props, dict)
        and props.get("synthetic") is not True
        and props.get("test") is not True
        and props.get("evidence_kind", "OBSERVED") == "OBSERVED"
        and row.get("synthetic") is not True
        and row.get("test") is not True
    )


@dataclass(frozen=True, slots=True)
class SourceWindow:
    start: datetime
    end: datetime
    attribution_days: int


@dataclass(frozen=True, slots=True)
class _Experiment:
    experiment_id: str
    action_id: str
    platform: str
    action_type: str
    community: bool
    direct: bool
    published_at: datetime | None
    native_key: tuple[int, int] | None
    unresolved: bool


@dataclass(frozen=True, slots=True)
class _Observation:
    actor: str
    event_id: str
    at: datetime
    experiment_id: str
    current: bool
    direct: bool


def _receipt(reader, action, action_id, experiment, now):
    if action.get("platform") != "TELEGRAM" or action.get("action_type") not in _COMMUNITY:
        return None, None, False
    row = reader.get(_RECEIPTS, action_id)
    if row is None:
        return None, None, action.get("status") in {"EXECUTED", "APPROVED"}
    meta = _obj(row.get("metadata"))
    stamp, created = _at(row.get("published_at")), _at(row.get("created_at"))
    peer, message = meta.get("remote_peer_id"), meta.get("remote_message_id")
    if (
        _id(row.get("action_id")) == action_id
        and row.get("outcome") == "EXECUTED"
        and action.get("status") == "EXECUTED"
        and experiment.get("status") in {"RUNNING", "FINISHED"}
        and meta.get("action_type") == action["action_type"]
        and meta.get("delivery_unconfirmed") is not True
        and meta.get("synthetic") is not True
        and row.get("synthetic") is not True
        and type(peer) is int
        and peer != 0
        and type(message) is int
        and message > 0
        and row.get("external_reference") == f"telegram-client:{peer}:{message}"
        and stamp is not None
        and created is not None
        and stamp <= created <= now
    ):
        return stamp, (peer, message), False
    # A failed/ambiguous receipt never establishes a placement or a known zero.
    return None, None, row.get("outcome") != "UNAVAILABLE" or action.get("status") == "EXECUTED"


def _inventory(reader, project_id, product_id, now, reasons):
    result = {}
    seen_actions = set()
    rows = reader.list(_EXPERIMENTS, {"product_id": product_id}, _MAX_EXPERIMENTS)
    for exp in rows:
        eid, aid = _id(exp.get("id")), _id(exp.get("action_id"))
        if not eid or not aid or eid in result or aid in seen_actions:
            reasons["invalid_experiment_mapping"] += 1
            continue
        action = _obj(reader.get(_ACTIONS, aid))
        metadata = _obj(action.get("operational_metadata"))
        platform = action.get("platform")
        if (
            _id(action.get("id")) != aid
            or _id(action.get("experiment_id")) != eid
            or platform not in _PLATFORMS
            or exp.get("product_id") != product_id
            or any(
                metadata.get(k) is not None and _id(metadata[k]) != project_id
                for k in ("customer_project_id", "project_id")
            )
        ):
            reasons["invalid_experiment_mapping"] += 1
            continue
        seen_actions.add(aid)
        stamp, native_key, unresolved = _receipt(reader, action, aid, exp, now)
        result[eid] = _Experiment(
            eid,
            aid,
            platform,
            action.get("action_type"),
            platform == "TELEGRAM" and action.get("action_type") in _COMMUNITY,
            exp.get("attribution_level") == action.get("attribution_level") == "ACTION",
            stamp,
            native_key,
            unresolved,
        )
    return result


def _observation(row, exp, goal, revision, selected, issued, now):
    if row.get("event_type") != goal:
        return None, "other_goal"
    if not _evidence(row):
        return None, "test_or_nonobserved"
    actor, eid, at = row.get("actor_id"), _id(row.get("event_id")), _at(row.get("occurred_at"))
    key_at, received = _at(row.get("results_key_at")), _at(row.get("results_received_at"))
    if (
        not eid
        or row.get("experiment_id") != exp.experiment_id
        or at is None
        or key_at is None
        or received is None
        or not key_at <= received <= now
        or at > received
        or not isinstance(row.get("results_revision"), str)
        or not row["results_revision"]
        or row.get("results_source") != exp.platform
    ):
        return None, "unverified_delivery"
    if not isinstance(actor, str) or not actor.strip() or actor != actor.strip() or len(actor) > 200:
        return None, "missing_stable_actor"
    if row["properties"].get("count") is not None:
        return None, "aggregate_event"
    current = (
        row["results_revision"] == revision and key_at == issued and max(selected, issued) <= at <= received
    )
    methods = row.get("attributed_by")
    # The persisted action+experiment both declare ACTION; an explicit
    # action_id in the authenticated delivery is still only a candidate,
    # not independent proof of causality. Never infer it from a profile token.
    direct = (
        exp.direct
        and isinstance(methods, str)
        and methods
        in {
            "action_id",
            "experiment_id+action_id",
            "action_id+referral_token",
            "experiment_id+action_id+referral_token",
        }
    )
    return _Observation(actor, eid, at, exp.experiment_id, current, direct), (
        "current_delivery" if current else "historical_delivery"
    )


def _empty(window, now, *, ephemeral):
    return {
        "schema_version": 1,
        "source": "CUSTOMER_RESULTS_CONNECTION_LEGACY",
        "source_trust": "FIXTURE_ONLY" if ephemeral else "AUTHENTICATED_TELEMETRY_ONLY",
        "status": "tracking_required",
        "window_start": window.start.isoformat(),
        "window_end": window.end.isoformat(),
        "evaluated_at": now.isoformat(),
        "attribution_days": window.attribution_days,
        "attribution_window_elapsed": now >= window.end + timedelta(days=window.attribution_days),
        "goal_event": None,
        "goal_selected_at": None,
        "key_issued_at": None,
        "connection_verified_at": None,
        "verified_connection": False,
        "observed_first_goal_actors": None,
        "observed_first_goal_actors_telegram_community": None,
        "action_attributed_candidate_actors": None,
        "confirmed_legacy_placements": None,
        "unresolved_legacy_publications": None,
        "publication_cost_reconciliation": None,
        "strategy_version_attribution": None,
        "diagnostic_counts": {},
        "blockers": [
            "CLOSED_INVENTORY_WATERMARK_MISSING",
            "REAL_P7_RECEIPTS_MISSING",
            "STRATEGY_SEGMENT_MAPPING_MISSING",
            "FULL_COST_LEDGER_MISSING",
        ],
        "cohort_complete": False,
        "actual_customers_per_action": None,
        "proposed_customers_per_action": None,
        "planning_evidence_approved": False,
        "execution_authorized": False,
    }


def _report(reader, project_id, window, now, *, ephemeral):
    report = _empty(window, now, ephemeral=ephemeral)
    project = _obj(reader.get(_PROJECTS, project_id))
    if not _active(project) or _id(project.get("id")) != project_id:
        raise ResultSourceError("PROJECT_NOT_FOUND")
    lifecycle_scope = _obj(reader.get(_SCOPES, project_id))
    if _obj(lifecycle_scope.get("p6_lifecycle_gate")).get("deleted") is True:
        raise ResultSourceError("PROJECT_NOT_FOUND")
    product_id = _id(project.get("product_id"))
    if not product_id:
        raise ResultSourceError("PRODUCT_SCOPE_REQUIRED")
    owners = reader.list(_PROJECTS, {"product_id": product_id}, 2)
    if len(owners) != 1 or _id(owners[0].get("id")) != project_id:
        raise ResultSourceError("PRODUCT_SCOPE_REQUIRED")
    product = _obj(_obj(reader.get(_PRODUCTS, product_id)).get("product"))
    if _id(product.get("id")) != product_id or product.get("status") != "CONFIRMED":
        raise ResultSourceError("PRODUCT_SCOPE_REQUIRED")
    selection = _obj(reader.get(_SELECTION, product_id))
    goal, revision = selection.get("event_type"), selection.get("revision")
    selected = _at(selection.get("selected_at"))
    key = _obj(reader.get(_KEY, product_id))
    issued = _at(key.get("created_at"))
    if (
        selection.get("project_id") != project_id
        or goal not in _GOALS.get(str(selection.get("asset_type")), set())
        or not isinstance(revision, str)
        or not revision
        or selected is None
        or selected > now
    ):
        report["blockers"].append("CURRENT_PROJECT_GOAL_REQUIRED")
        return report
    report["goal_event"] = goal
    report["goal_selected_at"] = selected.isoformat()
    digest = key.get("key_digest")
    if (
        issued is None
        or issued > now
        or key.get("product_id") != product_id
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(c not in "0123456789abcdef" for c in digest)
    ):
        report["blockers"].append("CURRENT_EVENT_KEY_REQUIRED")
        return report
    report["key_issued_at"] = issued.isoformat()
    test = _obj(reader.get(_TEST, f"{revision}:{key['created_at']}"))
    verified = _at(test.get("verified_at"))
    report["verified_connection"] = bool(verified and max(selected, issued) <= verified <= now)
    # Existing result delivery is usable for diagnostics only; an unverified
    # connection cannot be silently promoted into a learning-data permission.
    if not report["verified_connection"]:
        report["blockers"].append("CURRENT_CONNECTION_TEST_REQUIRED")
        return report
    report["connection_verified_at"] = verified.isoformat()
    reasons = Counter()
    experiments = _inventory(reader, project_id, product_id, now, reasons)
    publications = {}
    for exp in experiments.values():
        if exp.published_at:
            publications.setdefault(exp.native_key, []).append(exp)
    duplicate_experiments = {
        exp.experiment_id for group in publications.values() if len(group) > 1 for exp in group
    }
    reasons["duplicate_native_placement"] = sum(len(group) - 1 for group in publications.values())
    # Ambiguous native duplicate receipts are excluded, not treated as distinct.
    cost_placements = tuple(
        PlacementCostRef(
            group[0].experiment_id, group[0].action_id, group[0].action_type, group[0].published_at
        )
        for group in publications.values()
        if len(group) == 1 and window.start <= group[0].published_at < window.end
    )
    report["confirmed_legacy_placements"] = len(cost_placements)
    costs = reconcile_placement_costs(reader, project_id, cost_placements, now=now)
    report["publication_cost_reconciliation"] = costs
    if costs["status"] == "reconciliation_required":
        report["blockers"].append("PLACEMENT_FEE_RECONCILIATION_REQUIRED")
    report["unresolved_legacy_publications"] = sum(e.unresolved for e in experiments.values())
    earliest = {}
    seen_event_ids = set()
    conflicted_actors = set()
    event_count = 0
    for exp in experiments.values():
        for row in reader.list(_EVENTS, {"experiment_id": exp.experiment_id}, _MAX_EVENTS - event_count):
            event_count += 1
            observation, reason = _observation(row, exp, goal, revision, selected, issued, now)
            reasons[reason] += 1
            if observation is None:
                continue
            if observation.event_id in seen_event_ids:
                raise ResultSourceError("EVENT_IDENTITY_CONFLICT")
            seen_event_ids.add(observation.event_id)
            previous = earliest.get(observation.actor)
            if previous is None or observation.at < previous.at:
                earliest[observation.actor] = observation
                conflicted_actors.discard(observation.actor)
            elif observation.at == previous.at and (
                observation.experiment_id != previous.experiment_id
                or observation.current != previous.current
                or observation.direct != previous.direct
            ):
                conflicted_actors.add(observation.actor)
    all_count = community_count = candidate_count = 0
    delay = timedelta(days=window.attribution_days)
    for actor, observation in earliest.items():
        if not observation.current or actor in conflicted_actors:
            continue
        exp = experiments[observation.experiment_id]
        if window.start <= observation.at < window.end:
            all_count += 1
            community_count += int(exp.community)
        if (
            observation.direct
            and exp.community
            and exp.published_at is not None
            and window.start <= exp.published_at < window.end
            and exp.experiment_id not in duplicate_experiments
            and exp.published_at <= observation.at < exp.published_at + delay
        ):
            candidate_count += 1
    reasons["ambiguous_first_goal_actor"] = len(conflicted_actors)
    # Zero records are not zero conversions: the sender may omit data. A
    # nonempty count is explicitly partial, not a measured mature cohort.
    report["observed_first_goal_actors"] = all_count or None
    report["observed_first_goal_actors_telegram_community"] = community_count or None
    report["action_attributed_candidate_actors"] = candidate_count or None
    # Legacy receipts don't carry the immutable P7 reservation proof. Do
    # not allocate them to a current strategy or trust metadata assertions.
    # The synthetic P7 inventory is not a source of actual legacy facts.
    report["strategy_version_attribution"] = {
        "status": "unversioned_legacy_only" if cost_placements else "no_confirmed_legacy_placements",
        "verified_versioned_placements": 0,
        "unassigned_confirmed_placements": len(cost_placements),
        "unassigned_action_candidate_actors": candidate_count or None,
        "unassigned_reconciled_placement_fee_micros": costs["reconciled_placement_fee_micros"],
        "versioned_actual_customers_per_action": None,
        "versioned_actual_cac_usd": None,
    }
    report["diagnostic_counts"] = {k: v for k, v in sorted(reasons.items()) if v}
    report["status"] = "cohort_incomplete"
    if any(
        reasons.get(k)
        for k in ("invalid_experiment_mapping", "duplicate_native_placement", "ambiguous_first_goal_actor")
    ):
        report["blockers"].append("SOURCE_PROVENANCE_RECONCILIATION_REQUIRED")
    return report


def read_growth_result_source(store: RuntimeStateStore, project_id, window: SourceWindow, *, now):
    """Aggregate-only; callers must authorize the project's data before use.

    Read-only repeatable read protects consistency, NOT ingestion completeness.
    Even a positive observed count never becomes P9a SyntheticCoverage.
    """
    project = _id(project_id)
    if not project or not isinstance(window, SourceWindow):
        raise ResultSourceError("INVALID_WINDOW")
    start, end, now = _at(window.start), _at(window.end), _at(now)
    if (
        not start
        or not end
        or not now
        or not start < end <= now
        or end - start > timedelta(days=366)
        or type(window.attribution_days) is not int
        or not 1 <= window.attribution_days <= 90
    ):
        raise ResultSourceError("INVALID_WINDOW")
    window = SourceWindow(start, end, window.attribution_days)
    if type(store) is DatabaseRuntimeStateStore:
        with get_sync_engine().connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                conn.execute(text("SET TRANSACTION READ ONLY"))
                conn.execute(text("SET LOCAL statement_timeout = '10s'"))
                return _report(_DatabaseReader(conn), project, window, now, ephemeral=False)
    if not store.ephemeral:
        raise ResultSourceError("UNSUPPORTED_RESULT_STORE")
    first = _report(_FixtureReader(store), project, window, now, ephemeral=True)
    second = _report(_FixtureReader(store), project, window, now, ephemeral=True)
    if first != second:
        raise ResultSourceError("SOURCE_SNAPSHOT_CHANGED")
    return first
