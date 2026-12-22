"""The same read-only script runs inside each deployed container."""

import json

import pytest

from app import config, openai_usage, runtime_store, search
from app.telegram_writer_v18 import PROMPT_VERSION
from tools.check_telegram_writer_runtime import PROBE


def _probe(monkeypatch, capsys, **overrides):
    def forbidden(*args, **kwargs):
        pytest.fail("The configuration probe must not construct a client or access product state")

    settings = config.Settings(_env_file=None, **{
        "telegram_paid_discovery_enabled": False,
        "telegram_paid_discovery_monthly_budget_usd": "41.321",
        "telegram_paid_discovery_query_reservation_usd": "0.821",
        "search_provider": "openai",
        "openai_api_key": "synthetic-key-do-not-log",
        "search_model": "synthetic-model-do-not-log",
        "openai_task_models": "",
        **overrides,
    })
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(openai_usage, "get_settings", lambda: settings)
    monkeypatch.setattr(search.OpenAIWebSearchProvider, "__init__", forbidden)
    monkeypatch.setattr(runtime_store, "get_runtime_store", forbidden)
    monkeypatch.setenv("PARTIZAN_RELEASE_SHA", "test-release")
    exec(PROBE, {})
    output = capsys.readouterr()
    assert not output.err
    for private in ("do-not-log", "41.321", "0.821"):
        assert private not in output.out
    report = json.loads(output.out)
    assert report["release_sha"] == "test-release"
    assert report["message_prompt_version"] == PROMPT_VERSION
    for counter in ("probe_llm_calls", "probe_telegram_calls", "probe_production_writes"):
        assert report[counter] == 0
    result = report["telegram_paid_discovery_configuration"]
    assert all(type(value) is bool for value in result.values())
    assert result["project_eligibility_checked"] is False
    return result


def test_budget_and_provider_configuration_never_imply_operator_permission(monkeypatch, capsys):
    assert _probe(monkeypatch, capsys) == {
        "operator_enabled": False,
        "project_restricted": False,
        "monthly_budget_positive": True,
        "query_reservation_positive": True,
        "monthly_budget_fits_one_reservation": True,
        "web_provider_configured": True,
        "project_eligibility_checked": False,
    }


@pytest.mark.parametrize(("monthly", "estimate", "expected"), [
    (None, "2", (False, True, False)),
    ("2", None, (True, False, False)),
    ("0", "-1", (False, False, False)),
    ("1", "1.001", (True, True, False)),
    ("1", "1", (True, True, True)),
])
def test_operator_permission_is_separate_from_budget(monkeypatch, capsys, monthly, estimate, expected):
    report = _probe(
        monkeypatch, capsys, telegram_paid_discovery_enabled=True,
        telegram_paid_discovery_monthly_budget_usd=monthly,
        telegram_paid_discovery_query_reservation_usd=estimate,
    )
    assert report["operator_enabled"] is True
    assert (
        report["monthly_budget_positive"], report["query_reservation_positive"],
        report["monthly_budget_fits_one_reservation"],
    ) == expected


@pytest.mark.parametrize(("overrides", "configured"), [
    ({"search_provider": "mock"}, False),
    ({"openai_api_key": None}, False),
    ({"openai_api_key": " "}, False),
    ({"search_model": ""}, False),
    ({"search_model": "", "openai_task_models": "telegram_paid_discovery=override-do-not-log"}, True),
])
def test_effective_web_search_configuration(monkeypatch, capsys, overrides, configured):
    assert _probe(monkeypatch, capsys, **overrides)["web_provider_configured"] is configured


def test_scope_report_does_not_disclose_the_project(monkeypatch, capsys):
    scope = _probe(monkeypatch, capsys, telegram_paid_discovery_project_id="do-not-log")
    assert scope["project_restricted"] and not scope["project_eligibility_checked"]
