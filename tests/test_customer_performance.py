from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.audience_intelligence_service import AUDIENCE_OPPORTUNITY_NAMESPACE
from app.customer_growth_results import CustomerGrowthResultsService
from app.customer_performance import CustomerPerformanceService
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)


class ReadOnlyStore(MemoryRuntimeStateStore):
    locked = False

    def put(self, *args, **kwargs):
        assert not self.locked
        return super().put(*args, **kwargs)


def setup():
    store, project, product = ReadOnlyStore(), uuid4(), uuid4()
    exp, action = str(uuid4()), str(uuid4())
    store.put(
        "distribution_experiment",
        exp,
        {
            "id": exp,
            "product_id": str(product),
            "platform": "TELEGRAM",
            "action_id": action,
        },
    )
    balance = dict(used_usd=0, acquisition_spend_usd=0, management_fee_usd=0, execution_fee_usd=0)
    return store, project, product, exp, action, balance


def put_payment(store, exp, actor, days=0, **changes):
    key = str(uuid4())
    row = dict(
        event_id=key,
        experiment_id=exp,
        actor_id=actor,
        event_type="PAID",
        occurred_at=(NOW - timedelta(days=days)).isoformat(),
        properties={},
    )
    row.update(changes)
    store.put("distribution_analytics_event", key, row)


def read(data):
    store, project, product, _, _, balance = data
    store.locked = True
    return CustomerPerformanceService(store).for_project(project, product, balance, now=NOW)


def test_no_payments_means_unknown_while_confirmed_zero_expense_is_zero():
    result = read(setup())
    for period in result.periods.values():
        assert period.customers is None and period.payment_state == "NO_DATA"
        assert all(d.customers is None for d in period.daily)
        assert period.spent_usd == 0 and period.cost_per_customer_usd is None


@pytest.mark.parametrize("kind", ["PAID", "BOT_START", "VISIT"])
def test_native_experiment_without_platform_joins_its_action_for_all_reports(kind):
    data = setup()
    store, _, product, exp, action, balance = data
    row = store.get("distribution_experiment", exp)
    row.pop("platform")  # Actual DistributionExperimentView schema, unlike old fixtures.
    store.put("distribution_experiment", exp, row)
    store.put("distribution_action", action, {
        "id": action, "experiment_id": exp, "platform": "TELEGRAM", "status": "EXECUTED",
        "executed_at": NOW.isoformat(), "target_url": "https://t.me/example/11",
    })
    store.put("distribution_experiment_spend", "cost", {
        "experiment_id": exp, "amount": 2, "occurred_at": NOW.isoformat(),
    })
    balance.update(used_usd=2, acquisition_spend_usd=2)
    put_payment(store, exp, "reader", event_type=kind)
    result = read(data).periods["7"]
    assert [c.platform for c in result.channels] == ["TELEGRAM"]
    assert result.channels[0].spent_usd == 2
    assert result.acquisition.channel_counts == {"TELEGRAM": 1}
    assert result.acquisition.cost_per_result_usd == 2
    if kind == "PAID":
        growth = CustomerGrowthResultsService(store).for_product(product, now=NOW)
        assert growth.customers_by_platform == {"TELEGRAM": 1}


def test_reporting_does_not_take_channel_from_a_mismatched_action():
    from app.distribution_reporting import reporting_experiments

    data = setup()
    store, _, product, exp, action, _ = data
    row = store.get("distribution_experiment", exp)
    row.pop("platform")
    store.put("distribution_experiment", exp, row)
    store.put("distribution_action", action, {
        "id": action, "experiment_id": "foreign", "platform": "TELEGRAM",
        "status": "EXECUTED", "executed_at": NOW.isoformat(),
    })
    assert reporting_experiments(store, product)[exp]["platform"] == "OTHER"
    assert read(data).periods["7"].publications == []


