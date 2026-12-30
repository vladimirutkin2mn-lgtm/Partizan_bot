"""Run the actual Actions shell on synthetic hosts. Never contact GitHub or a worker."""

import json
import re
import shlex
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from tools.telegram_source_summary import SOURCES, summary

WORKFLOW = Path(".github/workflows/telegram-source-check.yml").read_text()
RELEASE = "b" * 40
ROW = {
    "source": "SEARXNG", "status": "COMPLETED", "reason": "RESERVED",
    "attempted": True, "recorded_at": "2026-12-26T03:01:00+00:00",
    "engine": "bing", "language": "en", "surface": "GROUP",
    "checked": 4, "found": 3, "added": 1, "rejected": {"KNOWN": 2},
}


def test_only_owner_manual_dispatch_on_current_main_with_read_only_default():
    triggers = WORKFLOW.split("\non:\n")[1].split("\npermissions:")[0]
    assert re.findall(r"^  (\w+):", triggers, re.MULTILINE) == ["workflow_dispatch"]
    choices = set(re.findall(r"^          - (.+)$", triggers, re.MULTILINE))
    assert choices == SOURCES | {"ALL", "GOOGLE_COMPARE"}
    assert "execute:" in triggers and "type: boolean" in triggers and "default: false" in triggers
    assert "github.ref == 'refs/heads/main'" in WORKFLOW
    assert "github.actor == github.repository_owner" in WORKFLOW
    assert "github.triggering_actor == github.repository_owner" in WORKFLOW
    assert "environment: production" in WORKFLOW and "group: partizan-production" in WORKFLOW
    assert "cancel-in-progress: false" in WORKFLOW and "persist-credentials: false" in WORKFLOW
    assert "contents: read" in WORKFLOW and ": write" not in WORKFLOW
    assert "upload-artifact" not in WORKFLOW and "git/ref/heads/main" in WORKFLOW
    assert "project_id" not in WORKFLOW and "product_id" not in WORKFLOW


def _run(tmp_path, **overrides):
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
    (tmp_path / "tools").symlink_to(Path("tools").resolve(), target_is_directory=True)
    source = overrides.get("SOURCE", "SEARXNG")
    result = json.dumps(dict(source=source, state="COMPLETED", reports=[{**ROW, "source": source}]))
    run = subprocess.run(
        ["bash", "-c", stubs + "\n".join(steps)], text=True, capture_output=True, cwd=tmp_path,
        env={
            "GITHUB_SHA": RELEASE, "MAIN_SHA": RELEASE, "GITHUB_REPOSITORY": "test/test",
            "GITHUB_RUN_ID": "987654", "GITHUB_RUN_ATTEMPT": "1", "SOURCE": "SEARXNG", "EXECUTE": "false",
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), "RUNNER_TEMP": str(tmp_path),
            "DEPLOY_HOST": "user@invalid", "DEPLOY_PATH": "/test path", "DEPLOY_SSH_KEY": "private-key",
            "DEPLOY_SSH_KNOWN_HOSTS": "private-host", "RESULT": result, "SSH_RC": "0", **overrides,
        },
    )
    assert "private-" not in run.stdout + run.stderr
    assert not list(tmp_path.glob("telegram-source.*"))
    return run


@pytest.mark.parametrize("execute", ["false", "true"])
@pytest.mark.parametrize("source", sorted(SOURCES | {"ALL"}))
def test_exact_invocation_and_public_summary(tmp_path, execute, source):
    reports = [{**ROW, "source": s} for s in (sorted(SOURCES) if source == "ALL" else [source])]
    run = _run(tmp_path, EXECUTE=execute, SOURCE=source, RESULT=json.dumps({
        "state": "COMPLETED", "source": source, "reports": reports,
    }))
    assert run.returncode == 0, run.stderr
    assert run.stdout == (tmp_path / "summary").read_text()
    assert ("Запуск" if execute == "true" else "Сохранённый отчёт") in run.stdout
    assert "2026-12-26 06:01:00" in run.stdout and "KNOWN 2" in run.stdout
    invocation = (tmp_path / "invocation").read_text().splitlines()
    assert "StrictHostKeyChecking=yes" in invocation and "BatchMode=yes" in invocation
    assert any(flag.startswith("UserKnownHostsFile=") for flag in invocation)
    assert shlex.split(invocation[-1]) == [
        "cd", "--", "/test path", "&&",
        "bash", "tools/compose_shared_host.sh", "exec", "-T", "autonomous-growth-worker",
        "python", "-m", "app.telegram_source_check", "--target", "femdom", "--source", source,
        "--expected-release", RELEASE, "--request-id", "987654",
        *(["--execute"] if execute == "true" else []), "--public",
    ]


