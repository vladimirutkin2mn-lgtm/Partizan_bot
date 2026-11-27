from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.customer_telegram_activity import CustomerTelegramActivityService
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 11, 28, 0, 15, tzinfo=UTC)


class ReadOnlyStore(MemoryRuntimeStateStore):
    locked = False

    def put(self, *args, **kwargs):
        assert not self.locked, "Status reads must not write, schedule or reserve work"
        return super().put(*args, **kwargs)


def fixture():
    store = ReadOnlyStore()
    project_id, product_id = uuid4(), uuid4()
    project = {"channel_preferences": {"TELEGRAM": "AUTO"},
               "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"}}
    store.put("growth_mandate", str(product_id), {"status": "ACTIVE", "allowed_platforms": ["TELEGRAM"]})
    store.put("customer_telegram_connection", str(project_id), {"status": "ACTIVE", "secret": "PRIVATE"})
    store.put("customer_telegram_automation_authorization", str(project_id), {"status": "ENABLED"})
    refresh = dict(status="REFRESHED", last_success_at=(NOW - timedelta(hours=6)).isoformat(),
                   attempted_at=(NOW - timedelta(hours=6, minutes=2)).isoformat(),
                   updated_at=(NOW - timedelta(hours=6)).isoformat(),
                   next_attempt_at=(NOW + timedelta(hours=1)).isoformat())
    return store, project_id, product_id, project, refresh


def view(data, snapshot=None):
    store, project_id, product_id, project, refresh = data
    store.locked = True
    return CustomerTelegramActivityService(store).for_project(
        project_id, project, product_id, refresh, snapshot, now=NOW,
    )


def test_future_schedule_and_success_use_distinct_persisted_timestamps_without_writes():
    data = fixture()
    result = view(data)
    assert result.state == "SCHEDULED"
    assert result.next_at == NOW + timedelta(hours=1)
    assert result.last_success_at == NOW - timedelta(hours=6)
    assert result.last_attempt_at == NOW - timedelta(hours=6, minutes=2)
    assert result.publication_permission == "ENABLED"
    assert "PRIVATE" not in result.model_dump_json()
    assert not result.last_publication_at


@pytest.mark.parametrize("mode,state", [("OFF", "OFF"), ("RESEARCH_ONLY", "RESEARCH_ONLY")])
def test_channel_mode_overrides_saved_permission_and_future_schedule(mode, state):
    data = fixture()
    data[3]["channel_preferences"]["TELEGRAM"] = mode
    result = view(data)
    assert result.state == state
    assert result.next_at is None
    assert result.publication_permission == "ENABLED"  # permission is not actual activity


def test_global_pause_suppresses_saved_future_retry_and_keeps_historical_success():
    data = fixture()
    data[0].put("growth_mandate", str(data[2]), {"status": "PAUSED", "allowed_platforms": ["TELEGRAM"]})
    data[4]["status"] = "FAILED"
    result = view(data)
    assert result.state == "PAUSED"
    assert result.next_at is None
    assert result.last_success_at == NOW - timedelta(hours=6)
    assert result.attempt_state == "FAILED"


def test_expired_schedule_is_delayed_and_never_returned_as_a_future_next_search():
    data = fixture()
    data[4]["next_attempt_at"] = (NOW - timedelta(minutes=15)).isoformat()
    result = view(data)
    assert result.state == "DELAYED"
    assert result.next_at is None
    assert result.overdue_at == NOW - timedelta(minutes=15)


def test_failed_run_with_future_retry_does_not_erase_previous_success():
    data = fixture()
    data[4].update(status="FAILED", error_type="PRIVATE_PROVIDER_EXCEPTION")
    result = view(data)
    assert result.state == "RETRY_SCHEDULED"
    assert result.last_success_at == NOW - timedelta(hours=6)
    assert result.next_at == NOW + timedelta(hours=1)
    assert "PRIVATE" not in result.model_dump_json()


def test_missing_schedule_is_unknown_not_an_invented_six_hour_interval():
    data = fixture()
    data[4].pop("next_attempt_at")
    assert view(data).state == "NOT_SCHEDULED"


def test_recent_partial_run_is_searching_but_stale_partial_run_is_not_forever_running():
    data = fixture()
    current = dict(started_at=(NOW - timedelta(minutes=3)).isoformat(), complete=False)
    assert view(data, current).state == "SEARCHING"
    stale = dict(started_at=(NOW - timedelta(hours=2)).isoformat(), complete=False)
    result = view(data, stale)
    # The stale incomplete run is newer than the last terminal refresh and its
    # completion is unconfirmed, even though the old refresh has a future plan.
    assert result.state == "DELAYED"
    assert result.started_at is None
    assert result.next_at is None


def test_terminal_failure_after_partial_queue_overrides_false_in_progress():
    data = fixture()
    data[4].update(status="FAILED", updated_at=(NOW - timedelta(minutes=1)).isoformat())
    snapshot = dict(started_at=(NOW - timedelta(minutes=5)).isoformat(), complete=False)
    result = view(data, snapshot)
    assert result.state == "RETRY_SCHEDULED"
    assert result.attempt_state == "FAILED"


def test_disconnected_account_needs_action_without_claiming_public_research_has_stopped():
    data = fixture()
    data[0].put("customer_telegram_connection", str(data[1]), {"status": "DISCONNECTED"})
    result = view(data)
    assert result.state == "ACTION_REQUIRED"
    assert result.connection_state == "NOT_CONNECTED"
    assert result.next_at == NOW + timedelta(hours=1)


def test_completed_stages_are_not_proof_of_a_successful_automatic_search():
    data = fixture()
    data[4].clear()
    result = view(data, {"complete": True, "started_at": (NOW - timedelta(minutes=5)).isoformat()})
    assert result.state == "NOT_SCHEDULED"
    assert result.last_success_at is None


def test_publication_timestamp_is_confirmed_and_scoped_even_for_a_replaced_play():
    data = fixture()
    store, _, product_id, _, _ = data
    for action, product, outcome in [("old", product_id, "EXECUTED"),
                                     ("failed", product_id, "FAILED"),
                                     ("foreign", uuid4(), "EXECUTED")]:
        store.put("distribution_experiment", action, {"product_id": str(product), "action_id": action})
        store.put("customer_telegram_publish_receipt", action, {
            "outcome": outcome,
            "published_at": (NOW - timedelta(days=2 if action == "old" else 0)).isoformat(),
            "metadata": {"remote_peer_id": "PRIVATE"},
        })
    result = view(data)
    assert result.last_publication_at == NOW - timedelta(days=2)
    assert "PRIVATE" not in result.model_dump_json()


def test_future_corrupt_historical_dates_are_not_shown_as_completed_work():
    data = fixture()
    data[4].update(last_success_at=(NOW + timedelta(days=1)).isoformat(), attempted_at="invalid")
    result = view(data)
    assert result.last_success_at is None
    assert result.last_attempt_at is None
