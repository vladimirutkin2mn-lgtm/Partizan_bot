"""Synthetic multi-tenant evidence; no provider or production access."""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import telegram_production_diagnostics as diagnostics
from tools.collect_telegram_production_diagnostics import (
    CollectionError,
    ReleaseMismatch,
    collect,
    remote,
    scoped_events,
)

PROJECT = "124cdd70-49b0-48b3-aee0-a037dda4bcd0"
PRODUCT = "52d7e59e-5ac5-4363-b829-c93e33e48272"
OTHER = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
SHA = "c" * 40
NOW = datetime(2026, 11, 24, 20, tzinfo=UTC)


class SavedEvidence:
    """Exposes only reads. Any attempt to call a mutator fails the test."""

    def __init__(self, rows):
        self.rows = rows
        self.reads = []

    def get(self, namespace, key):
        self.reads.append((namespace, key))
        return copy.deepcopy(self.rows.get(namespace, {}).get(key))

    def list_namespace(self, namespace):
        self.reads.append((namespace, None))
        return copy.deepcopy(list(self.rows.get(namespace, {}).values()))


@pytest.fixture
def saved():
    return SavedEvidence(
        {
            "customer_acquisition_projects": {
                PROJECT: {
                    "id": PROJECT,
                    "product_id": PRODUCT,
                    "customer_token": "CUSTOMER_PRIVATE",
                    "channel_preferences": {"TELEGRAM": "AUTO"},
                    "channel_publisher_modes": {"TELEGRAM": "CLIENT_OWNED"},
                }
            },
            "product_intake": {
                PRODUCT: {
                    "product": {
                        "id": PRODUCT,
                        "name": "Synthetic",
                        "value_proposition": "Value",
                        "usp": "Unique",
                        "customer_hypotheses": ["Hypothesis"],
                        "status": "CONFIRMED",
                    }
                }
            },
            "icp_generation": {
                PRODUCT: {
                    "product_id": PRODUCT,
                    "product_revision_id": "rev",
                    "icps": [
                        {"id": "icp1", "title": "One", "score_breakdown": {"pain_intensity": 8}},
                        {"id": "icp2", "title": "Two"},
                        {"id": "icp3", "title": "Three"},
                    ],
                }
            },
            "telegram_community_registry": {
                "a": {
                    "product_id": PRODUCT,
                    "handle": "asfera",
                    "audience_fit": {"confirmed": True, "reason": "DIRECT", "product_revision_id": "old"},
                    "native_snapshot": {
                        "about": "Synthetic audience",
                        "recent_context": [
                            {"message_id": 123, "text": "Last stored post", "url": "https://t.me/asfera/123"}
                        ],
                    },
                    "metadata": {"session": "SESSION_PRIVATE", "access_hash": "HASH_PRIVATE"},
                },
                "b": {
                    "product_id": PRODUCT,
                    "handle": "rejected",
                    "audience_fit": {"confirmed": False, "reason": "UNRELATED"},
                },
                "foreign": {"product_id": OTHER, "title": "FOREIGN_PRIVATE"},
            },
            "customer_live_opportunities": {
                "stale": {"project_id": PROJECT, "status": "EXPIRED", "title": "Keep stale"},
                "foreign": {"project_id": OTHER, "product_id": PRODUCT, "title": "FOREIGN_PRIVATE"},
            },
            "distribution_experiment": {
                "exp": {
                    "id": "exp",
                    "product_id": PRODUCT,
                    "action_id": "act",
                    "opportunity_id": "old-opp",
                    "referral_token": "REFERRAL_PRIVATE",
                    "tracking_url": "https://example.com/SECRET",
                },
                "foreign": {"id": "other-exp", "product_id": OTHER, "action_id": "other-act"},
            },
            "distribution_action": {
                "act": {
                    "id": "act",
                    "experiment_id": "exp",
                    "status": "EXECUTED",
                    "platform": "TELEGRAM",
                    "content_text": "Exact saved text",
                    "content_payload": {
                        "creative_plan": {"intent": "Curiosity", "attention_technique": "Observation"}
                    },
                },
                "other-act": {
                    "id": "other-act",
                    "experiment_id": "other-exp",
                    "content_text": "FOREIGN_PRIVATE",
                },
            },
            "audience_distribution_opportunity": {
                "old-opp": {"id": "old-opp", "icp_id": "old-icp", "title": "Linked old opportunity"},
                "icp-opp": {"id": "icp-opp", "icp_id": "icp1", "title": "Retained by ICP"},
                "foreign": {"id": "foreign", "icp_id": "foreign-icp", "title": "FOREIGN_PRIVATE"},
            },
            "customer_telegram_publish_observation": {
                "act": {
                    "action_id": "act",
                    "latest": {"state": "REMOVED", "provider_code": "COMMENT_NOT_FOUND"},
                    "history": [{"state": "PRESENT"}, {"state": "REMOVED"}],
                },
                "orphan": {"action_id": "orphan", "target_username": "UNATTRIBUTABLE_PRIVATE"},
            },
            "customer_telegram_publish_receipt": {
                "act": {
                    "action_id": "act",
                    "outcome": "PUBLISHED",
                    "executed_url": "https://t.me/asfera/456",
                    "metadata": {"remote_message_id": 456, "session": "SESSION_PRIVATE"},
                }
            },
            "customer_telegram_automation_authorization": {
                PROJECT: {
                    "project_id": PROJECT,
                    "status": "ENABLED",
                    "max_publishes_per_day": 1,
                    "allow_community_joins": False,
                    "authorized_at": NOW.isoformat(),
                }
            },
            "customer_telegram_connection": {
                PROJECT: {"status": "ACTIVE", "secret_reference": "SECRET_PRIVATE"}
            },
            "customer_telegram_publish_guard": {
                PROJECT: {
                    "history": [
                        {"published_at": (NOW - timedelta(hours=1)).isoformat()},
                        {"published_at": (NOW - timedelta(hours=25)).isoformat()},
                    ]
                }
            },
            "telegram_discovery_stage": {
                "first": {
                    "product_id": PRODUCT,
                    "run_id": "run1",
                    "stage": "native",
                    "status": "COMPLETED",
                    "query": "synthetic query",
                    "candidate_count": 10,
                },
                "second": {
                    "product_id": PRODUCT,
                    "run_id": "run2",
                    "stage": "paid",
                    "status": "BLOCKED",
                    "reason": "MONTHLY_BUDGET_EXHAUSTED",
                    "next_attempt_at": "2026-11-25T00:00:00Z",
                },
            },
            "autonomous_growth_decision": {"one": {"product_id": PRODUCT, "reasons": ["Needs approval"]}},
            "autonomous_growth_run": {
                "run": {
                    "run_id": "worker-run",
                    "decisions": [
                        {"product_id": PRODUCT, "outcome": "BLOCKED", "reasons": ["Needs approval"]},
                        {"product_id": OTHER, "reasons": ["FOREIGN_PRIVATE"]},
                    ],
                }
            },
            "discovery_negative_learning": {
                PRODUCT: {
                    "product_id": PRODUCT,
                    "blocked_keys": {"telegram:rejected": {"reason": "UNRELATED", "count": 2}},
                    "negative_terms": {"unrelated": {"count": 3}},
                }
            },
            "customer_telegram_publish_preview": {
                "preview": {
                    "project_id": PROJECT,
                    "writer_prompt_version": "telegram_message_v18_6",
                    "variants": [{"content_text": "Saved preview", "creative_plan": {"intent": "Curiosity"}}],
                }
            },
            "worker_heartbeat": {
                "autonomous-growth-worker": {
                    "state": "IDLE",
                    "interval_seconds": 300,
                    "run_count": 100,
                    "last_success_at": NOW.isoformat(),
                    "last_heartbeat_at": NOW.isoformat(),
                }
            },
        }
    )