@pytest.mark.parametrize("env", [
    {"EXECUTE": "1"}, {"SOURCE": "ALL --force"}, {"GITHUB_RUN_ATTEMPT": "2"},
    {"GITHUB_SHA": "bad", "MAIN_SHA": "bad"}, {"MAIN_SHA": "a" * 40},
    {"DEPLOY_SSH_KNOWN_HOSTS": ""}, {"GITHUB_RUN_ID": "1; bad"},
])
def test_refuse_before_ssh(tmp_path, env):
    assert _run(tmp_path, **env).returncode
    assert not (tmp_path / "invocation").exists()


@pytest.mark.parametrize("env", [
    {"SSH_RC": "2"}, {"RESULT": '{"source":"SEARXNG","state":"NO_DATA","reports":[]}\nprivate-text'},
    {"RESULT": json.dumps(dict(source="SEARXNG", state="COMPLETED", reports=[{**ROW, "query": "private-"}]))},
])
def test_invalid_and_failed_output_is_never_echoed(tmp_path, env):
    run = _run(tmp_path, **env)
    assert run.returncode
    output = tmp_path / "summary"
    assert not output.exists() or not output.read_text()


@pytest.mark.parametrize("overrides", [
    {"source": "POSTS"}, {"attempted": 1}, {"added": False}, {"found": -1}, {"checked": 2**64},
    {"detail": "private-failure"}, {"recorded_at": "private-when"}, {"reason": "private-status"},
    {"handles": ["private-peer"]}, {"rejected": {"private-key": 1}}, {"engine": "private-engine"},
])
def test_reject_untrusted_fields_and_wrong_source(overrides):
    report = dict(source="SEARXNG", state="COMPLETED", reports=[{**ROW, **overrides}])
    with pytest.raises(ValueError):
        summary(json.dumps(report).encode(), "SEARXNG", "false")


def test_skip_and_ambiguity_preserve_unknown_counts():
    row = dict(source="TGSTAT", status="FAILED", reason="TGSTAT_HTTP_429", attempted=None,
               recorded_at=ROW["recorded_at"], http_status=429)
    report = dict(source="ALL", state="PARTIAL", reports=[ROW, row])
    rendered = summary(json.dumps(report).encode(), "ALL", "true")
    assert "TGSTAT_HTTP_429 | — | — | — | — |" in rendered and "HTTP 429" in rendered
    report["reports"].append(ROW)
    with pytest.raises(ValueError):
        summary(json.dumps(report).encode(), "ALL", "false")


def test_worker_public_projection_and_runner_allowlists_agree():
    from typing import get_args

    from app.telegram_search_sources import SOURCES as WORKER_SOURCES
    from app.telegram_search_sources import Rejection, SourceReport
    from tools.telegram_source_summary import REASONS, REJECTIONS

    assert SOURCES == set(WORKER_SOURCES)
    assert REJECTIONS == set(get_args(Rejection))
    reasons = SourceReport.model_fields["reason"].annotation
    assert {reason for group in get_args(reasons) for reason in get_args(group)} <= REASONS
    report = SourceReport.model_validate({
        **ROW, "query": "private-text", "handles": ["privatepeer"], "category": "tech",
        "rows": [{"rank": 1, "reason": "KNOWN", "url": "https://t.me/privatepeer"}],
    })
    payload = dict(source="SEARXNG", state="COMPLETED", reports=[report.export(None, public=True)])
    rendered = summary(json.dumps(payload).encode(), "SEARXNG", "true")
    assert "private" not in rendered and "tech" not in rendered
    assert "KNOWN 2" in rendered


@pytest.mark.parametrize("execute", ["true", "false"])
def test_comparison_dispatch_and_no_private_output(tmp_path, execute):
    key = "b" * 24
    run = _run(tmp_path, SOURCE="GOOGLE_COMPARE", EXECUTE=execute, BING_ATTEMPT=key, RESULT=json.dumps(
        {"state": "COMPLETED", "reason": None, "checked": 5, "found": 3, "extra": 2},
    ))
    assert run.returncode == 0 and "только у Google 2" in run.stdout
    assert key not in run.stdout
    cmd = shlex.split((tmp_path / "invocation").read_text().splitlines()[-1])
    assert cmd[-3:] == ["--bing-attempt", key, "--public"]
    assert ("--execute" in cmd) == (execute == "true")


@pytest.mark.parametrize(("source", "key"), [
    ("ALL", "a" * 24), ("SEARXNG", "a" * 24), ("GOOGLE_COMPARE", ""), ("GOOGLE_COMPARE", "a" * 24 + "; id")
])
def test_no_ambiguous_engine_or_arbitrary_query(tmp_path, source, key):
    assert _run(tmp_path, SOURCE=source, BING_ATTEMPT=key).returncode
    assert not (tmp_path / "invocation").exists()
