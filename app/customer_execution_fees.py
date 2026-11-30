"""Read settled action fees without requiring a still-retained discovery play."""

from app.customer_telegram_activity import timestamp


def settled_telegram_fees(store, project_id, now):
    fees = {}
    for row in store.list_namespace("customer_growth_balance_service_charges"):
        metadata = row.get("metadata") or {}
        if not isinstance(metadata, dict):
            continue
        action_id, experiment_id = metadata.get("action_id"), metadata.get("experiment_id")
        amount, at = row.get("amount_micros"), timestamp(row.get("created_at"))
        if (
            str(row.get("project_id")) != str(project_id)
            or row.get("category") != "TELEGRAM_EXECUTION_FEE"
            or metadata.get("platform") != "TELEGRAM"
            or not action_id
            or not experiment_id
            or row.get("charge_key") != f"telegram-execution:{action_id}"
            or not isinstance(amount, int)
            or isinstance(amount, bool)
            or amount < 0
            or not at
            or at > now
        ):
            continue
        key = (str(action_id), str(experiment_id))
        fees[key] = fees.get(key, 0) + amount
    return {key: amount / 1e6 for key, amount in fees.items()}
