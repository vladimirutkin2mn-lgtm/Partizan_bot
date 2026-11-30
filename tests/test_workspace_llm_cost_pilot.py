import os
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import pytest

from app import workspace_llm_cost_pilot as pilot
from app.config import Settings

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "tools/configure_workspace_llm_cost_pilot.sh"
_RELEASE = "a" * 40
_OWNER = UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
_TOKEN = "synthetic-test-token-never-printed"
_RAW_TARIFFS = """{
    "version": "reviewed-test",
    "models": {"test-model": {"default": {
        "input_per_million": "0.5", "cached_input_per_million": "0.05",
        "output_per_million": "3", "web_search_per_call": "0.01"
    }}}
}"""


class ReadOnlyRecords:
    def __init__(self):
        self.records = {
            (pilot.CUSTOMER_PROJECT_NAMESPACE, pilot._PROJECT_ID): {
                "id": pilot._PROJECT_ID,
                "product_id": pilot._PRODUCT_ID,
                "customer_account_id": str(_OWNER),
                "customer_token_hash": sha256(_TOKEN.encode()).hexdigest(),
            },
            (pilot.CUSTOMER_ACCOUNT_NAMESPACE, str(_OWNER)): {
                "id": str(_OWNER),
                "project_ids": [pilot._PROJECT_ID],
            },
            (pilot.CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{_OWNER}:{pilot._PROJECT_ID}"): {
                "account_id": str(_OWNER),
                "project_id": pilot._PROJECT_ID,
                "customer_token": _TOKEN,
            },
        }

    def get(self, namespace, key):
        return self.records.get((namespace, key))