def test_full_retained_report_is_read_only_scoped_and_preserves_evidence(saved):
    before = copy.deepcopy(saved.rows)
    report = diagnostics.build(saved, PROJECT.upper(), now=NOW)
    assert saved.rows == before
    assert report["project_id"] == PROJECT
    assert all(value == 0 for value in report["side_effects"].values())
    data = report["data"]
    assert len(data["icp_generation"][0]["icps"]) == 3
    assert data["icp_generation"][0]["icps"][0]["score_breakdown"]["pain_intensity"] == 8
    assert data["product_intake"][0]["product"]["value_proposition"] == "Value"
    assert len(data["telegram_community_registry"]) == 2
    assert data["telegram_community_registry"][1]["audience_fit"]["confirmed"] is False
    assert data["telegram_community_registry"][0]["native_snapshot"]["recent_context"][0]["text"]
    assert data["customer_live_opportunities"][0]["status"] == "EXPIRED"
    assert data["distribution_action"][0]["content_text"] == "Exact saved text"
    assert data["customer_telegram_publish_observation"][0]["latest"]["state"] == "REMOVED"
    assert data["customer_telegram_publish_receipt"][0]["metadata"]["remote_message_id"] == 456
    assert len(data["audience_distribution_opportunity"]) == 2
    assert len(data["autonomous_growth_run"][0]["decisions"]) == 1
    assert data["telegram_discovery_stage"][1]["reason"] == "MONTHLY_BUDGET_EXHAUSTED"
    assert data["customer_telegram_publish_preview"][0]["variants"][0]["content_text"] == "Saved preview"
    assert data["discovery_negative_learning"][0]["blocked_keys"][0]["value"]["reason"] == "UNRELATED"
    encoded = json.dumps(report)
    for secret in (
        "FOREIGN_PRIVATE",
        "SESSION_PRIVATE",
        "HASH_PRIVATE",
        "REFERRAL_PRIVATE",
        "CUSTOMER_PRIVATE",
        "SECRET_PRIVATE",
        "UNATTRIBUTABLE_PRIVATE",
    ):
        assert secret not in encoded
    assert report["coverage"]["search_history"]["incomplete_run_ids"] == ["run1", "run2"]
    assert report["coverage"]["publishing_history"]["status"] == "RETAINED_ONLY"
    assert report["workers"]["items"][0]["healthy"] is True
    assert report["workers"]["items"][1]["status"] == "MISSING"
    assert report["automation"]["send_authorized"] is False
    assert "DAILY_PUBLISH_CAP_REACHED" in report["automation"]["blockers"]
    assert saved.reads.count(("customer_telegram_publish_observation", "act")) == 1


