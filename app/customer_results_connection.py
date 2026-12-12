"""Per-product result selection and evidence from the customer's own event sender."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.distribution_analytics_schemas import RESULTS_TEST_TOKEN_PREFIX, DistributionEventType
from app.distribution_analytics_service import (
    DISTRIBUTION_ANALYTICS_EVENT_NAMESPACE,
    distribution_analytics_service,
)
from app.distribution_event_ingestion import (
    DISTRIBUTION_EVENT_KEY_HEADER,
    DistributionEventKeyService,
    distribution_event_key_service,
)
from app.distribution_execution_service import distribution_execution_service
from app.meta_campaign_delivery import MetaAdDestinationSummary
from app.runtime_store import get_runtime_store

_CONFIG = "customer_results_connection"
_TEST = "customer_results_connection_test"
AssetType = Literal["website", "bot", "group", "channel"]
_EVENTS = {
    "website": {"SIGNUP", "ACTIVATED", "PAID"},
    "bot": {"BOT_START", "ACTIVATED", "PAID"},
    "group": {"JOIN"},
    "channel": {"JOIN"},
}


class ResultsSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_type: AssetType
    event_type: DistributionEventType
    bot_url: str | None = Field(default=None, max_length=2048)

    @model_validator(mode="after")
    def check_goal(self) -> "ResultsSelection":
        if self.event_type not in _EVENTS[self.asset_type]:
            raise ValueError("Choose an event supported by this destination")
        if self.bot_url and self.asset_type != "bot":
            raise ValueError("Only a Telegram bot destination accepts a bot URL")
        return self


class ResultsConnectionView(BaseModel):
    product_id: UUID | None
    product_destination: MetaAdDestinationSummary | None = None
    meta_draft_destination: MetaAdDestinationSummary | None = None
    meta_draft_requires_review: bool = False
    asset_type: AssetType | None = None
    event_type: DistributionEventType | None = None
    bot_url: str | None = None
    status: Literal["not_connected", "awaiting_test", "verified", "receiving"] = "not_connected"
    key_configured: bool = False
    key_hint: str | None = None
    selected_at: datetime | None = None
    live_count: int | None = None
    counts_by_source: dict[str, int] = Field(default_factory=dict)
    verified_at: datetime | None = None
    bot_test_link: str | None = None
    test_referral_token: str | None = None
    last_live_at: datetime | None = None
    test_url: str | None = None
    live_url: str | None = None
    event_key_header: str = DISTRIBUTION_EVENT_KEY_HEADER


class ResultsConnectionTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID
    event_type: DistributionEventType
    referral_token: str | None = Field(default=None, max_length=64)


class ResultsTestReceipt(BaseModel):
    event_id: UUID
    event_type: DistributionEventType
    verified_at: datetime
    source: Literal["connection_test"] = "connection_test"


def configure_results(
    product_id: UUID,
    selection: ResultsSelection,
    fallback_link: str | None,
    *,
    project_id: UUID | None = None,
) -> None:
    store = get_runtime_store()
    bot_url = None
    if selection.asset_type == "bot":
        from app.telegram_results_links import telegram_tracking_bot_username

        username = telegram_tracking_bot_username(selection.bot_url or fallback_link or "")
        bot_url = f"https://t.me/{username}"
    fields = {
        "asset_type": selection.asset_type,
        "event_type": selection.event_type,
        "bot_url": bot_url,
        "project_id": str(project_id) if project_id else None,
    }
    key = str(product_id)
    while True:
        previous = store.get(_CONFIG, key)
        if previous and all(previous.get(field) == value for field, value in fields.items()):
            return
        replacement = dict(fields, revision=uuid4().hex, selected_at=datetime.now(UTC).isoformat())
        if previous is None:
            if store.put_if_absent(_CONFIG, key, replacement):
                return
        elif store.compare_and_swap(_CONFIG, key, previous, replacement):
            return


def telegram_results_bot_username(product_id: UUID) -> str | None:
    selection = get_runtime_store().get(_CONFIG, str(product_id))
    if selection and selection["asset_type"] == "bot" and selection.get("bot_url"):
        return selection["bot_url"].rsplit("/", 1)[-1]
    return None


def telegram_results_membership_invite(product_id: UUID, username: str, source: str) -> str | None:
    from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE
    from app.results_telegram_membership import verified_invite_for_source

    store = get_runtime_store()
    selection = store.get(_CONFIG, str(product_id))
    if (
        not selection
        or selection["asset_type"] not in {"group", "channel"}
        or not selection.get("project_id")
    ):
        return None
    project_id = selection["project_id"]
    project = store.get(CUSTOMER_PROJECT_NAMESPACE, project_id)
    if not project or project.get("product_id") != str(product_id):
        return None
    return verified_invite_for_source(UUID(project_id), selection["asset_type"], username, source)


def _evidence_key(selection: dict, issued_at: datetime) -> str:
    # A new goal or credential requires fresh proof from the current integration.
    return f"{selection['revision']}:{issued_at.isoformat()}"


def bot_start_selection(store, project: dict) -> tuple[dict | None, str | None, bool]:
    product_id = UUID(str(project["product_id"]))
    selection = store.get(_CONFIG, str(product_id))
    if (not selection or selection["asset_type"] != "bot" or selection["event_type"] != "BOT_START"
            or (selection.get("project_id") and selection["project_id"] != str(project["id"]))):
        return None, None, False
    issued_at = DistributionEventKeyService(store).status(product_id).created_at
    if not issued_at:
        return selection, None, False
    verified = store.get(_TEST, _evidence_key(selection, issued_at)) is not None
    return selection, issued_at.isoformat(), verified


def results_connection(product_id: UUID | None, public_base: str | None) -> ResultsConnectionView:
    view = ResultsConnectionView(product_id=product_id)
    if product_id is None:
        return view
    root = f"{(public_base or '').rstrip('/')}/v1/products/{product_id}"
    view.test_url = f"{root}/results-connection/test"
    view.live_url = f"{root}/distribution-events"
    key = distribution_event_key_service.status(product_id)
    view.key_configured, view.key_hint = key.configured, key.key_hint
    store = get_runtime_store()
    selection = store.get(_CONFIG, str(product_id))
    if not selection:
        return view
    view.asset_type = selection["asset_type"]
    view.event_type = selection["event_type"]
    view.bot_url = selection.get("bot_url")
    view.status = "awaiting_test"
    view.selected_at = datetime.fromisoformat(selection["selected_at"])
    if view.bot_url:
        view.test_referral_token = RESULTS_TEST_TOKEN_PREFIX + selection["revision"]
        view.bot_test_link = f"{view.bot_url}?start={view.test_referral_token}"
    deliveries = store.list_namespace(
        DISTRIBUTION_ANALYTICS_EVENT_NAMESPACE,
        match={"results_revision": selection["revision"]},
    )
    view.counts_by_source = distribution_analytics_service.result_counts_by_source(
        deliveries, view.event_type
    )
    view.live_count = sum(view.counts_by_source.values())
    if key.created_at:
        evidence_key = _evidence_key(selection, key.created_at)
        test = store.get(_TEST, evidence_key)
        if test:
            view.verified_at = datetime.fromisoformat(test["verified_at"])
            view.status = "verified"
        latest = max(
            (
                row["results_received_at"]
                for row in deliveries
                if row["results_key_at"] == key.created_at.isoformat()
            ),
            default=None,
        )
        if latest:
            view.last_live_at = datetime.fromisoformat(latest)
            view.status = "receiving"
    return view


def receive_test(product_id: UUID, issued_at: datetime, payload: ResultsConnectionTest) -> ResultsTestReceipt:
    store = get_runtime_store()
    selection = store.get(_CONFIG, str(product_id))
    if not selection or selection["event_type"] != payload.event_type:
        raise ValueError("This test must match the selected result")
    if selection["asset_type"] == "bot":
        if payload.referral_token != RESULTS_TEST_TOKEN_PREFIX + selection["revision"]:
            raise ValueError("Open the bot test link and send its start value as referral_token")
    elif payload.referral_token is not None:
        raise ValueError("A test referral token is only used for Telegram bots")
    key = _evidence_key(selection, issued_at)
    evidence = {"verified_at": datetime.now(UTC).isoformat()}
    # A goal needs one proof. Retrying or re-sending a test preserves its first verification time.
    if not store.put_if_absent(_TEST, key, evidence):
        evidence = store.get(_TEST, key)
    return ResultsTestReceipt(
        event_id=payload.event_id, event_type=payload.event_type, verified_at=evidence["verified_at"]
    )


def live_delivery_fields(
    product_id: UUID, action_id: UUID, event_type: DistributionEventType, issued_at: datetime
) -> dict | None:
    # Persist provenance in the business event's idempotent insert so a retry cannot add,
    # lose, or reclassify a goal after reconfiguration or key rotation.
    selection = get_runtime_store().get(_CONFIG, str(product_id))
    if not selection or selection["event_type"] != event_type:
        return None
    try:
        source = distribution_execution_service.get_action(action_id).platform.value
    except KeyError:
        # Legacy attribution by experiment can succeed without an action snapshot.
        source = "UNKNOWN"
    return {
        "results_revision": selection["revision"],
        "results_source": source,
        "results_key_at": issued_at.isoformat(),
        "results_received_at": datetime.now(UTC).isoformat(),
    }
