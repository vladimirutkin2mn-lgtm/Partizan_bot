"""Read-only, product-scoped customer results. No events is unknown, not zero."""

from datetime import UTC, date, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.distribution_analytics_service import DISTRIBUTION_ANALYTICS_EVENT_NAMESPACE
from app.distribution_execution_service import DISTRIBUTION_EXPERIMENT_NAMESPACE
from app.runtime_store import RuntimeStateStore, get_runtime_store


class CustomerGrowthDay(BaseModel):
    day: date
    customers: int = Field(ge=0)


class CustomerGrowthResults(BaseModel):
    measurement_state: Literal["NO_DATA", "OBSERVED"] = "NO_DATA"
    paid_customers: int | None = Field(default=None, ge=0)
    daily_customers: list[CustomerGrowthDay] = Field(default_factory=list)
    customers_by_platform: dict[str, int] = Field(default_factory=dict)
    last_payment_at: datetime | None = None
    as_of: datetime
    timezone: Literal["UTC"] = "UTC"


class CustomerGrowthResultsService:
    def __init__(self, store: RuntimeStateStore | None = None):
        self._store = store or get_runtime_store()

    def for_product(
        self,
        product_id: UUID | None,
        *,
        now: datetime | None = None,
    ) -> CustomerGrowthResults:
        current = now or datetime.now(UTC)
        current = current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)
        empty = CustomerGrowthResults(as_of=current)
        if product_id is None:
            return empty
        payments, last_payment_at = self.first_payments(product_id, current)
        if not payments:
            return empty
        start = current.date() - timedelta(days=6)
        daily = {start + timedelta(days=i): 0 for i in range(7)}
        by_platform: dict[str, int] = {}
        for occurred, _, platform, _ in payments:
            by_platform[platform] = by_platform.get(platform, 0) + 1
            if occurred.date() in daily:
                daily[occurred.date()] += 1
        return CustomerGrowthResults(
            measurement_state="OBSERVED",
            paid_customers=len(payments),
            daily_customers=[CustomerGrowthDay(day=day, customers=count) for day, count in daily.items()],
            customers_by_platform=by_platform,
            last_payment_at=last_payment_at,
            as_of=current,
        )

    def first_payments(self, product_id: UUID, current: datetime) -> tuple[list[tuple], datetime | None]:
        """Internal only: (UTC time, actor, platform, experiment); never serialize actors."""
        # Use saved experiment ownership, including older experiments whose play was
        # replaced. Never trust a product_id supplied in event properties.
        platforms = {
            str(row.get("id")): str(row.get("platform") or "OTHER")
            for row in self._store.list_namespace(DISTRIBUTION_EXPERIMENT_NAMESPACE)
            if str(row.get("product_id")) == str(product_id)
        }
        payments = []
        for row in self._store.list_namespace(DISTRIBUTION_ANALYTICS_EVENT_NAMESPACE):
            experiment = str(row.get("experiment_id"))
            if experiment not in platforms or row.get("event_type") != "PAID":
                continue
            props = row.get("properties", {})
            if not isinstance(props, dict):
                continue
            if (
                props.get("synthetic") is True
                or props.get("test") is True
                or props.get("evidence_kind") in ("SYNTHETIC", "ESTIMATE")
            ):
                continue
            # Anonymous payment events cannot establish unique paying customers.
            actor = str(row.get("actor_id") or "").strip()
            if not actor:
                continue
            try:
                occurred = datetime.fromisoformat(str(row.get("occurred_at")))
                occurred = (
                    occurred.replace(tzinfo=UTC) if occurred.tzinfo is None else occurred.astimezone(UTC)
                )
            except (TypeError, ValueError):
                continue
            if occurred > current:
                continue
            payments.append(
                (occurred, str(row.get("event_id") or ""), actor, platforms[experiment], experiment)
            )
        # One first payment per customer across this product, including repeat
        # purchases and attribution through multiple experiments/channels.
        first_payments = {}
        for occurred, _, actor, platform, experiment in sorted(payments):
            first_payments.setdefault(actor, (occurred, actor, platform, experiment))
        return list(first_payments.values()), max((p[0] for p in payments), default=None)


customer_growth_results_service = CustomerGrowthResultsService()