@pytest.mark.parametrize("key,value", [("deleted_at", NOW.isoformat()), ("product_id", "invalid")])
def test_invalid_projects_fail_without_report(saved, key, value):
    saved.rows["customer_acquisition_projects"][PROJECT][key] = value
    with pytest.raises(ValueError):
        diagnostics.build(saved, PROJECT, now=NOW)


def test_missing_project_and_bad_uuid_fail(saved):
    for key in (OTHER, "not a uuid"):
        with pytest.raises(ValueError):
            diagnostics.build(saved, key)


def test_keyed_scope_conflict_and_linked_conflict_fail_closed(saved):
    saved.rows["customer_telegram_publish_observation"]["act"]["project_id"] = OTHER
    with pytest.raises(ValueError, match="scope conflict"):
        diagnostics.build(saved, PROJECT)
    saved.rows["customer_telegram_publish_observation"].clear()
    saved.rows["customer_telegram_automation_authorization"][PROJECT]["project_id"] = OTHER
    with pytest.raises(ValueError, match="scope conflict"):
        diagnostics.build(saved, PROJECT)


@pytest.mark.parametrize(
    "value,fragment",
    [
        ("https://t.me/+PRIVATE_INVITE", "PRIVATE_INVITE"),
        ("https://telegram.me/joinchat/PRIVATE_INVITE", "PRIVATE_INVITE"),
        ("https://t.me/c/PRIVATE_CHAT/23", "PRIVATE_CHAT"),
        ("https://t.me/bot?start=PRIVATE_TRACKING", "PRIVATE_TRACKING"),
        ("https://site.test?a=PRIVATE_QUERY#PRIVATE_FRAGMENT", "PRIVATE_QUERY"),
        ("https://user:PRIVATE_PASS@site.test", "PRIVATE_PASS"),
        ("Bearer PRIVATE_BEARER", "PRIVATE_BEARER"),
        ("sk-PRIVATEKEY", "PRIVATEKEY"),
        ("api_key=PRIVATE_KEY", "PRIVATE_KEY"),
        ("telegram:invite:PRIVATE_HASH", "PRIVATE_HASH"),
    ],
)
def test_redaction_for_nested_strings_and_links(value, fragment):
    result = diagnostics.clean({"text": value, "metadata": {"text": value, "api_key": "SECRET"}})
    assert fragment not in json.dumps(result)
    assert "api_key" not in result["metadata"]


