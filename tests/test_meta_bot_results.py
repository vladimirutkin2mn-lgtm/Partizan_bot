from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.customer_performance import CustomerPerformanceService
from app.distribution_event_ingestion import DistributionEventKeyService
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 12, 3, tzinfo=UTC)
BOT = "https://t.me/example_chat_bot"


def test_meta_visits_and_confirmed_starts_use_owned_paid_placement_and_current_goal():
    store, project_id, product_id = MemoryRuntimeStateStore(), uuid4(), uuid4()
    project = {
        "id": str(project_id), "product_id": str(product_id), "product_link": BOT,
        "meta_ad_preview_enabled": True,
    }
    store.put("customer_acquisition_projects", str(project_id), project)
    balance = dict(used_usd=0, acquisition_spend_usd=0, management_fee_usd=0, execution_fee_usd=0)
    service = CustomerPerformanceService(store)

    def results():
        return service.for_project(project_id, product_id, balance, now=NOW).periods

    def campaign(
        owner=product_id, platform="INSTAGRAM", state="RUNNING", kind="PAID_CAMPAIGN", owner_project=None,
    ):
        action, experiment = str(uuid4()), str(uuid4())
        store.put("distribution_experiment", experiment, {
            "id": experiment, "product_id": str(owner), "action_id": action, "status": state,
        })
        metadata = {"destination_url": BOT}
        if owner_project:
            metadata["meta_preview"] = {"project_id": str(owner_project), "version": "a" * 64}
        store.put("distribution_action", action, {
            "id": action, "platform": platform, "action_type": kind, "experiment_id": experiment,
            "operational_metadata": metadata,
        })
        return experiment

    def event(experiment, kind, days_ago=0, **fields):
        event_id = str(uuid4())
        store.put("distribution_analytics_event", event_id, {
            "event_id": event_id, "experiment_id": experiment, "event_type": kind,
            "occurred_at": (NOW - timedelta(days=days_ago)).isoformat(),
            "properties": {}, **fields,
        })

    assert results()["7"].meta_bot.model_dump() == {"link_visits": 0, "confirmed_bot_starts": None}
    paid = campaign()
    telegram = campaign(platform="TELEGRAM", kind="GROUP_POST")
    draft = campaign(state="APPROVED")
    foreign = campaign(owner=uuid4())
    organic = campaign(kind="PUBLIC_POST")
    other_preview = campaign(owner_project=uuid4())
    for experiment in (paid, telegram, draft, foreign, organic, other_preview):
        event(experiment, "VISIT", partizan_redirect_visit=True)
    event(paid, "VISIT", days_ago=8, partizan_redirect_visit=True)
    event(paid, "VISIT", properties={"source": "PARTIZAN_REDIRECT", "partizan_redirect_visit": True})
    event(paid, "VISIT", partizan_redirect_visit=True, properties={"test": True})
    event(paid, "VISIT", partizan_redirect_visit=True, evidence_kind="SYNTHETIC")
    assert results()["7"].meta_bot.model_dump() == {"link_visits": 1, "confirmed_bot_starts": None}
    assert results()["30"].meta_bot.link_visits == 2

    revision = uuid4().hex
    store.put("customer_results_connection", str(product_id), {
        "asset_type": "bot", "event_type": "BOT_START", "bot_url": BOT,
        "revision": revision, "project_id": str(project_id),
    })
    key = DistributionEventKeyService(store).create(product_id).created_at.isoformat()
    assert results()["7"].meta_bot.confirmed_bot_starts is None
    store.put("customer_results_connection_test", f"{revision}:{key}", {"verified_at": NOW.isoformat()})
    assert results()["7"].meta_bot.confirmed_bot_starts == 0

    def bot_start(experiment, actor, days_ago=0, **fields):
        live = {"actor_id": actor, "results_revision": revision, "results_key_at": key,
                "results_source": "INSTAGRAM", "results_received_at": NOW.isoformat()}
        event(experiment, "BOT_START", days_ago, **(live | fields))

    bot_start(paid, "first")
    bot_start(paid, "first")
    bot_start(paid, "earlier", days_ago=8)
    bot_start(paid, "earlier")
    bot_start(telegram, "telegram", results_source="TELEGRAM")
    bot_start(foreign, "foreign")
    bot_start(draft, "draft")
    bot_start(organic, "organic")
    bot_start(other_preview, "other-project")
    bot_start(paid, "old", results_revision="old")
    bot_start(paid, "test", properties={"synthetic": True})
    bot_start(paid, "estimated", evidence_kind="ESTIMATE", properties={"evidence_kind": "OBSERVED"})
    bot_start(paid, "operator", results_key_at=None)
    periods = results()
    assert periods["7"].meta_bot.model_dump() == {"link_visits": 1, "confirmed_bot_starts": 1}
    assert periods["30"].meta_bot.model_dump() == {"link_visits": 2, "confirmed_bot_starts": 2}


def test_unrelated_project_has_no_meta_bot_funnel():
    store, project_id, product_id = MemoryRuntimeStateStore(), uuid4(), uuid4()
    store.put("customer_acquisition_projects", str(project_id), {
        "id": str(project_id), "product_id": str(product_id), "product_link": BOT,
    })
    result = CustomerPerformanceService(store).for_project(project_id, product_id, {}, now=NOW)
    assert result.periods["7"].meta_bot is None
