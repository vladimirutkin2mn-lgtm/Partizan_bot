"""P9d: pin the exact reviewed version evidence at synthetic P7 reservation.

This record is an immutable insert in the same CAS as the operation/hold.
It is not a real provider receipt, a backfill, or an execution grant.
"""
from __future__ import annotations

from copy import deepcopy

from app.project_growth_plan_store import VERSION_NAMESPACE, fingerprint
from app.project_profile_allocation import ALLOCATION_DECISION_HISTORY
from app.project_profile_assignments import _sha
from app.project_profile_lifecycle import VERSIONS as PROFILE_VERSIONS
from app.project_profile_strategy import STRATEGY_VERSIONS

VERSION_PROVENANCE = "profile_execution_version_provenance_v1"

_OPERATION_FIELDS = (
    "project_id", "product_id", "action_id", "kind", "binding_id", "generation",
    "plan_id", "plan_revision", "strategy_id", "strategy_revision",
    "goal_revision", "allocation_revision", "slot_at", "reserved_at",
    "approval_digest", "content_digest", "price_micros",
)
_PROFILE_FIELDS = (
    "project_id", "product_id", "binding_id", "generation", "profile_version",
    "plan_revision", "strategy_id", "strategy_revision", "goal_revision",
    "input_digest", "approval_digest", "reviewed_by", "reviewed_at",
    "approved_fields", "changed_fields", "baseline", "approved_profile", "token",
)


class VersionProvenanceError(ValueError):
    """Stable reason, without private input or content."""


def _keys(operation):
    return (
        (VERSION_NAMESPACE, f"{operation['project_id']}:{operation['product_id']}:"
         f"{operation['plan_revision']}"),
        (STRATEGY_VERSIONS, f"{operation['strategy_id']}:{operation['strategy_revision']}"),
        (ALLOCATION_DECISION_HISTORY, f"{operation['project_id']}:{operation['allocation_revision']}"),
        (PROFILE_VERSIONS, f"{operation['binding_id']}:{operation['generation']}"),
    )


def _build(operation, rows):
    try:
        plan, strategy, allocation, profile = rows
        if operation["kind"] != "PUBLISH" or operation["synthetic"] is not True or operation[
            "execution_authorized"
        ] is not False:
            raise ValueError
        payload = plan["payload"]
        snapshot = payload["snapshot"]
        sc = strategy["context"]
        scope = {
            "project_id": operation["project_id"],
            "product_id": operation["product_id"],
            "product_revision": snapshot["product_revision"],
            "goal_revision": operation["goal_revision"],
            "segment_id": sc["segment_id"],
            "segment_revision": sc["segment_revision"],
        }
        if (
            not scope["segment_id"] or not scope["segment_revision"]
            or plan["id"] != operation["plan_id"] or plan["revision"] != operation["plan_revision"]
            or any(plan[k] != scope[k] for k in ("project_id", "product_id"))
            or any(snapshot[k] != scope[k] for k in ("project_id", "product_id", "goal_revision"))
            or payload["input_digest"] != fingerprint({"snapshot": snapshot, "request": payload["request"]})
            or strategy["strategy_id"] != operation["strategy_id"]
            or strategy["revision"] != operation["strategy_revision"]
            or any(sc[k] != v for k, v in scope.items())
            or sc["goal_event"] != snapshot["goal_event"]
            or any(allocation[k] != v for k, v in scope.items())
            or allocation["revision"] != operation["allocation_revision"]
            or allocation["approved"] is not True
            or allocation["execution_authorized"] is not False
            or allocation["input_digest"] != payload["input_digest"]
            or any(allocation[k] != operation[k] for k in (
                "plan_id", "plan_revision", "strategy_id", "strategy_revision",
            ))
            or any(profile[k] != operation[k] for k in (
                "project_id", "product_id", "binding_id", "generation",
                "plan_revision", "strategy_id", "strategy_revision", "goal_revision",
            ))
            or profile["input_digest"] != payload["input_digest"]
            or profile["execution_authorized"] is not False
        ):
            raise ValueError
        # The reviewed P5 hypothesis can survive a compatible new plan. Bind the
        # actual P2 revision and allocation, not the plan in its original context.
        return {
            **{k: deepcopy(operation[k]) for k in _OPERATION_FIELDS},
            "product_revision": scope["product_revision"],
            "segment_id": scope["segment_id"],
            "segment_revision": scope["segment_revision"],
            "goal_event": snapshot["goal_event"],
            "mechanism": "TELEGRAM_COMMUNITY",
            "plan_digest": fingerprint(plan),
            "strategy_digest": fingerprint(strategy),
            "allocation_digest": fingerprint(allocation),
            # P6 phase, owned artifacts and provider revision may change during
            # cleanup; only pin the original review identity, not mutable state.
            "profile_review_digest": fingerprint({k: profile[k] for k in _PROFILE_FIELDS}),
            "synthetic": True,
            "execution_authorized": False,
            "planning_evidence_approved": False,
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        raise VersionProvenanceError("version_provenance_invalid") from None


def reservation_provenance(operation, guards):
    """Derive proof only from exact rows already covered by the P7 CAS."""
    try:
        expected = {(ns, key): old for ns, key, old, new in guards if old is not None and old == new}
        return _build(operation, [expected[key] for key in _keys(operation)])
    except (KeyError, TypeError, ValueError):
        raise VersionProvenanceError("version_provenance_invalid") from None


def verify_version_provenance(store, operation, *, approval_namespace):
    """Read historical immutable rows and return CAS guards, never new writes.

    Missing pre-P9d proof is deliberately not backfilled. The caller has to
    reconcile old fixtures separately. No current-plan fallback.
    """
    try:
        key = f"{operation['project_id']}:{operation['action_id']}"
        proof = deepcopy(store.get(VERSION_PROVENANCE, key))
        if proof is None:
            raise VersionProvenanceError("version_provenance_missing")
        approval = deepcopy(store.get(approval_namespace, key))
        if (
            _sha(approval) != operation["approval_digest"]
            or _sha(approval["intent"]) != approval["intent_digest"]
            or _sha(approval["intent"]["content"]) != operation["content_digest"]
            or any(operation[k] != v for k, v in approval["intent"].items() if k != "content")
            or any(approval[k] != operation[k] for k in (
                "product_id", "plan_id", "plan_revision", "strategy_id", "strategy_revision",
                "goal_revision", "allocation_revision", "price_micros",
            ))
        ):
            raise ValueError
        keys = _keys(operation)
        rows = [deepcopy(store.get(ns, k)) for ns, k in keys]
        if proof != _build(operation, rows):
            raise ValueError
        return [
            (VERSION_PROVENANCE, key, proof, proof),
            (approval_namespace, key, approval, approval),
            *((ns, k, row, row) for (ns, k), row in zip(keys, rows, strict=True)),
        ]
    except VersionProvenanceError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError):
        raise VersionProvenanceError("version_provenance_invalid") from None