@pytest.mark.parametrize(
    "heartbeat,healthy",
    [
        (
            {
                "state": "IDLE",
                "interval_seconds": 300,
                "last_heartbeat_at": NOW.isoformat(),
                "last_success_at": NOW.isoformat(),
            },
            True,
        ),
        ({"state": "FAILED", "interval_seconds": 300, "last_heartbeat_at": NOW.isoformat()}, False),
        ({"state": "IDLE", "interval_seconds": 300, "last_heartbeat_at": "2026-11-23T00:00:00Z"}, False),
        ({"state": "RUNNING", "interval_seconds": "broken", "last_heartbeat_at": "bad"}, False),
        ({"state": "STARTING", "interval_seconds": 300, "last_heartbeat_at": NOW.isoformat()}, False),
        (
            {
                "state": "IDLE",
                "interval_seconds": 300,
                "last_heartbeat_at": (NOW + timedelta(hours=1)).isoformat(),
                "last_success_at": NOW.isoformat(),
            },
            False,
        ),
    ],
)
def test_worker_health_handles_missing_stale_failed_and_invalid(heartbeat, healthy):
    assert diagnostics.worker_view(heartbeat, "worker", NOW)["healthy"] is healthy


def test_empty_history_and_global_floodwait_never_mean_ready(saved):
    saved.rows["telegram_discovery_stage"].clear()
    saved.rows["telegram_research_flood_wait"] = {
        "global": {"blocked_until": (NOW + timedelta(hours=1)).isoformat(), "session": "PRIVATE_SESSION"}
    }
    report = diagnostics.build(saved, PROJECT, now=NOW)
    assert report["coverage"]["telegram_discovery_stage"]["status"] == "NO_SAVED_DATA"
    assert "RESEARCH_FLOOD_WAIT" in report["automation"]["blockers"]
    assert "PRIVATE_SESSION" not in json.dumps(report)


def test_log_extraction_filters_wrappers_foreign_siblings_and_unstructured():
    rows = [
        "Traceback SECRET",
        json.dumps({"product_id": OTHER, "text": "FOREIGN"}),
        json.dumps(
            {
                "timestamp": NOW.isoformat(),
                "level": "INFO",
                "message": json.dumps(
                    {
                        "event": "openai_usage",
                        "product_id": PRODUCT,
                        "task": "writer",
                        "input_tokens": 42,
                        "api_key": "PRIVATE_API",
                    }
                ),
            }
        ),
        json.dumps(
            {
                "run_id": "run",
                "decisions": [
                    {"product_id": PRODUCT, "outcome": "BLOCKED", "reasons": ["Approval"]},
                    {"product_id": OTHER, "reasons": ["FOREIGN"]},
                ],
            }
        ),
        json.dumps({"project_id": OTHER, "product_id": PRODUCT, "text": "FOREIGN_PROJECT"}),
        json.dumps({"message": "unscoped exception SECRET"}),
    ]
    events, counts = scoped_events("\n".join(rows), PROJECT, PRODUCT)
    assert len(events) == 2
    assert events[0]["timestamp"] == NOW.isoformat()
    assert events[0]["input_tokens"] == 42
    assert events[1]["reasons"] == ["Approval"]
    assert counts["unstructured_lines"] == 2
    assert counts["lines_read"] == 6
    assert "FOREIGN" not in json.dumps(events)
    assert "PRIVATE_API" not in json.dumps(events)


def test_remote_quotes_path_and_only_returns_stdout():
    calls = []

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0, stdout="{}", stderr="SECRET")

    assert remote("deploy-host", "/opt/my path'$(payload)", ["logs", "api"], runner=run) == "{}"
    assert "ConnectTimeout=12" in calls[0][0]
    assert calls[0][1]["timeout"] == 60
    assert "'\"'\"'" in calls[0][0][-1]
    with pytest.raises(CollectionError, match="REMOTE_READ_FAILED"):
        remote("host", "/opt/path", [], runner=lambda *a, **k: SimpleNamespace(returncode=2))


