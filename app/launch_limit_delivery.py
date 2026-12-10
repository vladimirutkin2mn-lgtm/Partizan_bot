"""Coordinate legacy provider delivery with the owner's first launch-limit confirmation."""

from contextlib import contextmanager
from hashlib import blake2b
from threading import Lock
from uuid import UUID

from app.database_advisory_lock import postgres_session_advisory_lock
from app.growth_balance_budget_lock import growth_balance_budget_lock
from app.runtime_store import RuntimeStateStore

_memory_mutex = Lock()
_memory_deliveries: set[tuple[int, str]] = set()
_UNSUPPORTED = "This provider cannot guarantee the project's launch limit before paid delivery."
_UNSETTLED = "Reconcile the existing paid campaign before setting a project launch limit."


@contextmanager
def _action_lock(store, action_id):
    """Keep transactions and the wallet lock out of remote provider calls."""
    if store.ephemeral:
        key = (id(store), str(action_id))
        with _memory_mutex:
            acquired = key not in _memory_deliveries
            if acquired:
                _memory_deliveries.add(key)
        try:
            yield acquired
        finally:
            if acquired:
                with _memory_mutex:
                    _memory_deliveries.discard(key)
    else:
        key = blake2b(f"launch-delivery:{action_id}".encode(), digest_size=8).digest()
        with postgres_session_advisory_lock(int.from_bytes(key, "big", signed=True)) as acquired:
            yield acquired


def has_project_launch_limit(store: RuntimeStateStore, product_id: UUID) -> bool:
    from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
    from app.growth_balance import GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE

    return any(
        store.get(GROWTH_BALANCE_LAUNCH_LIMIT_NAMESPACE, str(project["id"])) is not None
        for project in store.list_namespace(CUSTOMER_PROJECT_NAMESPACE, match={"product_id": str(product_id)})
    )


@contextmanager
def legacy_paid_delivery(store, product_id, action_id):
    with _action_lock(store, action_id) as acquired:
        if not acquired:
            raise ValueError("A paid delivery check is in progress. Retry after reconciliation.")
        with growth_balance_budget_lock(store):
            if has_project_launch_limit(store, product_id):
                raise ValueError(_UNSUPPORTED)
        yield


def validate_existing_provider_commitments(store: RuntimeStateStore, project_id: UUID) -> None:
    """Called under the wallet lock. Paused staging alone has no outstanding delivery."""
    from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
    from app.customer_telegram_activity import timestamp
    from app.execution_adapters import EXECUTION_ADAPTER_RECEIPT_NAMESPACE
    from app.meta_budget import META_BUDGET_NAMESPACE
    from app.meta_paid_control import META_PAID_CONTROL_NAMESPACE
    from app.paid_activation import PAID_ACTIVATION_AUTHORIZATION_NAMESPACE
    from app.tiktok_paid_activation import TIKTOK_PAID_ACTIVATION_AUTHORIZATION_NAMESPACE
    from app.tiktok_paid_control import TIKTOK_PAID_CONTROL_NAMESPACE

    project = store.get(CUSTOMER_PROJECT_NAMESPACE, str(project_id)) or {}
    product = project.get("product_id")
    if not product:
        return
    scope = {"product_id": str(product)}
    if any(
        row.get("status") == "RESERVED" and not row.get("requires_zero_cost")
        for row in store.list_namespace("managed_distribution_assignment", match=scope)
    ):
        raise ValueError("Release or settle the open managed placement before setting a launch limit.")

    attempts = {}
    for namespace in (
        PAID_ACTIVATION_AUTHORIZATION_NAMESPACE,
        TIKTOK_PAID_ACTIVATION_AUTHORIZATION_NAMESPACE,
    ):
        for row in store.list_namespace(namespace, match=scope):
            at = timestamp(row.get("attempted_at"))
            if at:
                key = str(row.get("action_id"))
                attempts[key] = max(at, attempts.get(key, at))
    experiments = {
        str(row["action_id"]): row
        for row in store.list_namespace("distribution_experiment", match=scope)
        if row.get("action_id")
    }
    for action_id in attempts.keys() | experiments.keys():
        experiment = experiments.get(action_id, {})
        action = store.get("distribution_action", action_id) or {}
        if (
            action_id not in attempts
            and action.get("action_type", experiment.get("action_type")) != "PAID_CAMPAIGN"
        ):
            continue
        with _action_lock(store, action_id) as acquired:
            if not acquired:
                raise ValueError(_UNSETTLED)
            receipt = store.get(EXECUTION_ADAPTER_RECEIPT_NAMESPACE, action_id) or {}
            metadata = receipt.get("metadata") or {}
            campaign_id = (metadata.get("provider_ids") or {}).get("campaign_id")
            reservation = store.get(META_BUDGET_NAMESPACE, action_id) or {}
            if (
                campaign_id
                and receipt.get("provider") == "meta-marketing-api"
                and reservation.get("project_id") == str(project_id)
                and reservation.get("product_id") == str(product)
                and reservation.get("action_id") == action_id
                and reservation.get("campaign_id") == campaign_id
            ):
                continue  # The same provider commitment is already in the project wallet.
            external = receipt.get("provider") in {"meta-marketing-api", "tiktok-marketing-api"}
            attempted = attempts.get(action_id)
            if (
                action.get("status") == "EXECUTED"
                and experiment.get("status") == "RUNNING"
                and receipt.get("provider") in {None, "operator"}
            ):
                # A manually confirmed, running paid campaign has no controllable final budget.
                raise ValueError(_UNSETTLED)
            if not attempted and not (
                external
                and (
                    receipt.get("outcome") == "EXECUTED"
                    or metadata.get("spend_started")
                    or metadata.get("activation_steps_completed")
                    or metadata.get("requires_reconciliation")
                )
            ):
                continue
            tiktok = receipt.get("provider") == "tiktok-marketing-api"
            control = (
                store.get(TIKTOK_PAID_CONTROL_NAMESPACE if tiktok else META_PAID_CONTROL_NAMESPACE, action_id)
                or {}
            )
            last_sync = timestamp(control.get("synced_at"))
            paused = (
                control.get("operation_status") == "DISABLE"
                if tiktok
                else control.get("configured_status") == "PAUSED"
            )
            if not (
                campaign_id
                and campaign_id == control.get("campaign_id")
                and paused
                and experiment.get("status") == "FINISHED"
                and control.get("provider_spend") is not None
                and control.get("provider_spend") == control.get("synced_spend")
                and control.get("product_id") == str(product)
                and control.get("pause_state") == "CONFIRMED"
                and control.get("sync_state") == "SYNCED"
                and not control.get("requires_reconciliation")
                and last_sync
                and (not attempted or last_sync >= attempted)
            ):
                raise ValueError(_UNSETTLED)
