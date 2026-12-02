from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.customer_telegram_activity import CustomerTelegramActivityService
from app.runtime_store import MemoryRuntimeStateStore

NOW = datetime(2026, 11, 28, 0, 15, tzinfo=UTC)


@pytest.mark.parametrize("maximum,hours,remaining", [(1, [1], 23), (2, [3, 2, 1], 22), (1, [24], 0)])
def test_publishing_window_uses_the_actual_project_guard_without_scheduling(maximum, hours, remaining):
    data = fixture()
    store, project_id, *_ = data
    store.put("customer_telegram_automation_authorization", str(project_id), {
        "status": "ENABLED", "max_publishes_per_day": maximum,
    })
    store.put("customer_telegram_publish_guard", str(project_id), {
        "history": [{"published_at": (NOW - timedelta(hours=h)).isoformat()} for h in hours],
    })
    result = view(data)
    assert result.state == "SCHEDULED" and result.execution.state == "NOT_RECORDED"
    assert result.publishing.state == "WAITING_LIMIT"
    assert result.publishing.next_allowed_at == NOW + timedelta(hours=remaining, microseconds=1)
    assert result.publishing.confirmed_publishes_in_window == len(hours)


@pytest.mark.parametrize("kind,state", [
    ("expired", "READY_FOR_CHECK"), ("empty", "READY_FOR_CHECK"),
    ("missing", "UNKNOWN"), ("foreign", "UNKNOWN"), ("future", "UNKNOWN"),
    ("paused", "PAUSED"), ("off", "OFF"), ("disconnected", "SETUP_REQUIRED"),
])
def test_publishing_availability_is_scoped_and_never_grants_permission(kind, state):
    data = fixture()
    store, project_id, *_ = data
    history = [{"published_at": (NOW - timedelta(hours=25)).isoformat()}]
    if kind == "future":
        history = [{"published_at": (NOW + timedelta(hours=1)).isoformat()}]
    if kind not in {"missing", "foreign"}:
        store.put("customer_telegram_publish_guard", str(project_id),
                  {"history": [] if kind == "empty" else history})
    if kind == "foreign":
        store.put("customer_telegram_publish_guard", str(uuid4()), {"history": history})
    if kind == "paused":
        store.put("customer_telegram_automation_authorization", str(project_id), {"status": "PAUSED"})
    if kind == "off":
        data[3]["channel_preferences"]["TELEGRAM"] = "OFF"
    if kind == "disconnected":
        store.delete("customer_telegram_connection", str(project_id))
    result = view(data)
    assert result.publishing.state == state
    assert result.publishing.next_allowed_at is None
    assert result.execution.state == "NOT_RECORDED"


class ReadOnlyStore(MemoryRuntimeStateStore):
    locked = False

    def put(self, *args, **kwargs):
        assert not self.locked, "Status reads must not write, schedule or reserve work"
        return super().put(*args, **kwargs)