def fake_reader(saved, *, failed=None, wrong_release=None):
    report = diagnostics.build(saved, PROJECT, now=NOW)
    report["runtime"] = {"api": {"release_sha": SHA, "selected_writer": "v18.6"}}

    def read(host, path, args):
        service = args[2] if args[0] == "exec" else args[-1]
        if (service, args[0]) == failed:
            raise CollectionError("SECRET_NOT_TO_BE_PRINTED")
        if args[0] == "logs":
            return json.dumps({"product_id": PRODUCT, "task": "writer", "input_tokens": 21})
        if service == "api":
            return json.dumps(report)
        return json.dumps(
            {"release_sha": "d" * 40 if service == wrong_release else SHA, "selected_writer": "v18.6"}
        )

    return read


def test_collector_returns_evidence_with_explicit_window(saved):
    result = collect(PROJECT, SHA, "host", "/opt/path", reader=fake_reader(saved))
    assert result["collection_status"] == "COLLECTED"
    assert result["writer_consistent"] is True
    assert len(result["logs"]["events"]) == 3
    assert result["logs"]["requested_hours"] == 24
    assert result["logs"]["status"] == "BOUNDED_WINDOW"
    assert result["coverage"]["history_status"] == "RETAINED_DATABASE_PLUS_BOUNDED_LOGS"


@pytest.mark.parametrize("failed", [("autonomous-growth-worker", "exec"), ("paid-control-worker", "logs")])
def test_partial_collection_is_not_reported_as_success(saved, failed):
    result = collect(PROJECT, SHA, "host", "/opt/path", reader=fake_reader(saved, failed=failed))
    assert result["collection_status"] == "PARTIAL"
    assert result["collection_failures"]
    assert "SECRET_NOT_TO_BE_PRINTED" not in json.dumps(result)


def test_worker_release_mismatch_and_invalid_api_fail_closed(saved):
    with pytest.raises(ReleaseMismatch):
        collect(
            PROJECT, SHA, "host", "/opt/path", reader=fake_reader(saved, wrong_release="paid-control-worker")
        )
    with pytest.raises(CollectionError):
        collect(PROJECT, SHA, "host", "/opt/path", reader=lambda *a: '{"status":"DIAGNOSTICS_FAILED"}')


def test_cli_invalid_release_never_imports_database_or_providers():
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "app.telegram_production_diagnostics",
            "--project-id",
            PROJECT,
            "--expected-release",
            "invalid",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert json.loads(result.stderr)["error_type"] == "ValueError"


def test_production_query_is_select_only_and_filters_tenant_before_transfer():
    from sqlalchemy.dialects import postgresql

    class Session:
        statements = []

        def scalar(self, statement):
            self.statements.append(statement)
            return None

        def scalars(self, statement):
            self.statements.append(statement)
            return self

        def all(self):
            return []

    session = Session()
    store = diagnostics.ReadOnlySnapshotStore(session)
    store.scope = (PROJECT, PRODUCT)
    store.get("product_intake", PRODUCT)
    for namespace in ("telegram_community_registry", "distribution_action", "autonomous_growth_run"):
        store.list_namespace(namespace)
    statements = [str(s.compile(dialect=postgresql.dialect())) for s in session.statements]
    assert all(s.startswith("SELECT") for s in statements)
    assert "project_id" in str(session.statements[1].compile().params.values())
    assert "decisions" in str(session.statements[3].compile().params.values())

    store.list_namespace("campaign_slot")
    store.get("distribution_identity", "own-account")
    for query in session.statements[-2:]:
        params = query.compile(dialect=postgresql.dialect()).params.values()
        assert all(value in params for value in (PRODUCT, PROJECT, "TELEGRAM", "customer_project_id"))
    assert "own-account" in session.statements[-1].compile().params.values()


