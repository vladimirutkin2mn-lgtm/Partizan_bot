import json
from datetime import UTC, date, datetime, timedelta, timezone
from uuid import UUID

import pytest

from app.config import Settings
from app.runtime_store import MemoryRuntimeStateStore
from app.workspace_llm_costs import record_openai_response, workspace_llm_costs, workspace_llm_costs_enabled

PROJECT = UUID("00000000-0000-4000-8000-000000000001")
OTHER_PROJECT = UUID("00000000-0000-4000-8000-000000000002")
OPERATOR = UUID("00000000-0000-4000-8000-000000000003")
NOW = datetime(2026, 11, 30, 0, 5, tzinfo=UTC)


def _settings(**overrides):
    tariffs = {
        "version": "synthetic-v1",
        "models": {
            "actual-model": {
                "default": {
                    "input_per_million": "0.30",
                    "cached_input_per_million": "0.10",
                    "output_per_million": "1.00",
                    "web_search_per_call": "0.01",
                    "max_input_tokens": 10_000,
                }
            }
        },
    }
    return Settings(
        **{
            "workspace_llm_cost_project_id": PROJECT,
            "workspace_llm_cost_operator_account_id": OPERATOR,
            "workspace_llm_cost_tariffs_json": json.dumps(tariffs),
            **overrides,
        }
    )


def _response(**overrides):
    return {
        "response_id": "response-1",
        "task": "telegram_paid_discovery",
        "model": "requested-alias",
        "response_model": "actual-model",
        "service_tier": "default",
        "input_tokens": 1_000,
        "cached_input_tokens": 400,
        "output_tokens": 100,
        "reasoning_tokens": 80,
        "web_search_calls": 2,
        **overrides,
    }


def test_pricing_uses_returned_model_and_cached_tokens_and_is_immutable():
    store = MemoryRuntimeStateStore()
    settings = _settings()
    assert record_openai_response(PROJECT, _response(), settings=settings, now=NOW, store=store)

    # A duplicate with changed settings/usage must not overwrite the captured estimate.
    assert not record_openai_response(
        PROJECT, _response(output_tokens=999), settings=_settings(workspace_llm_cost_tariffs_json=""),
        now=NOW, store=store,
    )
    view = workspace_llm_costs(PROJECT, now=NOW, store=store)
    total = view.periods["7"]
    assert total.request_count == total.priced_request_count == 1
    # 600 uncached + 400 cached + 100 output (including reasoning) + two search calls.
    assert total.estimated_cost_usd == pytest.approx(0.02032)
    assert total.daily[-1].by_task[0].model_dump() == {
        "task": "DISCOVERY",
        "request_count": 1,
        "priced_request_count": 1,
        "estimated_cost_usd": pytest.approx(0.02032),
    }
    assert view.periods["30"].estimated_cost_usd == total.estimated_cost_usd


def test_periods_preserve_utc_dates_partial_estimates_and_absence():
    store = MemoryRuntimeStateStore()
    settings = _settings()
    # Captured after midnight UTC; the provider placed it just before midnight.
    before_midnight = NOW - timedelta(minutes=10)
    assert record_openai_response(
        PROJECT, _response(provider_created_at=before_midnight.timestamp()),
        settings=settings, now=NOW, store=store,
    )
    assert record_openai_response(
        PROJECT, _response(response_id="unpriced", provider_created_at=before_midnight.timestamp(),
                           task="telegram_audience_fit", service_tier="unconfigured"),
        settings=settings, now=NOW, store=store,
    )
    assert record_openai_response(
        PROJECT, _response(response_id="fourteen-days", task="action_auto_prepare"),
        settings=settings, now=NOW - timedelta(days=14), store=store,
    )
    assert record_openai_response(
        PROJECT, _response(response_id="outside-window"),
        settings=settings, now=NOW - timedelta(days=30), store=store,
    )
    assert record_openai_response(
        PROJECT, _response(response_id="later-today"),
        settings=settings, now=NOW + timedelta(hours=1), store=store,
    )

    view = workspace_llm_costs(PROJECT, now=NOW.astimezone(timezone(timedelta(hours=-5))), store=store)
    short, long = view.periods["7"], view.periods["30"]
    assert view.timezone == "UTC"
    assert short.start == date(2026, 11, 24)
    assert short.end == long.end == date(2026, 11, 30)
    assert long.start == date(2026, 11, 1)
    assert len(short.daily) == 7 and len(long.daily) == 30
    assert (short.request_count, short.priced_request_count) == (2, 1)
    assert (long.request_count, long.priced_request_count) == (3, 2)
    assert long.estimated_cost_usd == pytest.approx(0.04064)
    assert short.daily[-1].request_count == 0
    assert short.daily[-1].estimated_cost_usd is None
    assert short.daily[-2].day == before_midnight.date()
    assert [(item.task, item.estimated_cost_usd) for item in short.daily[-2].by_task] == [
        ("DISCOVERY", pytest.approx(0.02032)), ("AUDIENCE", None)
    ]
    assert long.daily[-15].by_task[0].task == "DRAFTING"


