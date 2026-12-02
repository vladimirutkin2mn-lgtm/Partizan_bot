"""Resolve reporting channels from owned experiment/action relationships, without writes."""

from app.customer_telegram_activity import timestamp


def confirmed_publication_at(store, action_id, platform, status, executed_at):
    receipt = store.get(f"customer_{platform.lower()}_publish_receipt", str(action_id))
    if receipt is not None:
        if receipt.get("action_id") and str(receipt["action_id"]) != str(action_id):
            return None
        return timestamp(receipt.get("published_at")) if receipt.get("outcome") == "EXECUTED" else None
    return timestamp(executed_at) if status == "EXECUTED" else None


def reporting_experiments(store, product_id):
    if product_id is None:
        return {}
    result = {}
    for saved in store.list_namespace("distribution_experiment"):
        if str(saved.get("product_id")) != str(product_id):
            continue
        row = dict(saved)
        action = store.get("distribution_action", str(row.get("action_id"))) or {}
        # Native DistributionExperimentView has no platform field. The linked
        # action owns channel identity; never infer it from a title or event props.
        linked = (str(action.get("id")) == str(row.get("action_id"))
                  and str(action.get("experiment_id")) == str(row.get("id")))
        row["platform"] = (action.get("platform") if linked else None) or row.get("platform") or "OTHER"
        result[str(row.get("id"))] = row
    return result
