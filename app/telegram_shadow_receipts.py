"""Read evidence for one scheduled refresh. No provider, reservations or latest-run pointers."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings
from app.telegram_discovery_stage_queue import (
    TELEGRAM_DISCOVERY_STAGE_NAMESPACE,
    TELEGRAM_DISCOVERY_STAGES,
    TERMINAL_STATUSES,
)
from app.telegram_discovery_strategy import MAX_ADAPTIVE_DISCOVERY_ROUNDS
from app.workspace_llm_costs import (
    _day_namespace,
    _label,
    _nonnegative_decimal,
    workspace_llm_costs_enabled,
)

_Count = Annotated[int, Field(ge=0, le=MAX_ADAPTIVE_DISCOVERY_ROUNDS)]
_Responses = Annotated[int, Field(ge=0, lt=2**53)]
_Amount = Annotated[str, Field(max_length=32, pattern=r"^(0|[1-9][0-9]*)(\.[0-9]+)?$")]


class Receipt(BaseModel):
    """Confirmed source calls and a separate, potentially partial project-window estimate."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    expected_rounds: _Count | None = None
    receipt_rounds: _Count | None = None
    native_requests: _Count | None = None
    similar_requests: _Count | None = None
    tgstat_requests: _Count | None = None
    paid_requests: _Count | None = None
    window_llm_observed: _Responses | None = None
    window_llm_priced: _Responses | None = None
    window_llm_estimated_usd: _Amount | None = None
    actual_billed_usd: None = None


def _time(stamp):
    try:
        dt = datetime.fromisoformat(stamp)
        return dt.astimezone(UTC) if dt.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _stages(store, product, run_id, start, end):
    rows = store.list_namespace(
        TELEGRAM_DISCOVERY_STAGE_NAMESPACE, match={"product_id": product, "run_id": run_id},
    )
    if len(rows) != len(TELEGRAM_DISCOVERY_STAGES):
        return None
    stages = {}
    anchor = None
    for row in rows:
        stage = row.get("stage")
        at, finish = _time(row.get("started_at")), _time(row.get("finished_at"))
        if (
            stage not in TELEGRAM_DISCOVERY_STAGES or stage in stages
            or row.get("id") != f"{product}:{run_id}:{stage}"
            or row.get("product_id") != product or row.get("run_id") != run_id
            or row.get("status") not in TERMINAL_STATUSES
            or not at or not finish or not start <= at <= finish <= end
            or (anchor is not None and anchor != at)
            or row.get("reason") == "PERIODIC_PROSPECTING"
        ):
            return None
        anchor = at
        stages[stage] = row
    return stages


def _telegram(row):
    # A saved term on a failed stage alone is not proof of dispatch. The
    # connector can fail on session setup before contacts.Search is reached.
    status, reason = row["status"], row.get("reason")
    if row.get("source") == "TELEGRAM_SIMILAR":
        sent = row.get("recommendation_requested")
        return 0, int(sent) if type(sent) is bool else None
    if row.get("source") != "TELETHON_NATIVE":
        return None, None
    if _label(row.get("query")):
        if status in ("COMPLETED", "NO_FIT", "STAGED_UNVERIFIED") or type(row.get("inspected_count")) is int:
            return 1, 0
        return None, 0
    if status.startswith("SKIPPED_") or status == "DEFERRED_COOLDOWN" or (
        status == "DEFERRED_RATE_LIMIT" and reason == "TELEGRAM_FLOOD_WAIT"
    ):
        return 0, 0
    return None, 0


def _catalog(row):
    if row.get("source") != "TGSTAT_PUBLIC":
        return None
    # NO_NEW_COMMUNITIES does issue a request despite SKIPPED_NO_CANDIDATES.
    # A cached success or an old HTTP code attached to NOT_DUE does not.
    status, reason = row["status"], row.get("reason")
    if status == "DEFERRED_COOLDOWN":
        return 0
    if reason in (
        "STAGED_UNVERIFIED", "NO_NEW_COMMUNITIES", "SOURCE_THROTTLED",
        "TGSTAT_HTTP_403", "TGSTAT_HTTP_429", "TGSTAT_HTTP_503", "SOURCE_HTTP_ERROR",
        "FORMAT_UNKNOWN", "RESPONSE_TOO_LARGE", "NO_VALID_COMMUNITIES", "SOURCE_UNAVAILABLE",
        "RETRYABLE_FAILED",
    ):
        return 1
    if status.startswith("SKIPPED_") or reason == "NO_PRODUCT":
        return 0
    return None


