"""Resolve reporting channels from owned experiment/action relationships, without writes."""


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
