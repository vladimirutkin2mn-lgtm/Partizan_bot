"""Compare immutable P2 inputs with audited synthetic placement progress."""

from decimal import Decimal


def isolated_execution(store):
    return store.ephemeral is True or getattr(store, "synthetic_execution_isolated", False) is True


def normalize_settled_progress(store, plan, fresh, serialized, guards):
    """Normalize only verified changes in a temporary comparison, never the saved version."""
    saved = plan["payload"]["snapshot"]
    if _settled_plan_progress(store, plan, fresh, saved, guards):
        pin_obligations(serialized, saved)


def pin_obligations(serialized, saved):
    if "prior_placements" in saved:
        serialized["prior_placements"] = saved["prior_placements"]
    else:
        serialized.pop("prior_placements", None)
    serialized["wallet"] = saved["wallet"]
    serialized["facts"]["observed_telegram_execution_fees_usd"] = saved["facts"][
        "observed_telegram_execution_fees_usd"
    ]


def _settled_plan_progress(store, plan, fresh, saved, guards):
    """Accept only exact settlement of the same isolated placement plan.

    No production store, new plan, change of tariff or unrelated wallet
    movement is eligible. P5 still requires a fresh reviewed calendar.
    """
    if (
        not isolated_execution(store)
        or fresh.goal_event is not None or not fresh.prior_placements or saved.get("prior_placements")
        or fresh.planning.fixed_cost_usd != 0 or fresh.planning.price_per_action_usd is None
        or fresh.wallet.reconciliation_required is not False
        or "managed_forecast_only" in fresh.diagnostics
    ):
        return False
    from app.project_profile_assignments import CLAIMS
    from app.project_profile_execution import settled_publication_fees

    project = fresh.project_id
    claims = store.list_namespace(CLAIMS, match={"project_id": project})
    active = [row for row in claims if row.get("status") != "PROVEN_NO_EFFECT"]
    if len(active) != fresh.prior_placements or any(
        row.get("plan_revision") != plan["revision"] or row.get("status") != "SIMULATED_CONFIRMED"
        or not row.get("p7_managed") for row in active
    ):
        return False
    try:
        delta = Decimal(settled_publication_fees(
            store, project, claims, fresh.planning.price_per_action_usd, guards,
        )) / 1_000_000
        old, wallet = saved["wallet"], fresh.wallet
        return (
            wallet.funded_usd == Decimal(old["funded_usd"])
            and wallet.reserved_usd == Decimal(old["reserved_usd"])
            and wallet.used_usd == Decimal(old["used_usd"]) + delta
            and wallet.available_usd == Decimal(old["available_usd"]) - delta
            and wallet.spendable_usd == Decimal(old["spendable_usd"]) - delta
            and (wallet.launch_limit_usd == (
                Decimal(old["launch_limit_usd"]) if old["launch_limit_usd"] is not None else None
            ))
            and (wallet.launch_limit_usd is None or (
                wallet.launch_limit_remaining_usd == Decimal(old["launch_limit_remaining_usd"]) - delta
            ))
            and old["reconciliation_required"] is False
            and fresh.facts.observed_telegram_execution_fees_usd
            == Decimal(saved["facts"]["observed_telegram_execution_fees_usd"]) + delta
        )
    except (ValueError, ArithmeticError, TypeError, KeyError):
        return False
