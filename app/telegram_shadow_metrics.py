"""Aggregate only confirmed additions and the observed portion of the search costs."""

from decimal import Decimal, localcontext

from pydantic import ValidationError

from app.telegram_shadow_receipts import Receipt

TYPES = ("channels", "groups", "communities")
SOURCES = ("native_requests", "similar_requests", "tgstat_requests", "paid_requests")


def _number(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def growth_fields(row):
    fields = {name: _number(row.get(name)) for name in TYPES}
    try:
        fields["receipt"] = Receipt.model_validate(row.get("receipt")).model_dump()
    except ValidationError:
        fields["receipt"] = None
    return fields


def _total(rows, field):
    values = [row[field] for row in rows if row.get(field) is not None]
    return {"sum": sum(values) if values else None, "observed": len(values)}


def _decimal(value):
    return format(value.normalize(), "f") if value else "0"


def growth_summary(rows, flood):
    searches = [r for r in rows if r["stage"] == "ADAPTIVE"]
    facts = [r.get("receipt") or {} for r in searches]
    totals = {key: _total(searches, key) for key in TYPES}
    calls = {key: _total(facts, key) for key in SOURCES}
    seen = _total(facts, "window_llm_observed")
    priced = _total(facts, "window_llm_priced")
    estimates = [Decimal(r["window_llm_estimated_usd"]) for r in facts if r.get("window_llm_estimated_usd")]
    ratio = None
    with localcontext() as ctx:
        ctx.prec = 48
        amount = sum(estimates, Decimal(0))
        # A window estimate is not an invoice. Never extrapolate missing or unpriced responses.
        if (totals["communities"]["sum"] and all(r.get("complete") is True for r in searches)
                and len(estimates) == len(searches)
                and all(r.get("window_llm_observed")
                        and r["window_llm_observed"] == r.get("window_llm_priced")
                        for r in facts)):
            ctx.prec = 8
            ratio = _decimal(amount / totals["communities"]["sum"])
        ctx.prec = 48
        subtotal = _decimal(amount) if estimates else None
    waits = flood if isinstance(flood, dict) else {}
    return {
        "searches": len(searches), "complete": sum(r.get("complete") is True for r in searches),
        "additions": totals, "requests": calls,
        "shared_flood_wait": {
            **{k: _number(waits.get(k)) for k in ("samples", "events", "starts", "seconds")},
            **({"partial": True} if waits.get("partial") is True else {}),
        },
        "cost": {
            "llm_responses": seen["sum"], "priced_responses": priced["sum"],
            "windows_priced": len(estimates), "window_llm_estimated_usd": subtotal,
            "window_llm_estimated_per_community_usd": ratio,
            "actual_billed_usd": None, "actual_cost_per_community_usd": None,
        },
    }