@pytest.mark.parametrize("kind,actor", [("BOT_START", "reader"), ("SIGNUP", "reader"), ("VISIT", None)])
def test_acquisition_uses_recorded_available_event_without_calling_it_a_customer(kind, actor):
    data = setup()
    store, _, _, exp, _, _ = data
    put_payment(store, exp, actor, event_type=kind)
    put_payment(store, exp, actor, event_type=kind)
    result = read(data).periods["7"].acquisition
    assert result.kind == kind and result.count == (2 if kind == "VISIT" else 1)
    assert result.publication_count == 0
    assert result.measured_platforms == ["TELEGRAM"]
    assert result.cost_per_result_usd == 0
    assert "reader" not in result.model_dump_json()


def test_anonymous_conversions_foreign_synthetic_future_and_bad_events_do_not_enable_measurement():
    data = setup()
    store, _, _, exp, _, _ = data
    put_payment(store, exp, "", event_type="BOT_START")
    put_payment(store, "foreign-experiment", "foreign", event_type="SIGNUP")
    put_payment(store, exp, "test", event_type="SIGNUP", properties={"synthetic": True})
    put_payment(store, exp, "bad", event_type="VISIT", occurred_at="invalid")
    put_payment(store, exp, "future", event_type="VISIT", occurred_at=(NOW + timedelta(days=1)).isoformat())
    result = read(data).periods["7"].acquisition
    assert result.kind == "WORK" and result.count == 0
    assert result.cost_per_result_usd is None and result.last_event_at is None


def test_empty_period_is_recorded_zero_without_inventing_feed_health():
    data = setup()
    store, _, _, exp, _, _ = data
    put_payment(store, exp, "old", days=15, event_type="BOT_START")
    result = read(data)
    assert result.periods["7"].acquisition.count == 0
    assert result.periods["30"].acquisition.count == 1
    assert result.periods["7"].acquisition.kind == "BOT_START"
    assert "not a live feed-health check" in result.periods["7"].acquisition.coverage_note


def test_work_count_uses_confirmed_executions_and_known_communities_not_drafts():
    data = setup()
    store, _, _, _, action, _ = data
    store.put("distribution_action", action, {
        "id": action, "platform": "TELEGRAM", "status": "EXECUTED",
        "target_url": "https://t.me/example/11", "executed_at": NOW.isoformat(),
    })
    period = read(data).periods["7"]
    assert period.publications[0].published_url is None
    result = period.acquisition
    assert (result.kind, result.count, result.community_count) == ("WORK", 1, 1)
    assert result.cost_per_result_usd is None


def test_incomplete_or_unmeasured_cost_coverage_withholds_acquisition_cost():
    data = setup()
    store, project, product, exp, _, balance = data
    put_payment(store, exp, "recorded", event_type="BOT_START")
    other_exp = str(uuid4())
    store.put("distribution_experiment", other_exp, {
        "id": other_exp, "product_id": str(product), "platform": "REDDIT", "action_id": str(uuid4()),
    })
    store.put("distribution_experiment_spend", "cost", {
        "experiment_id": other_exp, "amount": 10, "occurred_at": NOW.isoformat(), "properties": {},
    })
    balance.update(used_usd=10, acquisition_spend_usd=10)
    result = read(data).periods["7"]
    assert result.spent_usd == 10 and result.acquisition.count == 1
    assert result.acquisition.cost_per_result_usd is None
    assert "coverage differ" in result.acquisition.coverage_note


def test_balance_history_does_not_leak_other_projects_or_expose_checkout_tokens():
    data = setup()
    store, project, _, _, _, _ = data
    for pid, token in [(str(project), "private-checkout"), (str(uuid4()), "foreign-checkout")]:
        store.put("customer_growth_balance_topups", token, {
            "project_id": pid, "state": "PAID", "amount_cents": 1000, "paid_at": NOW.isoformat(),
        })
    result = read(data)
    assert len(result.spending_records) == 1
    assert result.spending_records[0]["amount_usd"] == 10
    assert "checkout" not in result.model_dump_json()


