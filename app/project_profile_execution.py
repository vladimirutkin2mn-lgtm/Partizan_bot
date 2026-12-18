"""P7 single authorization/obligation/receipt gate for isolated simulation.

Uses the Growth Balance hold and charge namespaces, not a second wallet.
No HTTP routes, worker, provider secrets or real external calls. The only
transport is an explicitly injected synthetic adapter. A durable dispatch
marker is written before invoking it; uncertain work is never redispatched.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from app.autonomy_schemas import GrowthMandateView
from app.autonomy_service import GROWTH_MANDATE_NAMESPACE
from app.community_targets import TargetCandidate, _candidate, _restore
from app.config import get_settings
from app.distribution_execution_service import DISTRIBUTION_EXPERIMENT_NAMESPACE
from app.growth_balance import GROWTH_BALANCE_FEE_HOLD_NAMESPACE as HOLDS
from app.growth_balance import GROWTH_BALANCE_SERVICE_CHARGE_NAMESPACE as CHARGES
from app.growth_balance import GrowthBalanceService
from app.growth_balance_budget_lock import growth_balance_budget_lock
from app.project_profile_assignments import (
    BINDINGS,
    CLAIMS,
    AssignmentError,
    ProfileAssignments,
    _sha,
    _uid,
    _when,
    scope_open,
)
from app.project_profile_lifecycle import ProfileLifecycle, active_profile_guards
from app.runtime_store import SnapshotChange

POLICIES = "profile_execution_policy_v1"
APPROVALS = "profile_execution_approvals_v1"
OPERATIONS = "profile_execution_operations_v1"
RECEIPTS = "profile_execution_receipts_v1"
COSTS = "profile_execution_costs_v1"
GENERATION_KEYS = "profile_execution_generation_keys_v1"
ACTION_IDS = "profile_execution_action_ids_v1"
_PENDING = {"RESERVED", "DISPATCHING", "UNKNOWN"}
_KINDS = {"PUBLISH", "HYPOTHESIS", "MATERIAL", "SEARCH", "ACCESS_CHECK"}
_GENERATION = {"HYPOTHESIS", "MATERIAL"}
_FEE_CATEGORY = "TELEGRAM_EXECUTION_FEE"
_MAX_MICROS = 10**15


class ExecutionError(AssignmentError):
    """Stable internal reason codes."""


def micros(value) -> int:
    """Reject non-finite, negative and sub-micro amounts instead of rounding."""
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal, float)):
        raise ExecutionError("invalid_money")
    try:
        number = Decimal(str(value))
        scaled = number * 1_000_000
        if (
            not scaled.is_finite()
            or scaled < 0
            or scaled > _MAX_MICROS
            or scaled != scaled.to_integral_value()
        ):
            raise ExecutionError("invalid_money")
        return int(scaled)
    except InvalidOperation:
        raise ExecutionError("invalid_money") from None


def _amount(value: int) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_MICROS:
        raise ExecutionError("invalid_money")
    return value


def _key(project, action):
    return f"{_uid(project)}:{_uid(action)}"


def _charge_key(action):
    return f"profile-p7:{action}"


def _hold_key(op):
    return f"{op['project_id']}:{_charge_key(op['action_id'])}"


def _at(value):
    return _when(datetime.fromisoformat(value))


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4000 or "\x00" in value:
        raise ExecutionError("invalid_material")
    return value


def _binding_scope(op, binding):
    return (
        op["project_id"] == binding["project_id"]
        and op["binding_id"] == binding["id"]
        and op["generation"] == binding["generation"]
    )


def _commit(store, changes: list[SnapshotChange]):
    unique = {}
    for change in changes:
        key = change[:2]
        if key in unique and unique[key] != change:
            raise ExecutionError("incompatible_guards")
        unique[key] = change
    if not store.replace_snapshots(list(unique.values())):
        raise ExecutionError("execution_conflict")


@dataclass(frozen=True)
class ExecutionPolicy:
    """Explicit bounded synthetic cost evidence, in integer USD micros.

    Customer price is the existing Telegram tariff for PUBLISH only. Other
    costs are borne internally; test loss must be explicitly authorized.
    """

    project_id: str
    product_id: str
    plan_revision: int
    reviewer_id: str
    valid_until: datetime
    max_internal_micros: int
    max_daily_internal_micros: int
    min_margin_micros: int
    max_test_loss_micros: int
    cost_caps: dict[str, int]


@dataclass(frozen=True)
class ActionIntent:
    project_id: str
    binding_id: str
    generation: str
    binding_revision: int
    action_id: str
    kind: str
    source: str  # MANUAL or AUTORESEARCH (identical gate)
    content: str
    candidate: TargetCandidate | None = None
    slot_at: datetime | None = None


@dataclass(frozen=True)
class SyntheticReceipt:
    receipt_id: str
    project_id: str
    action_id: str
    generation: str
    outcome: str  # CONFIRMED, PROVEN_NO_EFFECT, UNKNOWN
    internal_cost_micros: int | None
    output: str | None = None


class SyntheticExecutionAdapter:
    """Replaceable fixture-only adapter. No external provider is implemented."""

    def execute(self, operation: dict) -> SyntheticReceipt:
        raise NotImplementedError


class FixtureExecutionAdapter(SyntheticExecutionAdapter):
    """Deterministic offline hypothesis/material and delivery fixture."""

    def execute(self, operation):
        outputs = {
            "HYPOTHESIS": "Synthetic hypothesis for reviewed product facts.",
            "MATERIAL": "Synthetic material for manual content review.",
        }
        return SyntheticReceipt(
            str(uuid4()),
            operation["project_id"],
            operation["action_id"],
            operation["generation"],
            "CONFIRMED",
            operation["internal_cap_micros"],
            outputs.get(operation["kind"]),
        )


class ProfileExecution:
    def __init__(self, assignments: ProfileAssignments):
        self.assignments = assignments
        self.store = assignments.store
        # Normal production DB stores cannot invoke a money simulation. The
        # PostgreSQL acceptance harness explicitly wraps private namespaces.
        if (
            not self.store.ephemeral
            and getattr(self.store, "synthetic_execution_isolated", False) is not True
        ):
            raise ExecutionError("isolated_synthetic_store_required")
        self.lifecycle = ProfileLifecycle(assignments)
        self.balance = GrowthBalanceService(self.store)

    def get(self, project_id, action_id):
        row = self.store.get(OPERATIONS, _key(project_id, action_id))
        return deepcopy(row)

    def report(self, project_id):
        """Synthetic accounting projection, with facts and outstanding caps separate."""
        project = _uid(project_id)
        rows = self.store.list_namespace(OPERATIONS, match={"project_id": project})
        daily = {}
        for cost in self.store.list_namespace(COSTS, match={"project_id": project}):
            day = _at(cost["occurred_at"]).date().isoformat()
            key = (day, cost["kind"], cost["source"])
            daily[key] = daily.get(key, 0) + cost["amount_micros"]
        revenue = sum(r["price_micros"] for r in rows if r["status"] == "CONFIRMED")
        actual = sum(r["actual_internal_micros"] for r in rows)
        return {
            "project_id": project,
            "synthetic": True,
            "confirmed_placements": sum(r["kind"] == "PUBLISH" and r["status"] == "CONFIRMED" for r in rows),
            "revenue_micros": revenue,
            "internal_actual_micros": actual,
            "margin_micros": revenue - actual,
            "customer_held_micros": sum(r["price_micros"] for r in rows if r["status"] in _PENDING),
            "internal_remaining_cap_micros": sum(
                max(0, r["internal_cap_micros"] - r["actual_internal_micros"])
                for r in rows
                if r["status"] in _PENDING
            ),
            "pending_reconciliation": sum(r["status"] in {"UNKNOWN", "DISPATCHING"} for r in rows),
            "daily_internal_costs": [
                {"date_utc": day, "stage": stage, "source": source, "amount_micros": amount}
                for (day, stage, source), amount in sorted(daily.items())
            ],
        }

    def configure(self, policy: ExecutionPolicy, *, now, expected_revision=0):
        """Review fixture economics. Never infer costs or grant a mandate."""
        now = _when(now)
        if not isinstance(policy, ExecutionPolicy):
            raise ExecutionError("policy_required")
        project, product, reviewer = map(_uid, (policy.project_id, policy.product_id, policy.reviewer_id))
        if (
            type(policy.plan_revision) is not int
            or policy.plan_revision < 1
            or not now < _when(policy.valid_until) <= now + timedelta(days=1)
            or type(expected_revision) is not int
            or expected_revision < 0
            or not isinstance(policy.cost_caps, dict)
            or not policy.cost_caps
            or not set(policy.cost_caps) <= _KINDS
        ):
            raise ExecutionError("invalid_policy")
        scope = self.assignments._scope(project)
        if not scope_open(scope[2]):
            raise ExecutionError("project_scope_stopped")
        bindings = self.assignments.list_project(project)
        if not bindings or any(
            b.product_id != product or b.plan_revision != policy.plan_revision for b in bindings
        ):
            raise ExecutionError("policy_scope_mismatch")
        for b in bindings:
            native = self.lifecycle._native(asdict(b))
            row = self.store.get(BINDINGS, native)
            if not row or active_profile_guards(self.store, row) is None:
                raise ExecutionError("verified_synthetic_profile_required")
        caps = {k: _amount(v) for k, v in policy.cost_caps.items()}
        row = {
            "project_id": project,
            "product_id": product,
            "plan_revision": policy.plan_revision,
            "reviewer_id": reviewer,
            "revision": expected_revision + 1,
            "valid_until": _when(policy.valid_until).isoformat(),
            "max_internal_micros": _amount(policy.max_internal_micros),
            "max_daily_internal_micros": _amount(policy.max_daily_internal_micros),
            "min_margin_micros": _amount(policy.min_margin_micros),
            "max_test_loss_micros": _amount(policy.max_test_loss_micros),
            "cost_caps": caps,
            "synthetic": True,
        }
        if row["max_daily_internal_micros"] > row["max_internal_micros"]:
            raise ExecutionError("invalid_policy")
        old = self.store.get(POLICIES, project)
        if (old or {}).get("revision", 0) != expected_revision:
            raise ExecutionError("policy_revision_changed")
        _commit(self.store, [scope, (POLICIES, project, old, row)])
        return deepcopy(row)

    def _intent(self, intent: ActionIntent):
        if (
            not isinstance(intent, ActionIntent)
            or intent.kind not in _KINDS
            or intent.source not in {"MANUAL", "AUTORESEARCH"}
        ):
            raise ExecutionError("invalid_intent")
        project, binding, generation, action = map(
            _uid, (intent.project_id, intent.binding_id, intent.generation, intent.action_id)
        )
        if type(intent.binding_revision) is not int or intent.binding_revision < 1:
            raise ExecutionError("invalid_intent")
        targeted = intent.kind in {"PUBLISH", "MATERIAL", "ACCESS_CHECK"}
        if targeted != (isinstance(intent.candidate, TargetCandidate) and intent.slot_at is not None):
            raise ExecutionError("target_required")
        if not targeted and (intent.candidate is not None or intent.slot_at is not None):
            raise ExecutionError("unexpected_target")
        return {
            "project_id": project,
            "binding_id": binding,
            "generation": generation,
            "action_id": action,
            "binding_revision": intent.binding_revision,
            "kind": intent.kind,
            "source": intent.source,
            "content": _text(intent.content),
            "candidate": _candidate(intent.candidate) if targeted else None,
            "slot_at": _when(intent.slot_at).isoformat() if targeted else None,
        }

    def _mandate(self, product, candidate, allowed_formats, now):
        raw = self.store.get(GROWTH_MANDATE_NAMESPACE, product)
        if not raw:
            raise ExecutionError("mandate_required")
        try:
            m = GrowthMandateView.model_validate(raw)
        except ValueError:
            raise ExecutionError("mandate_required") from None
        action_type = {"COMMENT": "COMMENT", "DISCUSSION": "REPLY", "STANDALONE": "STANDALONE_POST"}.get(
            candidate.format if candidate else allowed_formats[0]
        )
        if (
            str(m.product_id) != product
            or m.status != "ACTIVE"
            or "TELEGRAM" not in m.allowed_platforms
            or action_type not in m.allowed_actions
            or not m.autonomous_prepare
            or (m.effective_from is not None and now < _when(m.effective_from))
            or (m.effective_until is not None and now >= _when(m.effective_until))
        ):
            raise ExecutionError("mandate_not_active_or_allowed")
        # Explicit documented approval is always required here, even if the
        # existing mandate delegates autonomous approval. No new paid rights.
        return raw, m

    def _authorize(self, intent, *, now, existing_claim=None):
        project = intent["project_id"]
        binding, native = self.lifecycle._binding(
            project, intent["binding_id"], intent["generation"], intent["binding_revision"], now
        )
        scope = self.lifecycle._scope(project, now)
        self.lifecycle._require_open(scope)
        if binding["status"] != "ACTIVE" or binding["role"] != "PUBLISH":
            raise ExecutionError("verified_synthetic_profile_required")
        profile_guards = active_profile_guards(self.store, binding)
        if profile_guards is None:
            raise ExecutionError("verified_synthetic_profile_required")
        pool_guards = self.lifecycle._ready(binding, native, now)
        context, version, plan_guards = self.lifecycle._current_plan(binding, now, execution_recheck=True)
        decision, allocation_guards = self.assignments._approved(context, version, now)
        if decision["revision"] != binding["allocation_revision"]:
            raise ExecutionError("allocation_revision_changed")
        policy = self.store.get(POLICIES, project)
        if (
            not policy
            or policy["synthetic"] is not True
            or policy["product_id"] != context.product_id
            or policy["plan_revision"] != context.plan_revision
            or not now < _at(policy["valid_until"])
            or intent["kind"] not in policy["cost_caps"]
        ):
            raise ExecutionError("cost_evidence_required")
        candidate = _restore(intent["candidate"]) if intent["candidate"] else None
        raw, mandate = self._mandate(context.product_id, candidate, version.spec.formats, now)
        # P7 is an isolated execution circuit. A product that has an existing
        # legacy experiment must first reconcile/migrate its commitments in P8.
        if self.store.list_namespace(
            DISTRIBUTION_EXPERIMENT_NAMESPACE, match={"product_id": context.product_id}
        ):
            raise ExecutionError("legacy_commitments_require_reconciliation")
        guards = [
            scope,
            *profile_guards,
            *pool_guards,
            *plan_guards,
            *allocation_guards,
            (BINDINGS, native, binding, binding),
            (POLICIES, project, policy, policy),
            (GROWTH_MANDATE_NAMESPACE, context.product_id, raw, raw),
        ]
        claim = None
        if candidate is not None:
            claim, target_guards = self.assignments._claim_changes(
                project,
                binding["id"],
                generation=binding["generation"],
                expected_binding_revision=binding["revision"],
                action_id=intent["action_id"],
                candidate=candidate,
                slot_at=_at(intent["slot_at"]),
                now=now,
                existing=existing_claim,
                require_active=True,
            )
            guards.extend(c for c in target_guards if c[0] != CLAIMS)
        price = (
            micros(get_settings().partizan_telegram_execution_fee_usd) if intent["kind"] == "PUBLISH" else 0
        )
        cap = _amount(policy["cost_caps"][intent["kind"]])
        if context.budget_usd is None:
            raise ExecutionError("plan_budget_required")
        allocation_cap = micros(decision["selected_spend_usd"])
        # A renewed schedule prices only new slots. Reconciled historical
        # fees still count against the project, mandate and strategy.
        carried = _amount(decision.get("carried_fee_micros", 0))
        plan_cap = min(micros(context.budget_usd), allocation_cap + carried)
        return {
            "binding": binding,
            "native": native,
            "context": context,
            "version": version,
            "policy": policy,
            "mandate": mandate,
            "claim": claim,
            "price": price,
            "cap": cap,
            "plan_cap": plan_cap,
            "allocation_cap": allocation_cap,
            "guards": guards,
            "profile_digest": _sha(profile_guards[0][2]),
        }

    @staticmethod
    def _approval_facts(checked):
        ctx, b, m, p = checked["context"], checked["binding"], checked["mandate"], checked["policy"]
        return {
            "product_id": ctx.product_id,
            "plan_revision": ctx.plan_revision,
            "plan_id": ctx.plan_id,
            "strategy_id": b["strategy_id"],
            "strategy_revision": b["strategy_revision"],
            "goal_revision": ctx.goal_revision,
            "allocation_revision": b["allocation_revision"],
            "profile_digest": checked["profile_digest"],
            "mandate_id": str(m.id),
            "mandate_revision": m.version,
            "policy_revision": p["revision"],
            "price_micros": checked["price"],
            "internal_cap_micros": checked["cap"],
            "target_key": checked["claim"]["target_key"] if checked["claim"] else None,
        }

    def approve(self, intent: ActionIntent, *, reviewer_id, now, valid_until):
        """Persist a review of exactly this action, content and current facts."""
        now = _when(now)
        if not now < _when(valid_until) <= now + timedelta(hours=1):
            raise ExecutionError("approval_expired")
        data = self._intent(intent)
        key = _key(data["project_id"], data["action_id"])
        reviewer = _uid(reviewer_id)
        old = self.store.get(APPROVALS, key)
        if old:
            if (
                old["intent"] != data
                or old["reviewer_id"] != reviewer
                or old["valid_until"] != _when(valid_until).isoformat()
            ):
                raise ExecutionError("idempotency_conflict")
            return deepcopy(old)
        checked = self._authorize(data, now=now)
        row = {
            "intent": data,
            "intent_digest": _sha(data),
            **self._approval_facts(checked),
            "reviewer_id": reviewer,
            "reviewed_at": now.isoformat(),
            "valid_until": _when(valid_until).isoformat(),
        }
        _commit(self.store, [*checked["guards"], (APPROVALS, key, None, row)])
        return deepcopy(row)

    def _approved(self, project, action, content, now, *, existing_claim=None):
        key = _key(project, action)
        approval = self.store.get(APPROVALS, key)
        if (
            not approval
            or approval["intent_digest"] != _sha(approval["intent"])
            or approval["intent"]["content"] != content
            or not _at(approval["reviewed_at"]) <= now < _at(approval["valid_until"])
        ):
            raise ExecutionError("exact_approval_required")
        checked = self._authorize(approval["intent"], now=now, existing_claim=existing_claim)
        if any(approval.get(k) != v for k, v in self._approval_facts(checked).items()):
            raise ExecutionError("approval_stale")
        checked["guards"].append((APPROVALS, key, approval, approval))
        return approval, checked

    def _budget(self, approval, checked, *, now, existing=None):
        """Call only under the existing global Growth Balance budget lock."""
        price, cap = checked["price"], checked["cap"]
        policy, m = checked["policy"], checked["mandate"]
        project, product = approval["intent"]["project_id"], approval["product_id"]
        rows = self.store.list_namespace(OPERATIONS, match={"project_id": project})
        if any(
            r["status"] in {"DISPATCHING", "UNKNOWN"}
            and (not existing or r["action_id"] != existing["action_id"])
            for r in rows
        ):
            raise ExecutionError("reconciliation_required")
        others = [r for r in rows if existing is None or r["action_id"] != existing["action_id"]]

        def revenue(r):
            return r["price_micros"] if r["status"] in _PENDING | {"CONFIRMED"} else 0

        def cost(r):
            return (
                max(r["actual_internal_micros"], r["internal_cap_micros"])
                if r["status"] in _PENDING
                else r["actual_internal_micros"]
            )

        summary = self.balance.summary(UUID(project), 0)
        committed = micros(summary.used_usd) + micros(summary.reserved_usd)
        if (
            summary.launch_limit_reconciliation_required
            or committed > micros(summary.funded_usd)
            or (summary.launch_limit_usd is not None and committed > micros(summary.launch_limit_usd))
        ):
            raise ExecutionError("wallet_reconciliation_required")
        own_hold = price if existing else 0
        # spendable already subtracts ALL holds (including this one's on
        # recheck). Restore only this operation's own verified hold.
        available = micros(summary.spendable_usd) + own_hold
        if price > available or (cap > 0 and available == 0):
            raise ExecutionError("wallet_insufficient")

        other_wallet_commitments = max(0, committed - sum(revenue(r) for r in rows))

        budget_day = (
            _at(approval["intent"]["slot_at"]).date()
            if approval["intent"]["kind"] == "PUBLISH"
            else now.date()
        )

        def day(r):
            stamp = r.get("dispatched_at") or (r["slot_at"] if r["kind"] == "PUBLISH" else r["reserved_at"])
            return _at(stamp).date() == budget_day

        # No budget reset by merely editing a reviewed plan or replacing a
        # profile. Until period-rollover reconciliation is implemented, keep
        # all historical project obligations in the conservative plan cap.
        plan = others
        allocation_total = sum(
            revenue(r) for r in plan if r["allocation_revision"] == approval["allocation_revision"]
        )
        if (
            sum(revenue(r) for r in plan) + price + other_wallet_commitments > checked["plan_cap"]
            or allocation_total + price > checked["allocation_cap"]
        ):
            raise ExecutionError("plan_budget_exceeded")
        # Product-scoped existing mandate, with all synthetic projects sharing
        # the same product counted. No cent-rounding in this gate.
        product_rows = [
            r
            for r in self.store.list_namespace(OPERATIONS, match={"product_id": product})
            if not existing or r["project_id"] != project or r["action_id"] != existing["action_id"]
        ]
        if (
            sum(revenue(r) for r in product_rows) + price + other_wallet_commitments
            > micros(m.total_budget_cap)
            or sum(revenue(r) for r in product_rows if day(r)) + price + other_wallet_commitments
            > micros(m.max_autonomous_spend_per_day)
            or price > micros(m.max_autonomous_spend_per_experiment)
            or (m.approval_threshold is not None and price > micros(m.approval_threshold))
            or (
                m.max_concurrent_running_experiments is not None
                and sum(r["status"] in _PENDING for r in product_rows) >= m.max_concurrent_running_experiments
            )
        ):
            raise ExecutionError("mandate_budget_exceeded")
        realized_today = sum(
            r["amount_micros"]
            for r in self.store.list_namespace(COSTS, match={"project_id": project})
            if _at(r["occurred_at"]).date() == now.date()
        )
        pending_today = sum(
            max(0, r["internal_cap_micros"] - r["actual_internal_micros"])
            for r in others
            if r["status"] in _PENDING
        )
        if (
            sum(cost(r) for r in plan) + cap > policy["max_internal_micros"]
            or realized_today + pending_today + cap > policy["max_daily_internal_micros"]
        ):
            raise ExecutionError("internal_budget_exceeded")
        if any(r["actual_internal_micros"] > r["internal_cap_micros"] for r in others):
            raise ExecutionError("internal_cost_overrun")
        deficit = max(0, policy["min_margin_micros"] + cap - price)
        losses = sum(
            max(0, policy["min_margin_micros"] + cost(r) - revenue(r))
            for r in plan
            if r["status"] != "CANCELLED"
        )
        if deficit + losses > policy["max_test_loss_micros"]:
            raise ExecutionError("minimum_margin_or_test_loss_exceeded")
        # The strategy cap is on all customer obligations for this strategy.
        if sum(
            revenue(r) for r in others if r["strategy_id"] == approval["strategy_id"]
        ) + price + other_wallet_commitments > micros(checked["version"].spec.max_test_spend_usd):
            raise ExecutionError("strategy_budget_exceeded")

    def _generation_key(self, approval):
        kind = approval["intent"]["kind"]
        if kind not in _GENERATION:
            return None
        return _sha(
            [
                approval["intent"]["project_id"],
                approval["strategy_id"],
                approval["strategy_revision"],
                kind,
                approval["target_key"] if kind == "MATERIAL" else None,
                approval["goal_revision"],
            ]
        )

    def reserve(self, project_id, action_id, *, content, now):
        """Atomically reserve the target, customer fee, internal cap and operation."""
        now = _when(now)
        project, action = _uid(project_id), _uid(action_id)
        key = _key(project, action)
        with growth_balance_budget_lock(self.store):
            old = self.store.get(OPERATIONS, key)
            if old:
                if old["content_digest"] != _sha(content):
                    raise ExecutionError("idempotency_conflict")
                return deepcopy(old)
            approval, checked = self._approved(project, action, content, now)
            self._budget(approval, checked, now=now)
            intent = approval["intent"]
            row = {
                **{k: v for k, v in intent.items() if k != "content"},
                **self._approval_facts(checked),
                "approval_digest": _sha(approval),
                "content_digest": _sha(content),
                "native_key": checked["native"],
                "status": "RESERVED",
                "reserved_at": now.isoformat(),
                "updated_at": now.isoformat(),
                "actual_internal_micros": 0,
                "synthetic": True,
                "execution_authorized": False,
            }
            generation_key = self._generation_key(approval)
            row["generation_key"] = generation_key
            guards = [
                *checked["guards"],
                (OPERATIONS, key, None, row),
                (ACTION_IDS, action, None, {"operation_key": key}),
            ]
            if row["kind"] == "PUBLISH":
                claim = checked["claim"]
                guards.append((CLAIMS, key, None, {**claim, "p7_managed": True}))
            if row["price_micros"]:
                hold_key = _hold_key(row)
                if self.store.get(CHARGES, hold_key):
                    raise ExecutionError("fee_already_settled")
                hold = {
                    "project_id": project,
                    "storage_key": hold_key,
                    "amount_micros": row["price_micros"],
                    "category": _FEE_CATEGORY,
                    "attempts": [action],
                    "p7_synthetic": True,
                }
                guards.append((HOLDS, hold_key, None, hold))
            if generation_key:
                guards.append((GENERATION_KEYS, generation_key, None, {"operation_key": key}))
            _commit(self.store, guards)
            return deepcopy(row)

    def _hold(self, op):
        if not op["price_micros"]:
            return None
        hold = self.store.get(HOLDS, _hold_key(op))
        if (
            not hold
            or hold.get("p7_synthetic") is not True
            or hold["project_id"] != op["project_id"]
            or hold["amount_micros"] != op["price_micros"]
            or hold["attempts"] != [op["action_id"]]
            or self.store.get(CHARGES, _hold_key(op)) is not None
        ):
            raise ExecutionError("fee_hold_unverified")
        return hold

    def dispatch(self, project_id, action_id, *, content, adapter: SyntheticExecutionAdapter, now):
        """Final CAS, then one fixture call outside any transaction or wallet lock."""
        now = _when(now)
        project, action = _uid(project_id), _uid(action_id)
        key = _key(project, action)
        if not isinstance(adapter, SyntheticExecutionAdapter):
            raise ExecutionError("synthetic_adapter_required")
        with growth_balance_budget_lock(self.store):
            op = self.store.get(OPERATIONS, key)
            if not op or op["content_digest"] != _sha(content):
                raise ExecutionError("exact_approval_required")
            if op["status"] != "RESERVED":
                return deepcopy(op)
            if now < _at(op["reserved_at"]):
                raise ExecutionError("clock_regressed")
            if op["kind"] == "PUBLISH" and now != _at(op["slot_at"]):
                raise ExecutionError("dispatch_slot_required")
            claim = self.store.get(CLAIMS, key) if op["kind"] == "PUBLISH" else None
            if op["kind"] == "PUBLISH" and (not claim or not claim.get("p7_managed")):
                raise ExecutionError("claim_unavailable")
            approval, checked = self._approved(project, action, content, now, existing_claim=claim)
            if op["approval_digest"] != _sha(approval):
                raise ExecutionError("approval_stale")
            hold = self._hold(op)
            self._budget(approval, checked, now=now, existing=op)
            next_op = {
                **op,
                "status": "DISPATCHING",
                "updated_at": now.isoformat(),
                "dispatched_at": now.isoformat(),
            }
            guards = [*checked["guards"], (OPERATIONS, key, op, next_op)]
            if hold is not None:
                guards.append((HOLDS, _hold_key(op), hold, hold))
            if claim is not None:
                # Unknown until a terminal receipt; P6 cannot release this target.
                guards.append(
                    (CLAIMS, key, claim, {**claim, "status": "UNKNOWN", "closed_at": now.isoformat()})
                )
            _commit(self.store, guards)
        try:
            self._approved(project, action, content, now, existing_claim=claim)
        except (ValueError, KeyError, TypeError):
            # No adapter invocation has occurred. The marker remains durable
            # and this proven no-effect receipt releases just its own hold.
            return self._reconcile(
                SyntheticReceipt(str(uuid4()), project, action, op["generation"], "PROVEN_NO_EFFECT", 0),
                now=now,
                adapter_result=True,
            )
        try:
            receipt = adapter.execute({**deepcopy(next_op), "content": content})
            if (
                not isinstance(receipt, SyntheticReceipt)
                or receipt.project_id != project
                or receipt.action_id != action
                or receipt.generation != op["generation"]
            ):
                raise ExecutionError("receipt_scope_mismatch")
        except Exception:
            receipt = SyntheticReceipt(str(uuid4()), project, action, op["generation"], "UNKNOWN", None)
        # A malformed/foreign receipt cannot authorize redispatch. The marker
        # and hold remain until an independently reviewed valid receipt arrives.
        return self._reconcile(receipt, now=now, adapter_result=True)

    def execute_autoresearch(self, project_id, action_id, *, content, adapter, now):
        """Fixture AutoResearch entrypoint, with no alternate reserve/dispatch path."""
        approval = self.store.get(APPROVALS, _key(project_id, action_id))
        if not approval or approval["intent"]["source"] != "AUTORESEARCH":
            raise ExecutionError("autoresearch_approval_required")
        self.reserve(project_id, action_id, content=content, now=now)
        return self.dispatch(project_id, action_id, content=content, adapter=adapter, now=now)

    def reconcile(self, receipt: SyntheticReceipt, *, now, reviewer_id=None):
        """A fresh late receipt requires a separate synthetic reviewed proof."""
        return self._reconcile(receipt, now=now, reviewer_id=reviewer_id)

    def _reconcile(self, receipt: SyntheticReceipt, *, now, reviewer_id=None, adapter_result=False):
        """Exactly once; valid late receipt stays attached to its original scope."""
        now = _when(now)
        if not isinstance(receipt, SyntheticReceipt) or receipt.outcome not in {
            "CONFIRMED",
            "PROVEN_NO_EFFECT",
            "UNKNOWN",
        }:
            raise ExecutionError("receipt_required")
        project, action, generation, receipt_id = map(
            _uid, (receipt.project_id, receipt.action_id, receipt.generation, receipt.receipt_id)
        )
        key = _key(project, action)
        cost = None if receipt.internal_cost_micros is None else _amount(receipt.internal_cost_micros)
        if receipt.outcome != "UNKNOWN" and cost is None:
            raise ExecutionError("actual_cost_required")
        payload = {
            "project_id": project,
            "action_id": action,
            "generation": generation,
            "receipt_id": receipt_id,
            "outcome": receipt.outcome,
            "internal_cost_micros": cost,
            "output": receipt.output,
        }
        with growth_balance_budget_lock(self.store):
            op = self.store.get(OPERATIONS, key)
            if not op or op["generation"] != generation:
                raise ExecutionError("receipt_scope_mismatch")
            prior = self.store.get(RECEIPTS, receipt_id)
            if prior is not None:
                if prior["receipt"] != payload:
                    raise ExecutionError("receipt_idempotency_conflict")
                return deepcopy(op)
            if not adapter_result and reviewer_id is None:
                raise ExecutionError("receipt_review_required")
            reviewer = _uid(reviewer_id) if reviewer_id is not None else None
            if op["status"] not in {"DISPATCHING", "UNKNOWN"} or now < _at(op["updated_at"]):
                raise ExecutionError("receipt_not_reconcilable")
            if receipt.output is not None and (
                op["kind"] not in _GENERATION or receipt.outcome != "CONFIRMED"
            ):
                raise ExecutionError("invalid_generation_output")
            if op["kind"] in _GENERATION and receipt.outcome == "CONFIRMED":
                _text(receipt.output)
            actual = op["actual_internal_micros"] if cost is None else cost
            if actual < op["actual_internal_micros"]:
                raise ExecutionError("cost_cannot_decrease")
            hold = self._hold(op)
            next_op = {
                **op,
                "status": receipt.outcome,
                "actual_internal_micros": actual,
                "updated_at": now.isoformat(),
                "last_receipt_id": receipt_id,
            }
            if receipt.output is not None:
                next_op["output"] = receipt.output
            changes = [
                (OPERATIONS, key, op, next_op),
                (
                    RECEIPTS,
                    receipt_id,
                    None,
                    {"receipt": payload, "received_at": now.isoformat(), "reviewer_id": reviewer},
                ),
            ]
            if actual > op["actual_internal_micros"]:
                changes.append(
                    (
                        COSTS,
                        receipt_id,
                        None,
                        {
                            "project_id": project,
                            "product_id": op["product_id"],
                            "action_id": action,
                            "kind": op["kind"],
                            "source": op["source"],
                            "amount_micros": actual - op["actual_internal_micros"],
                            "occurred_at": now.isoformat(),
                            "synthetic": True,
                            "cost_overrun": actual > op["internal_cap_micros"],
                        },
                    )
                )
            if receipt.outcome != "UNKNOWN" and hold is not None:
                changes.append((HOLDS, _hold_key(op), hold, None))
                if receipt.outcome == "CONFIRMED":
                    changes.append(
                        (
                            CHARGES,
                            _hold_key(op),
                            None,
                            {
                                "project_id": project,
                                "charge_key": _charge_key(action),
                                "amount_micros": op["price_micros"],
                                "category": _FEE_CATEGORY,
                                "metadata": {
                                    "p7_synthetic": True,
                                    "action_id": action,
                                    "generation": generation,
                                    "platform": "TELEGRAM",
                                },
                                "created_at": now.isoformat(),
                            },
                        )
                    )
            scope = self.lifecycle._scope(project, now)
            changes.append(scope)
            if op["kind"] == "PUBLISH":
                claim = self.store.get(CLAIMS, key)
                if (
                    not claim
                    or not claim.get("p7_managed")
                    or claim["generation"] != generation
                    or claim["status"] != "UNKNOWN"
                ):
                    raise ExecutionError("claim_unavailable")
                mapped = "SIMULATED_CONFIRMED" if receipt.outcome == "CONFIRMED" else receipt.outcome
                changes.append(
                    (CLAIMS, key, claim, {**claim, "status": mapped, "closed_at": now.isoformat()})
                )
            # An unresolved external-effect simulation remains quarantined.
            binding = self.store.get(BINDINGS, op["native_key"])
            if (
                receipt.outcome == "UNKNOWN"
                and binding
                and _binding_scope(op, binding)
                and binding["status"] not in {"QUARANTINED", "RELEASING"}
            ):
                changes.append(
                    (
                        BINDINGS,
                        op["native_key"],
                        binding,
                        {
                            **binding,
                            "status": "QUARANTINED",
                            "revision": binding["revision"] + 1,
                            "updated_at": now.isoformat(),
                        },
                    )
                )
            _commit(self.store, changes)
            return deepcopy(next_op)

    def cancel(self, project_id, action_id, *, now):
        """Cancel only never-dispatched work. No proof-by-timeout."""
        now = _when(now)
        key = _key(project_id, action_id)
        with growth_balance_budget_lock(self.store):
            op = self.store.get(OPERATIONS, key)
            if not op:
                raise ExecutionError("operation_unavailable")
            if op["status"] == "CANCELLED":
                return deepcopy(op)
            if op["status"] != "RESERVED" or now < _at(op["updated_at"]):
                raise ExecutionError("cannot_cancel_dispatched_work")
            changes = [
                self.lifecycle._scope(op["project_id"], now),
                *cancel_reserved_changes(self.store, op, now),
            ]
            _commit(self.store, changes)
            return self.get(project_id, action_id)


def pending_operations(store, binding):
    return [
        op
        for op in store.list_namespace(OPERATIONS, match={"project_id": binding["project_id"]})
        if _binding_scope(op, binding) and op["status"] in _PENDING
    ]


def cancel_reserved_changes(store, op, now):
    """CAS components for P6's atomic stop. Deletion of an unused hold is safe
    against concurrent wallet readers (it can only increase availability).
    """
    key = _key(op["project_id"], op["action_id"])
    if op["status"] != "RESERVED" or now < _at(op["updated_at"]):
        raise ExecutionError("cannot_cancel_dispatched_work")
    changes = [(OPERATIONS, key, op, {**op, "status": "CANCELLED", "updated_at": now.isoformat()})]
    if op.get("generation_key"):
        gkey = op["generation_key"]
        row = store.get(GENERATION_KEYS, gkey)
        if row != {"operation_key": key}:
            raise ExecutionError("generation_key_unverified")
        changes.append((GENERATION_KEYS, gkey, row, None))
    if op["kind"] == "PUBLISH":
        claim = store.get(CLAIMS, key)
        if not claim or not claim.get("p7_managed") or claim["status"] != "RESERVED":
            raise ExecutionError("claim_unavailable")
        changes.append(
            (CLAIMS, key, claim, {**claim, "status": "PROVEN_NO_EFFECT", "closed_at": now.isoformat()})
        )
    if op["price_micros"]:
        hold_key = _hold_key(op)
        hold = store.get(HOLDS, hold_key)
        if not hold or hold.get("p7_synthetic") is not True or hold["attempts"] != [op["action_id"]]:
            raise ExecutionError("fee_hold_unverified")
        changes.append((HOLDS, hold_key, hold, None))
    return changes


def settled_publication_fees(store, project, claims, price, guards) -> int:
    """Prove a P7 carry from terminal operations, receipts and the original ledger.

    P5-only confirmations have no charge proof. Counting those in a preview
    is conservative, but they cannot be converted into a paid allowance.
    """
    reason = "ALLOCATION_RECONCILIATION_REQUIRED"
    match = {"project_id": project}
    if any(
        row.get("p7_synthetic") or str(row.get("storage_key", "")).startswith(f"{project}:profile-p7:")
        for row in store.list_namespace(HOLDS, match=match)
    ):
        raise ExecutionError(reason)
    managed = [row for row in claims if row.get("p7_managed")]
    by_action = {row["action_id"]: row for row in managed}
    if len(by_action) != len(managed):
        raise ExecutionError(reason)
    charge_count = 0
    if any(row["status"] == "SIMULATED_CONFIRMED" and not row.get("p7_managed") for row in claims):
        raise ExecutionError(reason)
    carried = 0
    for op in store.list_namespace(OPERATIONS, match=match):
        if op.get("status") not in {"CONFIRMED", "PROVEN_NO_EFFECT", "CANCELLED"}:
            raise ExecutionError(reason)
        if op["kind"] != "PUBLISH":
            continue
        action = op["action_id"]
        claim = by_action.pop(action, None)
        confirmed = op["status"] == "CONFIRMED"
        if (
            not claim or op.get("synthetic") is not True
            or any(claim[k] != op[k] for k in (
                "binding_id", "generation", "allocation_revision", "target_key", "slot_at",
                "strategy_id", "strategy_revision", "plan_revision", "native_key", "project_id",
            ))
            or confirmed != (claim["status"] == "SIMULATED_CONFIRMED")
        ):
            raise ExecutionError(reason)
        key = _key(project, action)
        guards.extend([(OPERATIONS, key, op, op), (CLAIMS, key, claim, claim)])
        if op["status"] != "CANCELLED":
            receipt_id = op.get("last_receipt_id")
            record = store.get(RECEIPTS, receipt_id) if receipt_id else None
            receipt = (record or {}).get("receipt") or {}
            if (
                receipt.get("outcome") != op["status"] or receipt.get("receipt_id") != receipt_id
                or any(receipt.get(k) != op[k] for k in ("project_id", "action_id", "generation"))
                or receipt.get("internal_cost_micros") != op["actual_internal_micros"]
                or record.get("received_at") != op["updated_at"] or claim.get("closed_at") != op["updated_at"]
            ):
                raise ExecutionError(reason)
            guards.append((RECEIPTS, receipt_id, record, record))

        charge_key = _hold_key(op)
        charge = store.get(CHARGES, charge_key)
        amount = _amount(op["price_micros"])
        if confirmed and amount != micros(price):
            raise ExecutionError(reason)
        if not confirmed or not amount:
            if charge is not None:
                raise ExecutionError(reason)
            continue
        if (
            not charge or charge.get("project_id") != project or charge.get("amount_micros") != amount
            or charge.get("category") != _FEE_CATEGORY or charge.get("charge_key") != _charge_key(action)
            or (charge.get("metadata") or {}).get("p7_synthetic") is not True
            or charge["metadata"].get("generation") != op["generation"]
            or charge["metadata"].get("action_id") != action
            or charge["metadata"].get("platform") != "TELEGRAM"
            or charge.get("created_at") != op["updated_at"]
        ):
            raise ExecutionError(reason)
        guards.append((CHARGES, charge_key, charge, charge))
        carried += amount
        charge_count += 1
    # Each expected charge was read at its canonical storage key. Count
    # the entire scoped inventory as well to reject orphans and duplicates.
    observed = sum(
        (row.get("metadata") or {}).get("p7_synthetic") is True
        or str(row.get("charge_key", "")).startswith("profile-p7:")
        for row in store.list_namespace(CHARGES, match=match)
    )
    if by_action or observed != charge_count:
        raise ExecutionError(reason)
    return carried