def test_telegram_plans_only_export_scoped_decisions(saved):
    play = {
        "product_id": PRODUCT, "opportunity_id": "group", "platform": "TELEGRAM",
        "tactic_id": "telegram_group_standalone", "status": "BLOCKED", "action_type": "STANDALONE_POST",
        "blockers": ["A Partizan Distribution Identity is required"], "selected_identity_id": None,
        "content_text": "PRIVATE", "rationale": ["PRIVATE"],
    }
    saved.rows["distribution_play_generation"] = {PRODUCT: {
        "product_id": PRODUCT, "play_count": 5, "plays": [
            play, {**play, "opportunity_id": "channel", "selected_identity_id": "PRIVATE",
                   "status": "READY", "blockers": []},
            {**play, "product_id": OTHER}, {**play, "project_id": OTHER}, {**play, "platform": "REDDIT"},
        ],
    }}
    snapshot, = diagnostics.build(saved, PROJECT, now=NOW)["data"]["distribution_play_generation"]
    details = snapshot["telegram_plays"]
    assert snapshot["play_count"] == 5
    assert len(details) == 2
    assert details[0] == {
        "opportunity_id": "group", "platform": "TELEGRAM", "tactic_id": "telegram_group_standalone",
        "action_type": "STANDALONE_POST", "status": "BLOCKED", "identity_selected": False,
        "blockers": ["A Partizan Distribution Identity is required"],
    }
    assert details[1]["identity_selected"] and not details[1]["blockers"]
    assert "PRIVATE" not in json.dumps(snapshot)


def test_only_project_owned_linked_telegram_account_settings_are_exposed(saved):
    slot = {
        "product_id": PRODUCT, "platform": "TELEGRAM", "status": "ACTIVE",
        "metadata": {"customer_project_id": PROJECT}, "distribution_identity_id": "own",
    }
    saved.rows["campaign_slot"] = {
        "own": slot,
        "other-product": {**slot, "product_id": OTHER, "distribution_identity_id": "unrelated"},
        "other-project": {**slot, "metadata": {"customer_project_id": OTHER}},
        "foreign-identity": {**slot, "distribution_identity_id": "foreign"},
        "malformed": {**slot, "metadata": "invalid"},
        "no-owner": {**slot, "distribution_identity_id": "no-owner"},
    }
    identity = {
        "id": "own", "platform": "TELEGRAM", "status": "ACTIVE",
        "profile_config": {
            "customer_project_id": PROJECT, "publisher_mode": "CLIENT_OWNED", "token": "PRIVATE",
        },
        "eligibility": {"allowed_opportunity_kinds": ["CHANNEL"], "allowed_actions": ["COMMENT"]},
    }
    saved.rows["distribution_identity"] = {
        "own": identity,
        "foreign": {**identity, "id": "foreign", "profile_config": {"customer_project_id": OTHER}},
        "no-owner": {**identity, "id": "no-owner", "profile_config": "invalid"},
    }
    report = diagnostics.build(saved, PROJECT, now=NOW)
    assert report["data"]["client_telegram_campaign_bindings"] == [{
        "slot_status": "ACTIVE", "identity_status": "ACTIVE",
        "allowed_opportunity_kinds": ["CHANNEL"], "allowed_actions": ["COMMENT"],
    }]
    assert ("distribution_identity", None) not in saved.reads
    assert ("distribution_identity", "unrelated") not in saved.reads


def test_workflow_is_manual_current_private_release_and_collects_no_raw_artifacts():
    text = Path(".github/workflows/telegram-production-diagnostics.yml").read_text()
    assert "workflow_dispatch:" in text
    assert '[[ "$REPOSITORY_PRIVATE" == "true" ]]' in text
    assert '[[ "$RELEASE_SHA" == "$current_main_sha" ]]' in text
    assert "retention-days: 3" in text
    assert "persist-credentials: false" in text
    assert "path: telegram-production-diagnostics.json" in text
    assert "restart" not in text


def test_nested_log_scope_does_not_inherit_ownership_from_parent():
    raw = json.dumps(
        {
            "product_id": PRODUCT,
            "results": [
                {"product_id": OTHER, "text": "FOREIGN_NESTED"},
                {"product_id": PRODUCT, "text": "Our event"},
            ],
        }
    )
    events, _ = scoped_events(raw, PROJECT, PRODUCT)
    assert "FOREIGN_NESTED" not in json.dumps(events)
    assert events[0]["results"][0]["text"] == "Our event"