def test_first_payment_definition_matches_home_across_periods_and_channels():
    data = setup()
    store, _, product, exp, _, _ = data
    put_payment(store, exp, "repeat", days=15)
    put_payment(store, exp, "repeat")
    put_payment(store, exp, "new", days=1)
    put_payment(store, exp, "synthetic", properties={"synthetic": True})
    put_payment(store, exp, "future", occurred_at=(NOW + timedelta(days=1)).isoformat())
    put_payment(store, exp, "bad", occurred_at="invalid")
    put_payment(store, exp, "", days=0)
    result = read(data)
    home = CustomerGrowthResultsService(store).for_product(product, now=NOW)
    assert result.periods["7"].customers == sum(d.customers for d in home.daily_customers) == 1
    assert result.periods["30"].customers == home.paid_customers == 2
    assert sum(c.customers for c in result.periods["7"].channels) == 1
    assert "repeat" not in result.model_dump_json()


def test_dated_provider_cost_fee_and_service_charge_reconcile_to_home_without_double_billing():
    data = setup()
    store, project, _, exp, action, balance = data
    for key, amount, days in [("old", 10, 20), ("new", 20, 0)]:
        store.put(
            "distribution_experiment_spend",
            key,
            dict(
                experiment_id=exp,
                amount=amount,
                occurred_at=(NOW - timedelta(days=days)).isoformat(),
                category="DISTRIBUTION_SPEND",
            ),
        )
    # The execution fee's analytics mirror must not be charged a second time.
    store.put(
        "distribution_experiment_spend",
        "execution",
        dict(experiment_id=exp, amount=1, category="EXECUTION_FEE", occurred_at=NOW.isoformat()),
    )
    store.put(
        "customer_growth_balance_service_charges",
        "fee",
        dict(
            project_id=str(project),
            amount_micros=1_000_000,
            created_at=NOW.isoformat(),
            metadata={"action_id": action},
        ),
    )
    balance.update(used_usd=34, acquisition_spend_usd=30, management_fee_usd=3, execution_fee_usd=1)
    put_payment(store, exp, "customer")
    result = read(data)
    assert result.periods["7"].spent_usd == 23
    assert result.periods["7"].cost_per_customer_usd == 23
    month = result.periods["30"]
    assert month.spent_usd == result.all_time_spent_usd == 34
    assert sum(d.spent_usd for d in month.daily) == month.spent_usd
    assert sum(c.spent_usd for c in month.channels) == month.spent_usd


@pytest.mark.parametrize("fault", ["cumulative", "missing_date", "future", "mismatch", "rail", "meta"])
def test_undated_or_unreconciled_cost_is_not_invented_as_period_spend(fault):
    data = setup()
    store, project, _, exp, _, balance = data
    row = dict(experiment_id=exp, amount=10, occurred_at=NOW.isoformat(), properties={})
    balance.update(used_usd=11, acquisition_spend_usd=10, management_fee_usd=1)
    if fault == "cumulative":
        row["properties"] = {"cumulative_projection": True}
    elif fault == "missing_date":
        row.pop("occurred_at")
    elif fault == "future":
        row["occurred_at"] = (NOW + timedelta(hours=1)).isoformat()
    elif fault == "mismatch":
        balance["used_usd"] = 15
    elif fault == "rail":
        store.put("customer_growth_balance_rails", str(project), {"project_id": str(project)})
    else:
        store.put("meta_direct_billing_budgets", "budget", {"project_id": str(project), "spent_cents": 1000})
    store.put("distribution_experiment_spend", "cost", row)
    result = read(data)
    assert result.periods["7"].spend_state == "UNAVAILABLE"
    assert result.periods["7"].spent_usd is None
    assert all(d.spent_usd is None for d in result.periods["7"].daily)
    assert result.all_time_spent_usd == balance["used_usd"]


def test_unassigned_dated_service_charge_remains_in_period_total_and_scopes_other_projects():
    data = setup()
    store, project, _, _, _, balance = data
    for key, owner in [("ours", project), ("PRIVATE_FOREIGN", uuid4())]:
        store.put(
            "customer_growth_balance_service_charges",
            key,
            dict(
                project_id=str(owner),
                amount_micros=3000,
                created_at=NOW.isoformat(),
                metadata={"private": "PRIVATE"},
            ),
        )
    balance.update(used_usd=0.003, execution_fee_usd=0.003)
    result = read(data)
    assert result.periods["7"].spent_usd == result.periods["7"].unassigned_spend_usd == 0.003
    assert "PRIVATE" not in result.model_dump_json()


