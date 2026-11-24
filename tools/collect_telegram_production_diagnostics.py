"""Collect scoped, redacted diagnostics over SSH; no mutations or provider calls.

Raw logs stay in memory. Only scoped structured events enter the report.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from app.telegram_production_diagnostics import clean, owned, timestamp

SERVICES = ("api", "autonomous-growth-worker", "paid-control-worker")
LOG_TAIL = 20000
LOG_HOURS = 24


class CollectionError(RuntimeError):
    pass


class ReleaseMismatch(CollectionError):
    pass


def remote(host, deploy_path, args, *, runner=subprocess.run):
    # Arguments are quoted once for the remote shell. No untrusted shell fragments.
    command = f"cd {shlex.quote(deploy_path)} && " + shlex.join(
        ["bash", "tools/compose_shared_host.sh", *args]
    )
    result = runner(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", host, command],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        # stderr may contain environment/secrets. Never echo it or exception text.
        raise CollectionError("REMOTE_READ_FAILED")
    return result.stdout


def scoped_events(raw, project_id, product_id):
    """Discard unstructured lines and foreign/unattributable JSON branches."""
    events, counters = [], {"lines_read": 0, "unstructured_lines": 0, "unscoped_records": 0}

    def without_foreign_nodes(value):
        if isinstance(value, dict):
            if (value.get("project_id") or value.get("product_id")) and not owned(
                value, project_id, product_id
            ):
                return None
            return {
                key: child
                for key, item in value.items()
                if (child := without_foreign_nodes(item)) is not None
            }
        if isinstance(value, list):
            return [child for item in value if (child := without_foreign_nodes(item)) is not None]
        return value

    def visit(value, envelope=None):
        if isinstance(value, list):
            for item in value:
                visit(item, envelope)
        elif isinstance(value, dict):
            if value.get("project_id") or value.get("product_id"):
                if owned(value, project_id, product_id):
                    # No wrapper message or sibling product data is emitted.
                    events.append({**(envelope or {}), **clean(without_foreign_nodes(value))})
                else:
                    counters["unscoped_records"] += 1
                return
            for key in ("decisions", "results", "audits"):
                if isinstance(value.get(key), list):
                    visit(value[key], envelope)

    for line in raw.splitlines():
        counters["lines_read"] += 1
        try:
            row = json.loads(line)
        except (ValueError, TypeError):
            counters["unstructured_lines"] += 1
            continue
        if isinstance(row, dict) and isinstance(row.get("message"), str):
            try:
                nested = json.loads(row["message"])
            except (ValueError, TypeError):
                counters["unstructured_lines"] += 1
                continue
            envelope = clean({k: row[k] for k in ("timestamp", "level") if k in row})
            visit(nested, envelope)
        else:
            visit(row)
    return events, counters


def collect(project_id, expected_release, host, deploy_path, *, reader=remote):
    project_id = str(UUID(str(project_id)))
    if not re.fullmatch(r"[0-9a-f]{40}", expected_release):
        raise ValueError("Expected a full release SHA")
    base = [
        "python",
        "-B",
        "-m",
        "app.telegram_production_diagnostics",
        "--project-id",
        project_id,
        "--expected-release",
        expected_release,
    ]
    report = json.loads(reader(host, deploy_path, ["exec", "-T", "api", *base]))
    if report.get("status") != "READ_ONLY" or report.get("project_id") != project_id:
        raise CollectionError("INVALID_API_REPORT")
    product_id = str(UUID(report["product_id"]))
    if report.get("runtime", {}).get("api", {}).get("release_sha") != expected_release:
        raise ReleaseMismatch("API_RELEASE_MISMATCH")
    failures, log_sources, events = [], [], []
    for service in SERVICES:
        if service != "api":
            try:
                runtime = json.loads(
                    reader(
                        host,
                        deploy_path,
                        ["exec", "-T", service, *base, "--runtime-only", "--product-id", product_id],
                    )
                )
            except (CollectionError, ValueError, subprocess.TimeoutExpired):
                failures.append(f"{service}:RUNTIME_UNAVAILABLE_OR_RELEASE_MISMATCH")
                runtime = {"status": "UNAVAILABLE_OR_RELEASE_MISMATCH"}
            if "release_sha" in runtime and runtime["release_sha"] != expected_release:
                raise ReleaseMismatch("WORKER_RELEASE_MISMATCH")
            report["runtime"][service] = runtime
        try:
            raw = reader(
                host,
                deploy_path,
                [
                    "logs",
                    "--no-color",
                    "--no-log-prefix",
                    "--since",
                    f"{LOG_HOURS}h",
                    "--tail",
                    str(LOG_TAIL),
                    service,
                ],
            )
            rows, counters = scoped_events(raw, project_id, product_id)
            events.extend({"service": service, **row} for row in rows)
            log_sources.append(
                {
                    "service": service,
                    "status": "COLLECTED",
                    **counters,
                    "tail_limit_may_apply": counters["lines_read"] >= LOG_TAIL,
                }
            )
        except (CollectionError, subprocess.TimeoutExpired):
            failures.append(f"{service}:LOGS_UNAVAILABLE")
            log_sources.append({"service": service, "status": "UNAVAILABLE"})
    report["logs"] = {
        "status": "PARTIAL" if failures else "BOUNDED_WINDOW",
        "events": events,
        "sources": log_sources,
        "requested_hours": LOG_HOURS,
        "tail_per_service": LOG_TAIL,
        "collected_at": datetime.now(UTC).isoformat(),
        "limitations": [
            "Container log rotation may shorten the requested window.",
            "Unstructured/unscoped exceptions are omitted, never interpreted as no errors.",
            "Global worker heartbeats are not proof this project was processed.",
        ],
    }
    report["coverage"]["worker_logs"] = {"status": report["logs"]["status"], "collection_failures": failures}
    runtimes = [r for r in report["runtime"].values() if "selected_writer" in r]
    writer_fields = (
        "selected_writer",
        "message_prompt_version",
        "standalone_prompt_version",
        "persisted_voice_writer_enabled",
        "writer_examples",
    )
    configurations = {
        json.dumps({key: r.get(key) for key in writer_fields}, sort_keys=True) for r in runtimes
    }
    report["writer_consistent"] = len(runtimes) == len(SERVICES) and len(configurations) == 1
    report["collection_status"] = "PARTIAL" if failures or not report["writer_consistent"] else "COLLECTED"
    report["collection_failures"] = failures
    report["coverage"]["history_status"] = "RETAINED_DATABASE_PLUS_BOUNDED_LOGS"
    # Available log timestamps describe actual retained evidence, not guaranteed
    # start/end coverage (especially when no project-scoped events are found).
    times = [t for event in events if (t := timestamp(event.get("timestamp")))]
    report["logs"]["first_scoped_event_at"] = min(times).isoformat() if times else None
    report["logs"]["last_scoped_event_at"] = max(times).isoformat() if times else None
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", type=UUID, required=True)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = collect(
            args.project_id, args.expected_release, os.environ["DEPLOY_HOST"], os.environ["DEPLOY_PATH"]
        )
        # Create a restrictive local artifact; never print customer data to logs.
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
        print(json.dumps({"status": report["collection_status"], "counts": report["counts"]}))
        return 0
    except Exception as exc:
        print(json.dumps({"status": "COLLECTION_FAILED", "error_type": type(exc).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
