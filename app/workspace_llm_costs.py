"""Prospective, operator-only OpenAI cost evidence for a scoped workspace pilot."""

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from hashlib import sha256
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from app.config import Settings
from app.runtime_store import RuntimeStateStore, get_runtime_store

TaskCategory = Literal["DISCOVERY", "AUDIENCE", "DRAFTING", "OTHER"]
_TASK_CATEGORIES: dict[str, TaskCategory] = {
    "audience_discovery": "DISCOVERY",
    "telegram_paid_discovery": "DISCOVERY",
    "selected_channel_research": "DISCOVERY",
    "broad_research": "DISCOVERY",
    "opportunity_enrichment": "DISCOVERY",
    "telegram_audience_fit": "AUDIENCE",
    "icp_generation": "AUDIENCE",
    "action_auto_prepare": "DRAFTING",
    "action_variant_draft": "DRAFTING",
    "starting_move_draft": "DRAFTING",
}
_TASK_ORDER: tuple[TaskCategory, ...] = ("DISCOVERY", "AUDIENCE", "DRAFTING", "OTHER")
_MILLION = Decimal(1_000_000)
_RATE_FIELDS = (
    "input_per_million", "cached_input_per_million", "output_per_million", "web_search_per_call",
)
_CACHE_WRITE_RATE_FIELDS = ("cache_write_30m_per_million", "cache_write_12h_per_million")
# The standard models covered by the pilot can write cached input at 1,024 tokens.
_MIN_CACHEABLE_INPUT_TOKENS = 1_024


class _CostTotals(BaseModel):
    request_count: int
    priced_request_count: int
    # A subtotal of priced responses, potentially partial; null when none were priced.
    estimated_cost_usd: float | None


class WorkspaceLlmCostTask(_CostTotals):
    task: TaskCategory


class WorkspaceLlmCostDay(_CostTotals):
    day: date
    by_task: list[WorkspaceLlmCostTask]


class WorkspaceLlmCostPeriod(_CostTotals):
    days: Literal[7, 30]
    start: date
    end: date
    daily: list[WorkspaceLlmCostDay]


class WorkspaceLlmCostsView(BaseModel):
    timezone: Literal["UTC"] = "UTC"
    periods: dict[str, WorkspaceLlmCostPeriod]


@dataclass(frozen=True)
class _UnitRates:
    input_per_million: Decimal
    cached_input_per_million: Decimal
    output_per_million: Decimal
    web_search_per_call: Decimal
    max_input_tokens: int | None
    cache_write_30m_per_million: Decimal | None = None
    cache_write_12h_per_million: Decimal | None = None


def _label(value: object) -> str | None:
    return (
        value
        if isinstance(value, str) and 0 < len(value) <= 160 and value == value.strip() and value.isprintable()
        else None
    )


def _nonnegative_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
        return None
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    # Leave headroom for sums and avoid converting a positive USD amount to zero.
    if amount and not -80 <= amount.adjusted() <= 100:
        return None
    return amount


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _unit_rate(value: object) -> Decimal | None:
    rate = _nonnegative_decimal(value)
    if rate and not -30 <= rate.adjusted() <= 20:
        return None
    return rate


@lru_cache(maxsize=8)
def _price_book(raw: str) -> tuple[str | None, dict[tuple[str, str], _UnitRates]]:
    try:
        book = json.loads(raw, parse_float=Decimal)
    except (ValueError, TypeError, InvalidOperation):
        return None, {}
    if not isinstance(book, dict):
        return None, {}
    version = _label(book.get("version"))
    models = book.get("models")
    if not version or not isinstance(models, dict):
        return None, {}

    rates = {}
    for model, tiers in models.items():
        if not _label(model) or not isinstance(tiers, dict):
            continue
        for tier, tariff in tiers.items():
            if not _label(tier) or not isinstance(tariff, dict):
                continue
            fields = tuple(_unit_rate(tariff.get(field)) for field in _RATE_FIELDS)
            if any(value is None for value in fields):
                continue
            cache_write_30m, cache_write_12h = (
                _unit_rate(tariff.get(field)) for field in _CACHE_WRITE_RATE_FIELDS
            )
            if any(field in tariff for field in _CACHE_WRITE_RATE_FIELDS) and (
                cache_write_30m is None or cache_write_12h is None
            ):
                continue
            maximum = _count(tariff.get("max_input_tokens"))
            if "max_input_tokens" in tariff and not maximum:
                continue
            rates[model, tier] = _UnitRates(
                *fields, max_input_tokens=maximum,
                cache_write_30m_per_million=cache_write_30m,
                cache_write_12h_per_million=cache_write_12h,
            )
    return version, rates


