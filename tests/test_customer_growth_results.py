from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.customer_growth_results import CustomerGrowthResultsService
from app.distribution_analytics_service import DISTRIBUTION_ANALYTICS_EVENT_NAMESPACE
from app.distribution_execution_service import DISTRIBUTION_EXPERIMENT_NAMESPACE
from app.runtime_store import MemoryRuntimeStateStore


class ReadOnlyStore(MemoryRuntimeStateStore):
    locked = False

    def put(self, *args, **kwargs):
        assert not self.locked, "Dashboard reads must not write state"
        return super().put(*args, **kwargs)


NOW = datetime(2026, 11, 27, 20, tzinfo=UTC)


def experiment(store, product, platform="TELEGRAM"):
    key = str(uuid4())
    store.put(DISTRIBUTION_EXPERIMENT_NAMESPACE, key, {
        "id": key, "product_id": str(product), "platform": platform,
    })
    return key


def payment(store, experiment_id, actor="customer-a", when=NOW, **overrides):
    key = str(uuid4())
    row = dict(event_id=key, experiment_id=experiment_id, actor_id=actor,
               occurred_at=when.isoformat(), event_type="PAID", properties={})
    row.update(overrides)
    store.put(DISTRIBUTION_ANALYTICS_EVENT_NAMESPACE, key, row)
    return key


def test_no_payment_measurement_is_unknown_even_with_a_key_visits_or_anonymous_payments():
    store = ReadOnlyStore()
    product = uuid4()
    exp = experiment(store, product)
    payment(store, exp, event_type="VISIT")
    payment(store, exp, actor=None)
    store.put("distribution_event_ingestion_key", str(product), {"key_digest": "PRIVATE"})
    store.locked = True
    result = CustomerGrowthResultsService(store).for_product(product, now=NOW)
    assert result.measurement_state == "NO_DATA"
    assert result.paid_customers is None
    assert not result.daily_customers
    assert not result.customers_by_platform
    assert CustomerGrowthResultsService(store).for_product(None, now=NOW).paid_customers is None


def test_unique_first_payments_are_product_scoped_and_repeat_purchases_do_not_add_customers():
    store = ReadOnlyStore()
    product = uuid4()
    first = experiment(store, product)
    second = experiment(store, product, "REDDIT")
    foreign = experiment(store, uuid4())
    payment(store, first, when=NOW - timedelta(days=9))
    payment(store, second, when=NOW - timedelta(days=1))  # same person, another channel
    payment(store, second, actor="customer-b", when=NOW - timedelta(days=2))
    payment(store, second, actor="customer-b", when=NOW)
    payment(store, foreign, actor="PRIVATE_FOREIGN_CUSTOMER")
    store.locked = True
    result = CustomerGrowthResultsService(store).for_product(product, now=NOW)
    assert result.paid_customers == 2
    assert result.customers_by_platform == {"TELEGRAM": 1, "REDDIT": 1}
    assert sum(day.customers for day in result.daily_customers) == 1
    assert result.daily_customers[4].customers == 1
    assert result.last_payment_at == NOW
    assert "PRIVATE" not in result.model_dump_json()
    assert "customer-b" not in result.model_dump_json()
    assert str(first) not in result.model_dump_json()


def test_day_boundaries_are_utc_and_future_invalid_and_synthetic_events_are_excluded():
    store = ReadOnlyStore()
    product = uuid4()
    exp = experiment(store, product)
    payment(store, exp, when=NOW, occurred_at="2026-11-27T00:30:00+03:00")
    payment(store, exp, actor="future", when=NOW + timedelta(seconds=1))
    payment(store, exp, actor="bad-date", occurred_at="invalid")
    payment(store, exp, actor="test", properties={"test": True})
    payment(store, exp, actor="synthetic", properties={"synthetic": True})
    payment(store, exp, actor="estimated", properties={"evidence_kind": "ESTIMATE"})
    payment(store, exp, actor="bad-properties", properties=[])
    store.locked = True
    result = CustomerGrowthResultsService(store).for_product(product, now=NOW)
    assert result.paid_customers == 1
    assert result.daily_customers[-2].customers == 1
    assert result.daily_customers[-1].customers == 0
    assert len(result.daily_customers) == 7
    assert result.timezone == "UTC"


def test_shared_store_updates_are_read_without_stale_process_cache():
    store = ReadOnlyStore()
    product = uuid4()
    exp = experiment(store, product)
    reader = CustomerGrowthResultsService(store)
    assert reader.for_product(product, now=NOW).measurement_state == "NO_DATA"
    key = payment(store, exp)
    store.locked = True
    assert reader.for_product(product, now=NOW).paid_customers == 1
    store.delete(DISTRIBUTION_ANALYTICS_EVENT_NAMESPACE, key)
    assert reader.for_product(product, now=NOW).paid_customers is None
