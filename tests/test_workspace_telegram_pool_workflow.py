import re
import shlex
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

WORKFLOW = Path(".github/workflows/workspace-telegram-pool.yml").read_text()
RELEASE = "a" * 40


def test_pool_access_requires_manual_main_dispatch_to_production():
    triggers = WORKFLOW.split("\non:\n")[1].split("\npermissions:")[0]
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == ["workflow_dispatch"]
    assert "type: choice" in triggers and "default: status" in triggers
    assert re.findall(r"^          - (.+)$", triggers, re.MULTILINE) == [
        "status", "enable-registration-only", "revoke",
    ]
    assert "github.ref == 'refs/heads/main'" in WORKFLOW
    assert "environment: production" in WORKFLOW
    assert "group: partizan-production" in WORKFLOW
    assert "contents: read" in WORKFLOW and ": write" not in WORKFLOW
    assert "upload-artifact" not in WORKFLOW
    assert "git/ref/heads/main" in WORKFLOW


def _run(tmp_path: Path, action: str, result: str, **env):
    # Run the actual step bodies with no network access or deployment credentials.
    steps = [dedent(block) for block in re.findall(r"run: \|\n((?:          .*\n|\n)+)", WORKFLOW)]
    assert len(steps) == 2
    stubs = """
        gh() { echo "$MAIN_SHA"; }
        ssh() {
            printf '%s\\n' "$@" > invocation
            echo "private-stderr" >&2
            echo "$RESULT"
            return "$SSH_RC"
        }
    """
    run = subprocess.run(
        ["bash", "-c", stubs + "\n".join(steps)],
        text=True,
        capture_output=True,
        cwd=tmp_path,
        env={
            "POOL_ACTION": action, "GITHUB_SHA": RELEASE, "MAIN_SHA": RELEASE,
            "GITHUB_REPOSITORY": "test/test", "RESULT": result, "SSH_RC": "0",
            "RUNNER_TEMP": str(tmp_path), "DEPLOY_HOST": "user@invalid",
            "DEPLOY_PATH": "/test path", "DEPLOY_SSH_KEY": "private-key",
            "DEPLOY_SSH_KNOWN_HOSTS": "private-host", **env,
        },
    )
    assert "private-" not in run.stdout + run.stderr
    assert not list(tmp_path.glob("partizan-ssh.*"))
    return run


@pytest.mark.parametrize("action,result", [
    ("status", "disabled"), ("status", "enabled"),
    ("enable-registration-only", "enabled"), ("revoke", "disabled"),
])
def test_only_fixed_release_scoped_command(tmp_path, action, result):
    run = _run(tmp_path, action, result)
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == f"Workspace Telegram pool access is {result}"
    invocation = (tmp_path / "invocation").read_text().splitlines()
    assert "StrictHostKeyChecking=yes" in invocation
    assert any(flag.startswith("UserKnownHostsFile=") for flag in invocation)
    cli_action = "enable-publish-only" if action == "enable-registration-only" else action
    assert shlex.split(invocation[-1]) == [
        "cd", "--", "/test path", "&&", "bash", "tools/compose_shared_host.sh",
        "exec", "-T", "api", "python", "-B", "-m", "app.workspace_telegram_pool_grant",
        "--action", cli_action, "--expected-release", RELEASE,
    ]


@pytest.mark.parametrize("env", [
    {"MAIN_SHA": "b" * 40}, {"GITHUB_SHA": "abc", "MAIN_SHA": "abc"},
    {"DEPLOY_SSH_KNOWN_HOSTS": ""}, {"POOL_ACTION": "status; echo bad"},
])
def test_bad_requests_stop_before_ssh(tmp_path, env):
    assert _run(tmp_path, "enable-registration-only", "enabled", **env).returncode != 0
    assert not (tmp_path / "invocation").exists()


@pytest.mark.parametrize("result,rc", [
    ("enabled\nprivate-output", "0"), ("disabled", "0"), ("enabled", "1"), ("unavailable", "2"),
])
def test_unexpected_or_failed_remote_result_is_redacted_and_fails(tmp_path, result, rc):
    assert _run(tmp_path, "enable-registration-only", result, SSH_RC=rc).returncode != 0