def workspace_llm_costs_enabled(project_id: UUID, settings: Settings) -> bool:
    """Require an explicit pilot project and operator account before capture or reads."""
    return (
        settings.workspace_llm_cost_project_id == project_id
        and settings.workspace_llm_cost_operator_account_id is not None
    )


def _utc(now: datetime | None) -> datetime:
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        return current.replace(tzinfo=UTC)
    return current.astimezone(UTC)


def _response_time(value: object, now: datetime) -> datetime:
    if type(value) in (int, float):
        try:
            observed = datetime.fromtimestamp(value, UTC)
        except (OverflowError, OSError, ValueError):
            pass
        else:
            if 0 < value and observed <= now:
                return observed
    return now


def _day_namespace(project_id: UUID, day: date) -> str:
    return f"workspace_llm_cost:{project_id}:{day.isoformat()}"


def _estimated_cost(
    rates: _UnitRates | None,
    input_tokens: int | None,
    cached_tokens: int | None,
    output_tokens: int | None,
    web_calls: int | None,
    *,
    cache_write_tokens: object = None,
    cache_write_30m_tokens: object = None,
    cache_write_12h_tokens: object = None,
) -> Decimal | None:
    if rates is None or input_tokens is None or output_tokens is None or web_calls is None:
        return None
    if rates.max_input_tokens is not None and input_tokens > rates.max_input_tokens:
        return None
    if cached_tokens is None:
        if input_tokens and rates.input_per_million != rates.cached_input_per_million:
            return None
        cached_tokens = 0
    writes = _count(cache_write_tokens)
    writes_30m = _count(cache_write_30m_tokens)
    writes_12h = _count(cache_write_12h_tokens)
    if any(raw is not None and parsed is None for raw, parsed in (
        (cache_write_tokens, writes),
        (cache_write_30m_tokens, writes_30m),
        (cache_write_12h_tokens, writes_12h),
    )):
        return None
    if writes is None and rates.cache_write_30m_per_million is not None and (
        input_tokens >= _MIN_CACHEABLE_INPUT_TOKENS
    ):
        return None
    writes = writes or 0
    if cached_tokens + writes > input_tokens:
        return None
    write_cost = Decimal(0)
    if writes:
        if (
            writes_30m is None or writes_12h is None or writes_30m + writes_12h != writes
            or rates.cache_write_30m_per_million is None or rates.cache_write_12h_per_million is None
        ):
            return None
        write_cost = (
            writes_30m * rates.cache_write_30m_per_million
            + writes_12h * rates.cache_write_12h_per_million
        )
    elif writes_30m or writes_12h:
        return None
    # Reported output includes reasoning. Cache reads and each write lifetime are
    # disjoint portions of reported input, so subtract them from ordinary input.
    return (
        (input_tokens - cached_tokens - writes) * rates.input_per_million
        + cached_tokens * rates.cached_input_per_million
        + write_cost
        + output_tokens * rates.output_per_million
    ) / _MILLION + web_calls * rates.web_search_per_call


def price_openai_response(payload: dict, *, settings: Settings) -> dict:
    """Return response-level measurements without attributing or recording any spend."""
    # Price the actual returned model/tier, never the requested alias or a fallback.
    model = _label(payload.get("response_model"))
    tier = _label(payload.get("service_tier"))
    input_tokens = _count(payload.get("input_tokens"))
    cached_tokens = _count(payload.get("cached_input_tokens"))
    output_tokens = _count(payload.get("output_tokens"))
    web_calls = _count(payload.get("web_search_calls"))
    version, rates = _price_book(settings.workspace_llm_cost_tariffs_json)
    amount = None
    if model is not None and tier is not None and payload.get("unsupported_usage") is not True and (
        cached_tokens is not None or payload.get("cached_input_tokens") is None
    ):
        amount = _estimated_cost(
            rates.get((model, tier)), input_tokens, cached_tokens, output_tokens, web_calls,
            cache_write_tokens=payload.get("cache_write_tokens"),
            cache_write_30m_tokens=payload.get("cache_write_30m_tokens"),
            cache_write_12h_tokens=payload.get("cache_write_12h_tokens"),
        )
    return {
        "model": model,
        "service_tier": tier,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_tokens,
        "cache_write_tokens": _count(payload.get("cache_write_tokens")),
        "cache_write_30m_tokens": _count(payload.get("cache_write_30m_tokens")),
        "cache_write_12h_tokens": _count(payload.get("cache_write_12h_tokens")),
        "output_tokens": output_tokens,
        "web_search_calls": web_calls,
        "tariff_version": version if amount is not None else None,
        "estimated_cost_usd": str(amount) if amount is not None else None,
    }


