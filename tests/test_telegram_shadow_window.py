"""One bounded post-deploy activation. All accounts, workers and data are synthetic."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import SecretStr
from test_telegram_searxng import NOW, SIX, _active, _measure, _service

from app import telegram_search_shadow as shadow
from app import telegram_shadow_window as window
from app import workspace_llm_cost_pilot as scope
from app.autonomy_schemas import GrowthMandateView
from app.config import Settings
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_shadow_report import _output, render_html

SHA = "a" * 40
WEEK = timedelta(days=7)
SENDER = "customer_telegram_connection"
GRANT = "customer_telegram_automation_authorization"


@pytest.fixture
def live_shape(monkeypatch):
    store = MemoryRuntimeStateStore()
    product, project = _active(store)
    owner, key = uuid4(), str(project)
    monkeypatch.setattr(scope, "_PROJECT_ID", key)
    monkeypatch.setattr(scope, "_PRODUCT_ID", str(product.id))
    settings = Settings(
        _env_file=None, app_env="production", runtime_storage="database", partizan_release_sha=SHA,
        workspace_llm_cost_operator_account_id=owner, workspace_llm_cost_project_id=project,
        telegram_searxng_enabled=True,
    )
    monkeypatch.setattr(shadow, "get_settings", lambda: settings)
    monkeypatch.setattr("app.telegram_searxng.get_settings", lambda: settings)
    store.put(scope.CUSTOMER_PROJECT_NAMESPACE, key, {
        **store.get(scope.CUSTOMER_PROJECT_NAMESPACE, key), "customer_account_id": str(owner),
        "customer_token_hash": sha256(b"synthetic").hexdigest(),
    })
    store.put(scope.CUSTOMER_ACCOUNT_NAMESPACE, str(owner), {"id": str(owner), "project_ids": [key]})
    store.put(scope.CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{owner}:{key}", {
        "account_id": str(owner), "project_id": key, "customer_token": "synthetic",
    })
    store.put(SENDER, key, {
        **store.get(SENDER, key), "project_id": key, "connected_at": (NOW - SIX).isoformat(),
    })
    store.put(GRANT, key, {"project_id": key, "status": "ENABLED", "allow_community_joins": False})
    _measure(store, product, project, NOW, ready=6, pending_groups=3)
    return store, settings, key


def _manage(env, action="start", now=NOW):
    return window.manage(*env[:2], expected_release=SHA, action=action, now=now)


async def test_once_real_observer_no_additional_search_and_no_restart(live_shape):
    store, settings, key = live_shape
    before = deepcopy(store._payloads)
    assert shadow.private_observation_report(store, now=NOW) is None
    assert shadow.observe_web(store, NOW) is None
    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(_manage, (live_shape, live_shape)))
    assert outcomes.count("started") == 1 and set(outcomes) <= {"started", "existing", "conflict"}
    assert shadow.private_observation_report(store, now=NOW)["status"] == "EMPTY"
    service, transport = _service(store)
    await service.run_once(now=NOW)
    transport.assert_not_awaited()
    other = {k: v for k, v in store._payloads.items() if k[0] not in {shadow.JOURNAL, window.CONTROL}}
    assert other == before
    saved = deepcopy(store._payloads)
    report = shadow.private_observation_report(store, now=NOW)
    row, = report["rows"]
    assert row["a"] == "WAIT" and row["b"] == "COLLECT"
    assert _output(report)["summary"]["growth_a"]["additions"]["communities"]["sum"] is None
    assert key not in render_html(report)
    assert _manage(live_shape, now=NOW + WEEK) == "existing"
    assert window.load(store, settings, NOW + WEEK) is None
    assert shadow.private_observation_report(store, now=NOW + WEEK)["status"] == "FINISHED"
    settings.partizan_release_sha = "b" * 40
    assert window.load(store, settings, NOW + SIX) is None
    other = shadow.private_observation_report(store, now=NOW + SIX)
    assert other["status"] == "OTHER_RELEASE" and _output(other)["rows"]
    assert store._payloads == saved


@pytest.mark.parametrize("field,value", [
    ("app_env", "local"), ("runtime_storage", "memory"), ("partizan_release_sha", "b" * 40),
    ("workspace_llm_cost_operator_account_id", uuid4()), ("workspace_llm_cost_project_id", uuid4()),
    ("telegram_search_shadow_json", SecretStr("existing")), ("telegram_searxng_enabled", False),
])
def test_no_activation_on_configuration_conflicts(live_shape, field, value):
    store, settings, _ = live_shape
    setattr(settings, field, value)
    before = deepcopy(store._payloads)
    assert _manage(live_shape) == "blocked"
    assert store._payloads == before


@pytest.mark.parametrize("ns,patch", [
    (SENDER, {"status": "DISCONNECTED"}), (SENDER, {"telegram_user_id": True}),
    (SENDER, {"connected_at": None}), (SENDER, {"project_id": str(uuid4())}),
    (GRANT, {"status": "PAUSED"}), (GRANT, {"status": "REVOKED"}),
    (scope.CUSTOMER_PROJECT_NAMESPACE, {"channel_publisher_modes": {"TELEGRAM": "MANAGED"}}),
    (scope.CUSTOMER_PROJECT_NAMESPACE, {"customer_token_hash": "invalid"}),
])
def test_verify_live_scope_before_start(live_shape, ns, patch):
    store, _, key = live_shape
    store.put(ns, key, {**store.get(ns, key), **patch})
    before = deepcopy(store._payloads)
    assert _manage(live_shape) == "blocked"
    assert store._payloads == before


@pytest.mark.parametrize("ns,patch", [
    (SENDER, {"telegram_user_id": 999}), (GRANT, {"allow_community_joins": True}),
    (scope.CUSTOMER_PROJECT_NAMESPACE, {"access_recovered_at": NOW.isoformat()}),
])
def test_pin_before_first_measurement(live_shape, ns, patch):
    store, settings, key = live_shape
    assert _manage(live_shape) == "started"
    assert window.load(store, settings, NOW, project=str(uuid4())) is None
    store.put(ns, key, {**store.get(ns, key), **patch})
    assert shadow.observe_web(store, NOW) is None
    assert shadow.private_observation_report(store, now=NOW) is None
    assert not store.get(shadow.JOURNAL, key)["events"]


def test_never_overwrite_previous_journal(live_shape):
    store, _, key = live_shape
    store.put(shadow.JOURNAL, key, {"previous": True})
    before = deepcopy(store._payloads)
    assert _manage(live_shape) == "conflict"
    assert store._payloads == before


def test_stop_between_decision_and_commit_is_final(live_shape, monkeypatch):
    store, _, key = live_shape
    assert _manage(live_shape) == "started"
    sample = shadow.observe_web(store, NOW)
    original = store.replace_snapshots

    def stop_first(changes):
        assert _manage(live_shape, "stop") == "stopped"
        return original(changes)

    monkeypatch.setattr(store, "replace_snapshots", stop_first)
    shadow.finish_web(store, sample, NOW)
    assert shadow.private_observation_report(store, now=NOW)["status"] == "STOPPED"
    assert _manage(live_shape, now=NOW + SIX) == "existing"
    assert not store.get(shadow.JOURNAL, key)["events"]


def test_cli_unknown_outcome_omits_details_and_never_retries(monkeypatch, capsys, live_shape):
    store, settings, _ = live_shape
    monkeypatch.setattr(window, "get_settings", lambda: settings)
    monkeypatch.setattr(window, "get_runtime_store", lambda: store)
    calls = []

    def lost(rows):
        calls.append(rows)
        raise RuntimeError("private details")

    monkeypatch.setattr(store, "insert_snapshots", lost)
    assert window.main(["--action", "start", "--expected-release", SHA]) == 2
    out, err = capsys.readouterr()
    assert len(calls) == 1 and out == "unconfirmed\n" and not err


@pytest.mark.parametrize("change", [
    "ok", "manual", "rerun", "stale", "other_branch", "other_base", "other_ref", "unknown",
    "ci_rerun", "ci_pr", "ci_failed", "ci_stale", "missing_event",
])
def test_activation_only_for_the_reviewed_first_deployment(change, tmp_path):
    # Exercise only the optional tail with fake git and SSH, never the deployment itself.
    source = (Path(__file__).parents[1] / "tools/deploy_prod_remote.sh").read_text()
    assert source.index("production deployment verified at") < source.index("# One consented")
    body = source[source.index("# One consented"):]
    fake = r"""