def test_pilot_resolves_only_the_scoped_claimed_owner():
    store = ReadOnlyRecords()
    assert pilot.resolve_pilot_owner(store) == _OWNER
    project_key = (pilot.CUSTOMER_PROJECT_NAMESPACE, pilot._PROJECT_ID)
    store.records[project_key]["deleted_at"] = "2026-11-30"
    assert pilot.resolve_pilot_owner(store) is None
    store.records[project_key].pop("deleted_at")
    store.records[project_key]["product_id"] = str(_OWNER)
    assert pilot.resolve_pilot_owner(store) is None
    store.records[project_key]["product_id"] = pilot._PRODUCT_ID
    access_key = (pilot.CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{_OWNER}:{pilot._PROJECT_ID}")
    store.records[access_key]["customer_token"] = "stale-token"
    assert pilot.resolve_pilot_owner(store) is None
    store.records.pop(access_key)
    assert pilot.resolve_pilot_owner(store) is None
    store.records.pop(project_key)
    assert pilot.resolve_pilot_owner(store) is None


def test_pilot_cli_checks_release_and_verifies_running_config(monkeypatch, tmp_path, capsys):
    store = ReadOnlyRecords()
    card = tmp_path / "tariffs.json"
    card.write_text(_RAW_TARIFFS)
    settings = Settings(_env_file=None, app_env="production", runtime_storage="database",
                        partizan_release_sha=_RELEASE)
    monkeypatch.setattr(pilot, "get_runtime_store", lambda: store)
    monkeypatch.setattr(pilot, "get_settings", lambda: settings)
    monkeypatch.setattr(pilot, "_RATE_CARD", card)
    monkeypatch.setattr(sys, "argv", ["pilot", "--expected-release", _RELEASE])
    assert pilot.main() == 0
    captured = capsys.readouterr()
    assert captured.out == pilot.render_env_stanza(_OWNER, _RAW_TARIFFS)
    assert _TOKEN not in captured.out + captured.err

    monkeypatch.setattr(sys, "argv", ["pilot", "--expected-release", _RELEASE, "--verify"])
    assert pilot.main() == 2
    assert not capsys.readouterr().out
    settings.workspace_llm_cost_project_id = UUID(pilot._PROJECT_ID)
    settings.workspace_llm_cost_operator_account_id = _OWNER
    settings.workspace_llm_cost_tariffs_json = pilot.reviewed_tariffs(_RAW_TARIFFS)
    assert pilot.main() == 0
    assert not capsys.readouterr().out

    settings.partizan_release_sha = "b" * 40
    assert pilot.main() == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert str(_OWNER) not in captured.err


@pytest.fixture
def production_fixture(tmp_path):
    env_file = tmp_path / ".env.prod"
    env_file.write_bytes(b"UNRELATED_SECRET='synthetic ${literal} # value'\nUNRELATED_TOGGLE=false")
    env_file.chmod(0o600)
    fake_compose = tmp_path / "fake-compose"
    fake_compose.write_text(
        "#!/usr/bin/env bash\n"
        "set -eu\n"
        "printf '%s\\n' \"$@\" > compose-args\n"
        "[[ \"${FAKE_MODIFY_ENV:-}\" != true ]] || printf '\\nNEW_SETTING=yes\\n' >> .env.prod\n"
        "printf '%s' \"$FAKE_STANZA\"\n"
    )
    fake_compose.chmod(0o700)
    return env_file, fake_compose


def run_helper(production_fixture, *, stanza, modifies_env=False):
    env_file, fake_compose = production_fixture
    return subprocess.run(
        ["bash", str(_SCRIPT), str(fake_compose), "-f", "production-overlay.yml"],
        cwd=env_file.parent,
        env={
            **os.environ,
            "PARTIZAN_RELEASE_SHA": _RELEASE,
            "FAKE_STANZA": stanza,
            "FAKE_MODIFY_ENV": "true" if modifies_env else "false",
        },
        capture_output=True, text=True, check=False,
    )


def test_host_setup_is_scoped_atomic_and_idempotent(production_fixture):
    env_file, _ = production_fixture
    before = env_file.read_bytes()
    stanza = pilot.render_env_stanza(_OWNER, _RAW_TARIFFS)
    result = run_helper(production_fixture, stanza=stanza)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "applied\n"
    assert str(_OWNER) not in result.stdout + result.stderr
    assert env_file.read_bytes().startswith(before + b"\n")
    assert env_file.read_text().endswith(stanza)
    assert env_file.stat().st_mode & 0o777 == 0o600
    args = (env_file.parent / "compose-args").read_text().splitlines()
    assert args == ["-f", "production-overlay.yml", "run", "--rm", "--no-deps", "-T", "api",
                    "python", "-B", "-m", "app.workspace_llm_cost_pilot",
                    "--expected-release", _RELEASE]

    applied = env_file.read_bytes()
    (env_file.parent / "compose-args").unlink()
    assert run_helper(production_fixture, stanza=stanza).stdout == "preserved\n"
    assert env_file.read_bytes() == applied
    assert not (env_file.parent / "compose-args").exists()


@pytest.mark.parametrize("existing", [
    "\nWORKSPACE_LLM_COST_PROJECT_ID=\n",
    "\n export WORKSPACE_LLM_COST_TARIFFS_JSON = 'custom'\n",
    "\nWORKSPACE_LLM_COST_OPERATOR_ACCOUNT_ID\n",
])
def test_host_setup_never_overwrites_explicit_or_partial_settings(production_fixture, existing):
    env_file, _ = production_fixture
    content = env_file.read_text() + existing
    env_file.write_text(content)
    result = run_helper(production_fixture, stanza=pilot.render_env_stanza(_OWNER, _RAW_TARIFFS))
    assert result.stdout == "preserved\n"
    assert env_file.read_text() == content
    assert not (env_file.parent / "compose-args").exists()


def test_host_setup_noops_without_workspace_and_rejects_bad_output_or_concurrent_edit(production_fixture):
    env_file, _ = production_fixture
    original = env_file.read_bytes()
    assert run_helper(production_fixture, stanza="").stdout == "unavailable\n"
    assert env_file.read_bytes() == original
    result = run_helper(production_fixture, stanza="OPENAI_API_KEY=not-a-pilot-setting")
    assert result.returncode != 0
    assert "not-a-pilot-setting" not in result.stdout + result.stderr
    assert env_file.read_bytes() == original
    stance = pilot.render_env_stanza(_OWNER, _RAW_TARIFFS)
    result = run_helper(production_fixture, stanza=stance, modifies_env=True)
    assert result.returncode != 0
    assert env_file.read_bytes() == original + b"\nNEW_SETTING=yes\n"
    assert list(env_file.parent.glob(".env.prod.llm-costs.*")) == []
