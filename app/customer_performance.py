"""Read-only period analysis, reconciled to the same Growth Balance used on Home."""

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.audience_intelligence_service import AUDIENCE_OPPORTUNITY_NAMESPACE
from app.customer_growth_results import CustomerGrowthResultsService
from app.customer_telegram_activity import timestamp
from app.runtime_store import RuntimeStateStore, get_runtime_store


def micros(value: object) -> int | None:
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            return None
        return int((number * 1_000_000).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except (ValueError, ArithmeticError):
        return None


class PerformanceDay(BaseModel):
    day: date
    customers: int | None
    spent_usd: float | None


class PerformanceChannel(BaseModel):
    platform: str
    customers: int | None
    spent_usd: float | None
    cost_per_customer_usd: float | None


class PerformancePublication(BaseModel):
    action_id: str
    platform: str
    title: str
    published_at: datetime
    target_url: str | None = None
    content_text: str | None = None
    customers: int | None


class PerformancePeriod(BaseModel):
    days: Literal[7, 30]
    start: date
    end: date
    payment_state: Literal["NO_DATA", "OBSERVED"]
    spend_state: Literal["OBSERVED", "UNAVAILABLE"]
    customers: int | None
    spent_usd: float | None
    cost_per_customer_usd: float | None
    daily: list[PerformanceDay]
    channels: list[PerformanceChannel]
    unassigned_spend_usd: float | None
    publications: list[PerformancePublication]
    publication_count: int
    publication_customers: int


class CustomerPerformanceView(BaseModel):
    as_of: datetime
    timezone: Literal["UTC"] = "UTC"
    all_time_spent_usd: float | None
    periods: dict[str, PerformancePeriod] = Field(default_factory=dict)


class CustomerPerformanceService:
    def __init__(self, store: RuntimeStateStore | None = None):
        self._store = store or get_runtime_store()

    def for_project(
        self, project_id: UUID, product_id: UUID | None, balance: dict, *, now: datetime | None = None
    ) -> CustomerPerformanceView:
        now = now or datetime.now(UTC)
        now = now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)
        experiments = {
            str(row.get("id")): row
            for row in self._store.list_namespace("distribution_experiment")
            if product_id and str(row.get("product_id")) == str(product_id)
        }
        payments = (
            CustomerGrowthResultsService(self._store).first_payments(product_id, now)[0] if product_id else []
        )
        by_action = {
            str(row.get("action_id")): key for key, row in experiments.items() if row.get("action_id")
        }
        actions = {
            str(row.get("id")): row
            for row in self._store.list_namespace("distribution_action")
            if str(row.get("id")) in by_action
        }
        costs, complete = self._costs(project_id, experiments, by_action, balance, now)
        total = micros(balance.get("used_usd"))
        result = CustomerPerformanceView(
            as_of=now, all_time_spent_usd=total / 1e6 if total is not None else None
        )
        for days in (7, 30):
            start = now.date() - timedelta(days=days - 1)
            period_payments = [p for p in payments if p[0].date() >= start]
            customer_days = Counter(p[0].date() for p in period_payments)
            customers_by_channel = Counter(p[2] for p in period_payments)
            dated_costs = [c for c in costs if c[0].date() >= start]
            spend_days: dict = defaultdict(int)
            spend_channels: dict = defaultdict(int)
            for occurred, platform, amount in dated_costs:
                spend_days[occurred.date()] += amount
                spend_channels[platform] += amount
            count = len(period_payments) if payments else None
            spent = sum(c[2] for c in dated_costs) / 1e6 if complete else None
            platforms = set(customers_by_channel) | {c[1] for c in dated_costs if c[1] != "UNASSIGNED"}
            # Keep historical channel identity even when this period has no payments.
            platforms |= {str(e.get("platform") or "OTHER") for e in experiments.values()}
            channels = []
            for platform in sorted(platforms):
                amount = spend_channels[platform] / 1e6 if complete else None
                n = customers_by_channel[platform] if payments else None
                channels.append(
                    PerformanceChannel(
                        platform=platform,
                        customers=n,
                        spent_usd=amount,
                        cost_per_customer_usd=amount / n if amount is not None and n else None,
                    )
                )
            publications = []
            # Only dated confirmed executions are publications. Never promote drafts
            # or an in-progress/failed receipt to a successful action.
            for action_id, action in actions.items():
                platform = str(action.get("platform") or "OTHER")
                receipt = self._store.get(f"customer_{platform.lower()}_publish_receipt", action_id) or {}
                confirmed = receipt.get("outcome") == "EXECUTED"
                published = timestamp(receipt.get("published_at")) if confirmed else None
                if not receipt and action.get("status") == "EXECUTED":
                    published = timestamp(action.get("executed_at"))
                if not published or published > now or published.date() < start:
                    continue
                opportunity = (
                    self._store.get(AUDIENCE_OPPORTUNITY_NAMESPACE, str(action.get("opportunity_id"))) or {}
                )
                publications.append(
                    PerformancePublication(
                        action_id=action_id,
                        platform=platform,
                        title=str(opportunity.get("title") or f"{platform.title()} publication"),
                        published_at=published,
                        target_url=action.get("target_url"),
                        content_text=action.get("content_text"),
                        customers=sum(
                            1
                            for p in period_payments
                            if p[0] >= published and str(experiments[p[3]].get("action_id")) == action_id
                        )
                        if payments
                        else None,
                    )
                )
            publications.sort(key=lambda row: (row.published_at, row.action_id), reverse=True)
            shown = publications[:200]
            result.periods[str(days)] = PerformancePeriod(
                days=days,
                start=start,
                end=now.date(),
                payment_state="OBSERVED" if payments else "NO_DATA",
                spend_state="OBSERVED" if complete else "UNAVAILABLE",
                customers=count,
                spent_usd=spent,
                cost_per_customer_usd=spent / count if spent is not None and count else None,
                daily=[
                    PerformanceDay(
                        day=start + timedelta(days=i),
                        customers=customer_days[start + timedelta(days=i)] if payments else None,
                        spent_usd=spend_days[start + timedelta(days=i)] / 1e6 if complete else None,
                    )
                    for i in range(days)
                ],
                channels=channels,
                unassigned_spend_usd=spend_channels["UNASSIGNED"] / 1e6 if complete else None,
                publications=shown,
                publication_count=len(publications),
                publication_customers=sum(p.customers or 0 for p in shown),
            )
        return result

    def _costs(self, project_id, experiments, by_action, balance, now):
        """Date only actual entries; cumulative provider snapshots are not daily spend.

        A complete historical reconciliation is required before emitting any period
        total. Management fee is allocated proportionally, with exact micro-USD sum.
        """
        costs, provider = [], []
        complete = True
        for row in self._store.list_namespace("distribution_experiment_spend"):
            exp = experiments.get(str(row.get("experiment_id")))
            if exp is None or row.get("category", "DISTRIBUTION_SPEND") != "DISTRIBUTION_SPEND":
                continue
            if row.get("evidence_kind", "OBSERVED") != "OBSERVED":
                continue
            props = row.get("properties") or {}
            if not isinstance(props, dict) or props.get("synthetic") is True or props.get("test") is True:
                continue
            amount = micros(row.get("amount"))
            occurred = timestamp(row.get("occurred_at"))
            if (
                amount is None
                or not occurred
                or occurred > now
                or props.get("cumulative_projection")
                or props.get("source") == "META_MARKETING_API"
            ):
                complete = False
                continue
            provider.append((occurred, str(exp.get("platform") or "OTHER"), amount))
        provider.sort()
        expected = micros(balance.get("acquisition_spend_usd"))
        fee = micros(balance.get("management_fee_usd"))
        # Issuing records have processing timestamps only, and direct Meta rows
        # contain cumulative reports. Even matching totals cannot establish days.
        if self._store.get("customer_growth_balance_rails", str(project_id)):
            complete = complete and expected == 0
        if any(
            str(r.get("project_id")) == str(project_id) and r.get("spent_cents", 0)
            for r in self._store.list_namespace("meta_direct_billing_budgets")
        ):
            complete = False
        base = sum(row[2] for row in provider)
        if expected is None or fee is None or abs(base - expected) > 5_000:
            complete = False
        if base == 0 and (expected or fee):
            complete = False
        # Allocate the canonical rounded amount and fee proportionally to dated
        # entries. Cumulative integer rounding keeps every share nonnegative and
        # the sum exact, even with many sub-cent provider costs.
        allocated = cumulative = 0
        canonical = (expected or 0) + (fee or 0)
        for occurred, platform, amount in provider:
            cumulative += amount
            next_total = canonical * cumulative // base if base else 0
            costs.append((occurred, platform, next_total - allocated))
            allocated = next_total
        charges_total = 0
        for row in self._store.list_namespace("customer_growth_balance_service_charges"):
            if str(row.get("project_id")) != str(project_id):
                continue
            amount = row.get("amount_micros")
            occurred = timestamp(row.get("created_at"))
            if (
                not isinstance(amount, int)
                or isinstance(amount, bool)
                or amount < 0
                or not occurred
                or occurred > now
            ):
                complete = False
                continue
            charges_total += amount
            meta = row.get("metadata") or {}
            exp_id = by_action.get(str(meta.get("action_id"))) if isinstance(meta, dict) else None
            exp = experiments.get(exp_id) if exp_id else None
            costs.append((occurred, str(exp.get("platform") or "OTHER") if exp else "UNASSIGNED", amount))
        if charges_total != micros(balance.get("execution_fee_usd")):
            complete = False
        total = micros(balance.get("used_usd"))
        if total is None or sum(c[2] for c in costs) != total:
            complete = False
        return costs, complete


customer_performance_service = CustomerPerformanceService()