set -euo pipefail
PARTIZAN_RELEASE_SHA=$GITHUB_SHA
DEPLOY_PATH=/example
REMOTE_COMPOSE=mock
RELEASE_ENV=mock
git() {
  case "$1" in
    rev-parse) echo "$GITHUB_SHA" ;;
    cat-file) printf 'tree x\nparent %s\nparent %s\n\nsubject\n' "$BASE" "$GITHUB_SHA" ;;
    log) echo "Merge pull request #123 from vladimirutkin2mn-lgtm/codex/$BRANCH" ;;
    ls-remote) printf '%s\trefs/heads/main\n' "$MAIN" ;;
    *) exit 2 ;;
  esac
}
ssh_remote() {
  [[ "$1" == *"exec -T autonomous-growth-worker python -B -m app.telegram_shadow_window --action start"* ]]
  echo invoked >&3
  if [[ "$TEST" == unknown ]]; then echo private; return 1; fi
  echo started
}
exec 3>&1
"""
    event = tmp_path / "event.json"
    if change != "missing_event":
        event.write_text(json.dumps({"workflow_run": {
            "run_attempt": 2 if change == "ci_rerun" else 1,
            "event": "pull_request" if change == "ci_pr" else "push",
            "head_branch": "main", "head_sha": "b" * 40 if change == "ci_stale" else SHA,
            "conclusion": "failure" if change == "ci_failed" else "success",
        }}))
    env = {
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_REPOSITORY": "vladimirutkin2mn-lgtm/Partizan_bot", "GITHUB_WORKFLOW": "Deploy production",
        "GITHUB_SHA": SHA, "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_EVENT_NAME": "workflow_run", "BRANCH": "telegram-shadow-observe-ab-20261228",
        "BASE": "ba62cac3a4c5b7d239ae832bf92eb1aa2ce31c92", "MAIN": SHA, "TEST": change,
    }
    env.update({
        "manual": {"GITHUB_EVENT_NAME": "workflow_dispatch"}, "rerun": {"GITHUB_RUN_ATTEMPT": "2"},
        "stale": {"MAIN": "b" * 40}, "other_branch": {"BRANCH": "another"},
        "other_base": {"BASE": "b" * 40}, "other_ref": {"GITHUB_REF": "refs/heads/feature"},
    }.get(change, {}))
    check = subprocess.run(["bash", "-c", fake + body], env=env, capture_output=True, text=True, check=True)
    assert check.stdout.count("invoked") == int(change in {"ok", "unknown"})
    assert ("observation started" in check.stdout) == (change == "ok")
    assert "private" not in check.stdout + check.stderr


def test_actual_owner_session_sees_only_saved_window(live_shape, monkeypatch):
    from datetime import datetime

    from fastapi.testclient import TestClient

    from app import customer_account_routes as routes
    from app.config import get_settings
    from app.customer_account import CUSTOMER_ACCOUNT_SESSION_COOKIE, CustomerAccountService
    from app.main import app

    store, settings, key = live_shape
    account = CustomerAccountService(store)
    monkeypatch.setattr(routes, "customer_account_service", account)
    monkeypatch.setattr(routes, "get_runtime_store", lambda: store)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(routes, "datetime", Clock)
    session = account._create_session(settings.workspace_llm_cost_operator_account_id)
    client = TestClient(app, base_url="https://workspace.test")
    client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, session)
    url = f"/customer/workspace/{key}/telegram-search-observation"
    assert client.get(url).status_code == 404
    assert _manage(live_shape) == "started"
    shadow.finish_web(store, shadow.observe_web(store, NOW), NOW)
    before = deepcopy(store._payloads)
    page = client.get(url)
    assert page.status_code == 200 and "Собрать адреса" in page.text
    assert not any(value in page.text for value in (key, "synthetic", session, "55555", SHA))
    assert before == store._payloads
    store.put(SENDER, key, {**store.get(SENDER, key), "telegram_user_id": 456})
    assert client.get(url).status_code == 404


def test_both_stages_share_a_single_window_and_count_no_manual_run(live_shape):
    store, _, key = live_shape
    product = scope._PRODUCT_ID
    assert _manage(live_shape) == "started"
    mandate = GrowthMandateView.model_validate(store.get("growth_mandate", product))
    binding = shadow.initial_binding(store, mandate, key, NOW)
    sample = shadow.observe_adaptive(store, product, key, None, NOW, binding)
    record = store.get(shadow.REFRESH_NAMESPACE, product)
    manual = {**record, "manual_search": True}
    store.put(shadow.REFRESH_NAMESPACE, product, manual)
    shadow.finish_adaptive(store, sample, False, NOW, record=manual, peers=(set(), set()))
    assert shadow.observe_web(store, NOW) is None
    assert not store.get(shadow.JOURNAL, key)["events"]
    store.put(shadow.REFRESH_NAMESPACE, product, record)
    for _ in range(2):
        shadow.finish_adaptive(store, sample, False, NOW, record=record, peers=(set(), set()))
    shadow.finish_web(store, shadow.observe_web(store, NOW), NOW)
    report = shadow.private_observation_report(store, now=NOW)
    assert {row["stage"] for row in report["rows"]} == {"ADAPTIVE", "WEB"}
    assert _output(report)["summary"]["growth_a"]["searches"] == 1