def record_openai_response(
    project_id: UUID,
    payload: dict,
    *,
    settings: Settings,
    now: datetime | None = None,
    store: RuntimeStateStore | None = None,
) -> bool:
    """Record only attributed responses, once per provider response and UTC day.

    Store an immutable estimate using the configured price version at capture time.
    Incomplete/failed provider responses with observed usage can still incur costs;
    missing response IDs and requests without a response are not observed here.
    """
    if not workspace_llm_costs_enabled(project_id, settings):
        return False
    response_id = _label(payload.get("response_id"))
    if response_id is None:
        return False
    response_key = sha256(f"openai:{response_id}".encode()).hexdigest()
    observed_at = _response_time(payload.get("provider_created_at"), _utc(now))
    category = _TASK_CATEGORIES.get(_label(payload.get("task")) or "", "OTHER")
    return (store or get_runtime_store()).put_if_absent(
        _day_namespace(project_id, observed_at.date()),
        response_key,
        {
            "project_id": str(project_id),
            "response_key": response_key,
            "observed_at": observed_at.isoformat(),
            "task": category,
            **price_openai_response(payload, settings=settings),
        },
    )


@dataclass
class _Accumulator:
    request_count: int = 0
    priced_request_count: int = 0
    amount: Decimal = Decimal(0)

    def add(self, amount: Decimal | None) -> None:
        self.request_count += 1
        if amount is not None:
            self.priced_request_count += 1
            self.amount += amount

    def merge(self, other: "_Accumulator") -> None:
        self.request_count += other.request_count
        self.priced_request_count += other.priced_request_count
        self.amount += other.amount

    def view(self) -> dict:
        return {
            "request_count": self.request_count,
            "priced_request_count": self.priced_request_count,
            "estimated_cost_usd": float(self.amount) if self.priced_request_count else None,
        }


def _matches_day(row: dict, project_id: UUID, day: date, now: datetime) -> bool:
    if row.get("project_id") != str(project_id):
        return False
    try:
        observed = datetime.fromisoformat(row.get("observed_at", ""))
    except (ValueError, TypeError, OverflowError):
        return False
    return observed.tzinfo is not None and observed.astimezone(UTC).date() == day and observed <= now


def workspace_llm_costs(
    project_id: UUID, *, now: datetime | None = None, store: RuntimeStateStore | None = None,
) -> WorkspaceLlmCostsView:
    """Read only the requested project's last 30 UTC days; no prices are recalculated."""
    current = _utc(now)
    end = current.date()
    runtime = store or get_runtime_store()
    seen_responses = set()
    daily: list[WorkspaceLlmCostDay] = []
    daily_totals: list[_Accumulator] = []
    for offset in range(29, -1, -1):
        day = end - timedelta(days=offset)
        totals = _Accumulator()
        by_task: dict[TaskCategory, _Accumulator] = defaultdict(_Accumulator)
        for row in runtime.list_namespace(_day_namespace(project_id, day)):
            # A response with no provider timestamp might be logged twice across
            # UTC midnight. Don't double count duplicate IDs in either rollup.
            key = _label(row.get("response_key"))
            if not key or key in seen_responses or not _matches_day(row, project_id, day, current):
                continue
            seen_responses.add(key)
            amount = _nonnegative_decimal(row.get("estimated_cost_usd"))
            category = row.get("task")
            totals.add(amount)
            by_task[category if category in _TASK_ORDER else "OTHER"].add(amount)
        daily_totals.append(totals)
        daily.append(
            WorkspaceLlmCostDay(
                day=day, **totals.view(),
                by_task=[
                    WorkspaceLlmCostTask(task=task, **by_task[task].view())
                    for task in _TASK_ORDER if task in by_task
                ],
            )
        )

    def period(days: Literal[7, 30]) -> WorkspaceLlmCostPeriod:
        totals = _Accumulator()
        for day_total in daily_totals[-days:]:
            totals.merge(day_total)
        return WorkspaceLlmCostPeriod(
            days=days, start=daily[-days].day, end=end, daily=daily[-days:], **totals.view(),
        )

    return WorkspaceLlmCostsView(periods={"7": period(7), "30": period(30)})