def fixture():
    store = ReadOnlyStore()
    project_id, product_id = uuid4(), uuid4()
    project = {"telegram_review_policy": "AUTOMATIC", "channel_preferences": {"TELEGRAM": "AUTO"},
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


def decision(data, *, outcome="BLOCKED", **changes):
    row = dict(id=str(uuid4()), product_id=str(data[2]), platform="TELEGRAM",
               outcome=outcome, recorded_at=(NOW - timedelta(minutes=5)).isoformat(),
               reasons=["Maximum concurrent RUNNING experiments has been reached"])
    row.update(changes)
    data[0].put("autonomous_growth_decision", row["id"], row)
    return row


def test_execution_block_is_distinct_from_successful_search_and_future_schedule():
    data = fixture()
    decision(data)
    result = view(data)
    assert result.state == "SCHEDULED" and result.attempt_state == "COMPLETED"
    assert result.execution.state == "BLOCKED"
    assert result.execution.reason_code == "CONCURRENT_EXECUTION_LIMIT"
    assert result.execution.recorded_at == NOW - timedelta(minutes=5)


@pytest.mark.parametrize("changes", [
    {"product_id": str(uuid4())}, {"platform": "INSTAGRAM"},
    {"recorded_at": (NOW - timedelta(days=1)).isoformat()},
    {"recorded_at": (NOW + timedelta(minutes=5)).isoformat()},
])
def test_foreign_old_or_future_execution_is_not_presented_as_current_search_outcome(changes):
    data = fixture()
    decision(data, **changes)
    result = view(data)
    assert result.execution.state == "NOT_RECORDED"
    assert result.execution.recorded_at is None


LEGACY_PENDING = (
    "An existing DRAFT/APPROVED experiment requires resolution for the "
    "available opportunities; no other eligible Telegram opportunity is available"
)
LEGACY_EMPTY = "No eligible non-paid READY portfolio item is available inside the current Growth Mandate"


@pytest.mark.parametrize("reason,platforms,recognized", [
    (LEGACY_PENDING, ["TELEGRAM"], True),
    (LEGACY_PENDING, ["TIKTOK", "TELEGRAM"], False),
    (LEGACY_PENDING, ["TIKTOK"], False),
    (LEGACY_EMPTY, ["TELEGRAM"], True),
    (LEGACY_EMPTY, ["TELEGRAM", "TIKTOK"], False),
    ("An unrelated skip mentioning Telegram", ["TELEGRAM"], False),
])
def test_platformless_decision_uses_legacy_reason_and_recorded_mandate_scope(reason, platforms, recognized):
    data = fixture()
    product_id, mandate_id = str(data[2]), str(uuid4())
    data[0].put("growth_mandate", product_id, {
        "id": mandate_id, "version": 3, "product_id": product_id, "allowed_platforms": platforms,
    })
    decision(
        data, platform=None, outcome="SKIPPED", mandate_id=mandate_id, mandate_version=3, reasons=[reason],
    )
    result = view(data).execution
    if recognized:
        assert result.state == "NOT_SENT" and result.reason_code == "NO_ELIGIBLE_TELEGRAM_OPPORTUNITY"
        assert result.message == "No Telegram opportunity qualified for a new draft in this check."
        assert result.recorded_at == NOW - timedelta(minutes=5)
    else:
        assert result.state == "NOT_RECORDED"


@pytest.mark.parametrize("changes", [
    {"mandate_version": 2}, {"mandate_id": str(uuid4())}, {"outcome": "ERROR"},
    {"platform": "TIKTOK"}, {"product_id": str(uuid4())},
    {"recorded_at": (NOW - timedelta(days=1)).isoformat()},
])
def test_legacy_empty_check_rejects_mismatched_mandates_channels_and_search_windows(changes):
    data = fixture()
    product_id, mandate_id = str(data[2]), str(uuid4())
    data[0].put("growth_mandate", product_id, {
        "id": mandate_id, "version": 3, "product_id": product_id, "allowed_platforms": ["TELEGRAM"],
    })
    payload = dict(platform=None, outcome="SKIPPED", mandate_id=mandate_id, mandate_version=3,
                   reasons=[LEGACY_PENDING])
    decision(data, **(payload | changes))
    assert view(data).execution.state == "NOT_RECORDED"


def test_explicit_telegram_draft_check_is_still_identifiable_after_mandate_changes():
    data = fixture()
    data[0].put("growth_mandate", str(data[2]), {"version": 7, "allowed_platforms": ["TIKTOK"]})
    decision(data, outcome="SKIPPED", mandate_version=2,
             reasons=[LEGACY_EMPTY])
    result = view(data).execution
    assert result.reason_code == "NO_ELIGIBLE_TELEGRAM_OPPORTUNITY"


@pytest.mark.parametrize("platform", [None, "TELEGRAM"])
def test_draft_check_translates_only_known_stored_play_blockers(platform):
    data = fixture()
    product_id, mandate_id = str(data[2]), str(uuid4())
    data[0].put("growth_mandate", product_id, {
        "id": mandate_id, "version": 3, "product_id": product_id, "allowed_platforms": ["TELEGRAM"],
    })
    reason = (
        LEGACY_EMPTY + ". Current plays are blocked: A Partizan Distribution Identity is required (2); "
        "Telegram comment surface is not verified AVAILABLE (1); PRIVATE PROVIDER TEXT (4)"
    )
    decision(data, platform=platform, outcome="SKIPPED", mandate_id=mandate_id, mandate_version=3,
             reasons=[reason])
    result = view(data).execution
    assert result.reason_code == "NO_ELIGIBLE_TELEGRAM_OPPORTUNITY"
    assert result.message == (
        "No Telegram opportunity qualified for a new draft in this check. "
        "Some planned actions had no eligible Telegram account. "
        "Comments were unverified for some channel posts."
    )


@pytest.mark.parametrize("outcome,state", [("WAITING_APPROVAL", "WAITING_APPROVAL"),
                                          ("FAILED", "FAILED"), ("ERROR", "FAILED"),
                                          ("SKIPPED", "NOT_SENT")])
def test_execution_projection_explains_outcome_without_exposing_internal_errors(outcome, state):
    data = fixture()
    decision(data, outcome=outcome, reasons=["PRIVATE_PROVIDER_EXCEPTION / private invite"])
    result = view(data)
    assert result.execution.state == state
    assert "PRIVATE" not in result.model_dump_json()
    assert "invite" not in result.model_dump_json()
    if outcome == "WAITING_APPROVAL":
        assert "This check recorded" in result.execution.message
        assert "Review queue for current drafts" in result.execution.message


@pytest.mark.parametrize("invalid", [None, "foreign_product", "missing_receipt", "wrong_action"])
def test_executed_worker_decision_requires_owned_confirmed_publication(invalid):
    data = fixture()
    store, _, product, _, _ = data
    action, experiment = str(uuid4()), str(uuid4())
    decision(data, outcome="EXECUTED", action_id=action, experiment_id=experiment)
    store.put("distribution_experiment", experiment, {
        "id": experiment, "product_id": str(uuid4()) if invalid == "foreign_product" else str(product),
        "action_id": action,
    })
    store.put("distribution_action", action, {
        "id": action, "experiment_id": experiment, "platform": "TELEGRAM", "status": "EXECUTED",
    })
    if invalid != "missing_receipt":
        store.put("customer_telegram_publish_receipt", action, {
            "action_id": str(uuid4()) if invalid == "wrong_action" else action,
            "outcome": "EXECUTED", "published_at": (NOW - timedelta(minutes=5)).isoformat(),
        })
    result = view(data)
    assert result.execution.state == ("PUBLISHED" if invalid is None else "NOT_SENT")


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


@pytest.mark.parametrize('policy', [None, 'REQUIRE_APPROVAL', 'unknown'])
def test_legacy_grant_and_expired_limit_do_not_promise_an_automatic_send_under_manual_policy(policy):
    data = fixture()
    data[3].pop('telegram_review_policy')
    if policy is not None:
        data[3]['telegram_review_policy'] = policy
    data[0].put('customer_telegram_publish_guard', str(data[1]), {'history': []})
    result = view(data)
    assert result.publishing.state == 'REVIEW_REQUIRED'
    assert result.publishing.next_allowed_at is None
    assert 'requires your approval' in result.publishing.message
    assert 'Review queue' in result.publishing.message
    assert result.state == 'SCHEDULED', 'discovery timing remains independent of sending'