@pytest.mark.parametrize(
    "changes",
    [
        {"response_model": None, "model": "actual-model"},
        {"service_tier": None},
        {"input_tokens": None},
        {"input_tokens": 10_001},
        {"cached_input_tokens": None},
        {"cached_input_tokens": 1_001},
        {"output_tokens": True},
        {"web_search_calls": None},
        {"unsupported_usage": True},
    ],
)
def test_unpriceable_responses_are_recorded_without_a_fake_zero(changes):
    store = MemoryRuntimeStateStore()
    assert record_openai_response(
        PROJECT, _response(**changes), settings=_settings(), now=NOW, store=store,
    )
    period = workspace_llm_costs(PROJECT, now=NOW, store=store).periods["7"]
    assert period.request_count == 1
    assert period.priced_request_count == 0
    assert period.estimated_cost_usd is None
    assert period.daily[-1].by_task[0].estimated_cost_usd is None


def test_feature_is_opt_in_scoped_and_deduplicated_when_fallback_crosses_midnight():
    store = MemoryRuntimeStateStore()
    settings = _settings()
    disabled = _settings(workspace_llm_cost_operator_account_id=None)
    assert not workspace_llm_costs_enabled(PROJECT, disabled)
    assert not workspace_llm_costs_enabled(OTHER_PROJECT, settings)
    assert not record_openai_response(PROJECT, _response(), settings=disabled, now=NOW, store=store)
    assert not record_openai_response(OTHER_PROJECT, _response(), settings=settings, now=NOW, store=store)
    assert not record_openai_response(
        PROJECT, _response(response_id=None), settings=settings, now=NOW, store=store,
    )
    trusted_previous = NOW - timedelta(days=1)
    assert record_openai_response(PROJECT, _response(), settings=settings, now=trusted_previous, store=store)
    # If transport omitted the timestamp, storage may get a second day key;
    # the reporting layer still counts the response once.
    assert record_openai_response(PROJECT, _response(), settings=settings, now=NOW, store=store)
    own = workspace_llm_costs(PROJECT, now=NOW, store=store).periods["7"]
    other = workspace_llm_costs(OTHER_PROJECT, now=NOW, store=store).periods["7"]
    assert own.request_count == 1 and own.daily[-2].request_count == 1
    assert own.daily[-1].request_count == other.request_count == 0
    assert other.estimated_cost_usd is None


def test_sub_micro_dollar_usage_does_not_round_to_zero():
    store = MemoryRuntimeStateStore()
    settings = _settings()
    tariffs = json.loads(settings.workspace_llm_cost_tariffs_json)
    rates = tariffs["models"]["actual-model"]["default"]
    rates["input_per_million"] = "0.001"
    rates["cached_input_per_million"] = "0.001"
    settings = _settings(workspace_llm_cost_tariffs_json=json.dumps(tariffs))
    assert record_openai_response(
        PROJECT, _response(input_tokens=1, cached_input_tokens=0, output_tokens=0, web_search_calls=0),
        settings=settings, now=NOW, store=store,
    )
    total = workspace_llm_costs(PROJECT, now=NOW, store=store).periods["7"]
    assert total.estimated_cost_usd == pytest.approx(1e-9, abs=1e-15)