def test_publications_require_confirmation_and_use_separate_publication_and_first_payment_dates():
    data = setup()
    store, _, product, exp, action, _ = data
    store.put(
        "distribution_action",
        action,
        dict(
            id=action,
            platform="TELEGRAM",
            status="PREPARED",
            content_text="Saved exact text",
            opportunity_id="community",
            target_url="https://t.me/example/1",
        ),
    )
    store.put(AUDIENCE_OPPORTUNITY_NAMESPACE, "community", {"title": "Community"})
    store.put(
        "customer_telegram_publish_receipt",
        action,
        {
            "outcome": "EXECUTED", "published_at": (NOW - timedelta(days=10)).isoformat(),
            "executed_url": "https://t.me/example/1?comment=22",
        },
    )
    put_payment(store, exp, "new", days=1)
    result = read(data)
    assert result.periods["7"].customers == 1
    assert result.periods["7"].publication_count == 0  # payment from an older publication
    assert sum(day.confirmed_publications for day in result.periods["7"].daily) == 0
    days = {row.day: row for row in result.periods["30"].daily}
    assert days[(NOW - timedelta(days=10)).date()].confirmed_publications == 1
    assert days[(NOW - timedelta(days=1)).date()].confirmed_publications == 0
    pub = result.periods["30"].publications[0]
    assert pub.title == "Community"
    assert pub.published_url == "https://t.me/example/1?comment=22"
    assert pub.target_url == "https://t.me/example/1"
    assert pub.customers == 1 and pub.content_text == "Saved exact text"
    store.locked = False
    store.put(
        "customer_telegram_publish_receipt",
        action,
        {"outcome": "IN_PROGRESS", "published_at": NOW.isoformat()},
    )
    assert read(data).periods["30"].publication_count == 0
    assert CustomerGrowthResultsService(store).for_product(product, now=NOW).paid_customers == 1


def test_daily_publications_include_actions_beyond_the_retained_detail_limit():
    data = setup()
    store, _, product, _, _, _ = data
    for i in range(201):
        action, experiment = f"action-{i}", f"experiment-{i}"
        store.put("distribution_experiment", experiment, {
            "id": experiment, "product_id": str(product), "action_id": action,
        })
        store.put("distribution_action", action, {
            "id": action, "experiment_id": experiment, "platform": "TELEGRAM",
            "status": "EXECUTED", "executed_at": (NOW - timedelta(days=1) if i == 0 else NOW).isoformat(),
        })
    period = read(data).periods["7"]
    assert len(period.publications) == 200 and period.publication_count == 201
    assert [row.confirmed_publications for row in period.daily] == [0, 0, 0, 0, 0, 1, 200]


def test_many_subcent_provider_costs_allocate_canonical_rounding_without_negative_daily_values():
    data = setup()
    store, _, _, exp, _, balance = data
    for i in range(4):
        store.put(
            "distribution_experiment_spend",
            str(i),
            dict(experiment_id=exp, amount=0.001, occurred_at=(NOW - timedelta(days=i)).isoformat()),
        )
    # The canonical balance rounds this .004 provider spend to 0 cents.
    result = read(data)
    assert result.periods["7"].spent_usd == balance["used_usd"] == 0
    assert all(day.spent_usd >= 0 for day in result.periods["7"].daily)


def test_utc_boundaries_and_zero_customer_period_after_historical_measurement():
    data = setup()
    store, _, _, exp, _, _ = data
    put_payment(store, exp, "old", days=20)
    result = read(data)
    assert result.periods["7"].customers == 0
    assert result.periods["7"].payment_state == "OBSERVED"
    assert result.periods["7"].cost_per_customer_usd is None
    assert len(result.periods["7"].daily) == 7
