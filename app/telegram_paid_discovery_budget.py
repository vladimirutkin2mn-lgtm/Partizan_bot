"""Fail-closed operator-estimated Telegram web budget with atomic monthly slots.

These reservations are NOT a claim about the provider's actual dollar charge.
OpenAI usage may report internal web calls and tokens but no final billed USD.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal, DecimalException, Inexact, InvalidOperation, localcontext
from uuid import UUID

from app.openai_usage import capture_openai_usage_rows, summarize_openai_usage
from app.runtime_store import RuntimeStateStore
from app.search import SearchProvider

TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE = "telegram_paid_discovery_daily_claim"
TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE = "telegram_paid_discovery_month_slot"
TELEGRAM_PAID_DISCOVERY_DENIAL_NAMESPACE = "telegram_paid_discovery_denial"


def _positive_amount(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return amount if amount.is_finite() and amount > 0 else None


class _PaidTelegramDiscoveryBudgetProvider:
    """Reserve 1 daily query and 1 monthly price-envelope slot before sending.

    The single daily claim is preserved across errors. Monthly reservations
    form an append-only sequence. A worker that loses an insert must include
    the winning reservation before it can claim the next slot.
    """

    def __init__(
        self,
        delegate: SearchProvider,
        store: RuntimeStateStore,
        product_id: object,
        *,
        monthly_budget_usd: object = None,
        query_reservation_usd: object = None,
        pilot_project_id: str | UUID | None = None,
        now=None,
    ):
        self._delegate = delegate
        self._store = store
        self._product_id = str(product_id)
        self._monthly_budget = _positive_amount(monthly_budget_usd)
        self._query_reservation = _positive_amount(query_reservation_usd)
        self._pilot_project_id = pilot_project_id
        self._now = now or (lambda: datetime.now(UTC))
        self.last_paid_status = "NOT_ATTEMPTED"

    def _deny(self, reason: str, *, at: datetime) -> None:
        self.last_paid_status = reason
        key = f"{self._product_id}:{at.date().isoformat()}"
        self._store.put(
            TELEGRAM_PAID_DISCOVERY_DENIAL_NAMESPACE,
            key,
            {
                "product_id": self._product_id,
                "attempted_at": at.isoformat(),
                "status": reason,
                "actual_billed_cost_usd": None,
            },
        )

    @staticmethod
    def _query_key(query: str) -> str:
        return hashlib.sha256(" ".join(query.casefold().split()).encode()).hexdigest()

    def select_query(self, queries: list[str]) -> str | None:
        """Prefer the least recently attempted query. The day claim still owns concurrency."""
        if not queries:
            return None
        at = self._utc_now()
        if self._store.get(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE, self._day_key(at)):
            self.last_paid_status = "DAILY_QUERY_LIMIT"
            return None
        attempted: dict[str, str] = {}
        for claim in self._store.list_namespace(
            TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE, match={"product_id": self._product_id},
        ):
            if claim.get("status") not in {"REQUEST_STARTED", "PROVIDER_FAILED_CHARGE_UNKNOWN",
                                          "COMPLETED_BILLING_UNKNOWN"}:
                continue
            key = claim.get("query_key") or self._query_key(str(claim.get("query") or ""))
            attempted[key] = max(attempted.get(key, ""), str(claim.get("claimed_at") or ""))
        return min(queries, key=lambda query: attempted.get(self._query_key(query), ""))

    def _day_key(self, at: datetime) -> str:
        return f"{self._product_id}:{at.date().isoformat()}"

    def _utc_now(self) -> datetime:
        at = self._now()
        return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)

    def _project_allowed(self, at: datetime) -> bool:
        """A project restriction can only narrow existing search permissions."""
        if self._pilot_project_id in (None, ""):
            return True
        from app.customer_live_opportunities import CUSTOMER_PROJECT_NAMESPACE
        from app.telegram_search_requests import TelegramSearchRequests

        try:
            project_id = UUID(str(self._pilot_project_id))
            product_id = UUID(self._product_id)
        except ValueError:
            return False
        project = self._store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) or {}
        if project.get("id") != str(project_id) or project.get("product_id") != self._product_id:
            return False
        return TelegramSearchRequests(self._store).discovery_allowed(project_id, product_id, now=at)

    def _reserve_month_slot(self, at: datetime, day_key: str) -> str | None:
        # The configured estimate may change during a month. Charge each occupied
        # slot at its original estimate, including failures with unknown billing.
        prefix = f"{self._product_id}:{at.year:04d}-{at.month:02d}"
        namespace = TELEGRAM_PAID_DISCOVERY_MONTHLY_SLOT_NAMESPACE
        proposed = self._query_reservation
        with localcontext() as context:
            context.traps[Inexact] = True
            for slot in range(31):
                if proposed > self._monthly_budget:
                    break
                key = f"{prefix}:{slot:02d}"
                previous = self._store.get(namespace, key)
                if previous is None:
                    if self._store.put_if_absent(namespace, key, {
                        "id": key,
                        "product_id": self._product_id,
                        "claimed_at": at.isoformat(),
                        "day_key": day_key,
                        "reserved_usd": str(self._query_reservation),
                        "actual_billed_cost_usd": None,
                        "pricing_status": "OPERATOR_ESTIMATE_ONLY",
                        "status": "RESERVED",
                    }):
                        return key
                    previous = self._store.get(namespace, key)
                if (
                    not previous or previous.get("id") != key
                    or previous.get("product_id") != self._product_id
                ):
                    break
                amount = _positive_amount(previous.get("reserved_usd"))
                if amount is None:
                    break
                try:
                    proposed += amount
                except DecimalException:
                    # Never round down a reservation to fit the remaining budget.
                    break
        return None

    async def search(self, discovery_query, limit: int = 5):
        query = str(getattr(discovery_query, "query", "") or "")
        if "site:t.me" not in query.casefold():
            return await self._delegate.search(discovery_query, limit=limit)

        at = self._utc_now()
        if not self._project_allowed(at):
            self._deny("PAID_PROJECT_NOT_ALLOWED", at=at)
            return []
        if self._monthly_budget is None or self._query_reservation is None:
            self._deny("COST_ENVELOPE_NOT_CONFIGURED", at=at)
            return []
        if self._query_reservation > self._monthly_budget:
            self._deny("MONTHLY_BUDGET_INSUFFICIENT", at=at)
            return []

        # At most one slot per UTC day and at most 31 per month. The legacy
        # per-day claim key stays stable across deployments and adaptive rounds.
        day_key = self._day_key(at)
        day_claim = {
            "product_id": self._product_id,
            "claimed_at": at.isoformat(),
            "query": query[:500],
            "query_key": self._query_key(query),
            "maximum_paid_queries": 1,
            "estimated_cost_reservation_usd": str(self._query_reservation),
            "monthly_budget_usd": str(self._monthly_budget),
            "actual_billed_cost_usd": None,
            "status": "RESERVING",
        }
        if not self._store.put_if_absent(
            TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE, day_key, day_claim
        ):
            self.last_paid_status = "DAILY_QUERY_LIMIT"
            return []

        month_key = self._reserve_month_slot(at, day_key)
        if month_key is None:
            day_claim["status"] = "MONTHLY_BUDGET_EXHAUSTED"
            self._store.put(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE, day_key, day_claim)
            self._deny("MONTHLY_BUDGET_EXHAUSTED", at=at)
            return []

        day_claim["monthly_slot_id"] = month_key
        day_claim["status"] = "REQUEST_STARTED"
        self._store.put(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE, day_key, day_claim)
        usage_rows: list[dict] = []
        try:
            with capture_openai_usage_rows(
                usage_rows, task="telegram_paid_discovery", product_id=self._product_id
            ):
                results = await self._delegate.search(discovery_query, limit=limit)
        except Exception as exc:
            day_claim["status"] = "PROVIDER_FAILED_CHARGE_UNKNOWN"
            day_claim["error_type"] = type(exc).__name__
            self._store.put(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE, day_key, day_claim)
            self.last_paid_status = day_claim["status"]
            raise

        usage = summarize_openai_usage(usage_rows)
        day_claim.update(
            {
                "status": "COMPLETED_BILLING_UNKNOWN",
                "usage_status": "OBSERVED" if usage_rows else "NOT_REPORTED",
                "usage": usage,
                "actual_billed_cost_usd": None,
            }
        )
        self._store.put(TELEGRAM_PAID_DISCOVERY_CLAIM_NAMESPACE, day_key, day_claim)
        self.last_paid_status = day_claim["status"]
        return results