def _paid(row):
    if row.get("source") != "OPENAI_WEB":
        return None
    if row.get("reason") in ("COMPLETED_BILLING_UNKNOWN", "PROVIDER_FAILED_CHARGE_UNKNOWN"):
        return 1
    if row["status"].startswith("SKIPPED_") or row["status"] in (
        "BLOCKED", "BUDGET_EXHAUSTED", "DEFERRED_COOLDOWN", "NOT_APPLICABLE",
    ):
        return 0
    return None


def _requests(store, product, record, start, end):
    expected = record.get("adaptive_discovery_rounds")
    ids = record.get("telegram_round_ids")
    if type(expected) is not int or not 1 <= expected <= MAX_ADAPTIVE_DISCOVERY_ROUNDS:
        return {}
    result = {"expected_rounds": expected}
    if (not isinstance(ids, list) or len(ids) > expected
            or not all(_label(key) for key in ids) or len(set(ids)) != len(ids)):
        return result
    rounds = [s for key in ids if (s := _stages(store, product, key, start, end))]
    result["receipt_rounds"] = len(rounds)
    # Pruned or missing checkpoints do not establish a total for the search.
    if len(rounds) == expected:
        facts = [
            (*_telegram(s["native"]), _catalog(s["catalog"]), _paid(s["paid"]))
            for s in rounds
        ]
        names = ("native_requests", "similar_requests", "tgstat_requests", "paid_requests")
        for key, counts in zip(names, zip(*facts, strict=True), strict=True):
            result[key] = sum(counts) if None not in counts else None
    return result


def costs_allowed(store, product, project) -> bool:
    settings = get_settings()
    if not workspace_llm_costs_enabled(UUID(project), settings):
        return False
    owner = store.get("customer_acquisition_projects", project) or {}
    return bool(
        owner.get("id") == project and owner.get("product_id") == product and not owner.get("deleted_at")
        and owner.get("customer_account_id") == str(settings.workspace_llm_cost_operator_account_id)
    )


def _window(store, product, project, start, end):
    # Response IDs are unique across UTC days. The pilot stores an immutable
    # estimate per response, never an invoice or a join key to the search.
    if end - start > timedelta(days=1) or not costs_allowed(store, product, project):
        return {}
    seen, amounts = set(), []
    for day in sorted({start.date(), end.date()}):
        for row in store.list_namespace(_day_namespace(UUID(project), day)):
            key, at = _label(row.get("response_key")), _time(row.get("observed_at"))
            if (not key or key in seen or row.get("project_id") != project
                    or not at or at.date() != day or not start <= at <= end
                    or row.get("task") not in ("DISCOVERY", "AUDIENCE")):
                continue
            seen.add(key)
            amount = _nonnegative_decimal(row.get("estimated_cost_usd"))
            if amount is not None:
                amounts.append(amount)
    if not seen:
        return {}
    result = {"window_llm_observed": len(seen), "window_llm_priced": len(amounts)}
    if amounts:
        with localcontext() as ctx:
            ctx.prec = 64
            subtotal = sum(amounts, Decimal(0))
            value = format(subtotal.normalize(), "f") if subtotal else "0"
        if len(value) <= 32:
            result["window_llm_estimated_usd"] = value
    return result


def search_receipts(store, *, product, project, record, started, completed) -> dict:
    """Called under the observer's verified project binding, after a successful refresh."""
    if (
        not started.tzinfo or not completed.tzinfo or completed < started
        or record.get("status") != "REFRESHED" or record.get("manual_search")
        or record.get("product_id") != product or record.get("telegram_preflight_project_id") != project
        or _time(record.get("attempted_at")) != started or _time(record.get("last_success_at")) != completed
    ):
        return Receipt().model_dump()
    start, end = started.astimezone(UTC), completed.astimezone(UTC)
    return Receipt(
        **_requests(store, product, record, start, end),
        **_window(store, product, project, start, end),
    ).model_dump()