def test_main_opens_repeatable_read_read_only_transaction_before_build(monkeypatch, capsys):
    from app import config, db

    calls = []

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, query):
            calls.append(str(query))

        def rollback(self):
            calls.append("ROLLBACK")

    def build(store, project_id):
        assert isinstance(store, diagnostics.ReadOnlySnapshotStore)
        assert calls[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        return {"project_id": str(project_id), "product_id": PRODUCT}

    monkeypatch.setenv("PARTIZAN_RELEASE_SHA", SHA)
    monkeypatch.setattr(sys, "argv", ["diagnostics", "--project-id", PROJECT, "--expected-release", SHA])
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(runtime_storage="database"))
    monkeypatch.setattr(db, "get_sync_session_factory", lambda: Session)
    monkeypatch.setattr(diagnostics, "runtime_info", lambda *a: {"release_sha": SHA})
    monkeypatch.setattr(diagnostics, "build", build)
    assert diagnostics.main() == 0
    assert calls[-1] == "ROLLBACK"
    assert json.loads(capsys.readouterr().out)["product_id"] == PRODUCT


def test_cli_error_does_not_echo_database_credentials(monkeypatch, capsys):
    monkeypatch.setenv("PARTIZAN_RELEASE_SHA", SHA)
    monkeypatch.setattr(sys, "argv", ["diagnostics", "--project-id", PROJECT, "--expected-release", SHA])

    def unavailable(*a):
        raise RuntimeError("postgres://user:SECRET_PASSWORD@host/database")

    monkeypatch.setattr(diagnostics, "runtime_info", unavailable)
    assert diagnostics.main() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "SECRET_PASSWORD" not in captured.err
    assert json.loads(captured.err)["error_type"] == "RuntimeError"


def test_database_read_only_transaction_rejects_writes():
    import os
    from uuid import uuid4

    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from app.db import get_sync_session_factory

    if "DATABASE_URL" not in os.environ:
        pytest.skip("PostgreSQL service is provided by CI")
    with get_sync_session_factory()() as session:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        assert session.scalar(text("SHOW transaction_read_only")) == "on"
        assert session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
        with pytest.raises(DBAPIError, match="read-only transaction"):
            session.execute(
                text(
                    "INSERT INTO runtime_snapshots(namespace,entity_key,payload) "
                    "VALUES ('diagnostics-ci',:key,'{}'::jsonb)"
                ),
                {"key": str(uuid4())},
            )
        session.rollback()


def test_projection_counts_omitted_fields_and_pending_history(saved):
    saved.rows["telegram_discovery_stage"]["pending"] = {
        "product_id": PRODUCT,
        "run_id": "pending-run",
        "stage": "registry",
        "status": "PENDING",
    }
    report = diagnostics.build(saved, PROJECT, now=NOW)
    assert report["projection"]["omitted_field_count"] > 0
    assert report["coverage"]["search_history"]["pending_run_ids"] == ["pending-run"]
    assert "abcd1234abcd1234" not in diagnostics.redact("https://host.test/r/abcd1234abcd1234")


def test_semantic_diagnostics_retained_and_foreign_product_filtered(saved):
    ns = 'telegram_audience_semantic_diagnostic_v1'
    saved.rows[ns] = {
        'own': {'product_id': PRODUCT, 'handle': 'example', 'status': 'PROVIDER_ERROR',
                'error_category': 'TIMEOUT', 'error_phase': 'PROVIDER_CALL',
                'retryable': True, 'http_status': None, 'raw_response': 'PRIVATE',
                'response_status': 'incomplete', 'incomplete_reason': 'max_output_tokens',
                'refusal_present': False, 'output_tokens': 400, 'reasoning_tokens': 350},
        'other': {'product_id': OTHER, 'error_category': 'FOREIGN'},
    }
    rows = diagnostics.build(saved, PROJECT, now=NOW)['data'][ns]
    assert len(rows) == 1
    assert rows[0]['error_category'] == 'TIMEOUT'
    assert rows[0]['retryable'] is True
    assert rows[0]['error_phase'] == 'PROVIDER_CALL'
    assert rows[0]['response_status'] == 'incomplete'
    assert rows[0]['incomplete_reason'] == 'max_output_tokens'
    assert rows[0]['refusal_present'] is False
    assert rows[0]['output_tokens'] == 400 and rows[0]['reasoning_tokens'] == 350
    assert 'PRIVATE' not in json.dumps(rows) and 'FOREIGN' not in json.dumps(rows)
