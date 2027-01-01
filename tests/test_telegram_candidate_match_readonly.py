"""Synthetic owner-only Tavily comparison: no provider calls or writes."""
import hashlib
import json
import os
import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import telegram_candidate_pilot as form
from app.config import Settings
from app.customer_account import CUSTOMER_ACCOUNT_SESSION_COOKIE, CustomerAccountService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
)
from app.telegram_community_restrictions import (
    TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE,
    TelegramCommunityRestrictionMemory,
)

ORIGIN = "https://pilot.example"
HEADERS = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
NAMES = [f"community_a{i:02d}" for i in range(44)]
BATCH = "\n".join(NAMES)


class Snapshot:
    def __init__(self, source):
        self.source = source

    def get(self, namespace, key):
        return self.source.get(namespace, key)

    def __getattr__(self, name):
        # Any attempt to mutate or scan fails the synthetic GET-only contract.
        pytest.fail(f"Unexpected snapshot operation: {name}")


class Database:
    def __init__(self):
        self.statements = []
        self.rollbacks = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement):
        self.statements.append(str(statement))

    def rollback(self):
        self.rollbacks += 1

    def commit(self):
        pytest.fail("A comparison must never commit")


@pytest.fixture
def env(monkeypatch):
    source = MemoryRuntimeStateStore()
    project, product, owner = uuid4(), uuid4(), uuid4()
    ticket = "synthetic-project-grant"
    monkeypatch.setattr(form.pilot, "_PROJECT_ID", str(project))
    monkeypatch.setattr(form.pilot, "_PRODUCT_ID", str(product))
    monkeypatch.setattr(
        form, "COMPARE_BATCH",
        hashlib.sha256(json.dumps(NAMES, separators=(",", ":")).encode()).hexdigest(),
    )
    source.put(form.CUSTOMER_PROJECT_NAMESPACE, str(project), {
        "id": str(project), "product_id": str(product), "customer_account_id": str(owner),
        "customer_token_hash": hashlib.sha256(ticket.encode()).hexdigest(),
    })
    source.put(form.CUSTOMER_ACCOUNT_NAMESPACE, str(owner), {
        "id": str(owner), "project_ids": [str(project)],
    })
    source.put(form.CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{owner}:{project}", {
        "account_id": str(owner), "project_id": str(project), "customer_token": ticket,
    })
    source.put("customer_telegram_connection", str(project), {
        "project_id": str(project), "status": "ACTIVE", "telegram_user_id": 123,
        "connected_at": datetime.now(UTC).isoformat(),
    })

    current = f"{product}:handle:{NAMES[0]}"
    source.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, current, {
        "id": current, "product_id": str(product), "metadata": {"handle": NAMES[0]},
    })
    historical = f"{product}:entity:12345"
    alias = f"handle:{NAMES[1]}"
    source.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, historical, {
        "id": historical, "product_id": str(product),
        "metadata": {"handle": "renamed_community", "telegram_entity_id": 12345},
        "aliases": [alias],
    })
    source.put(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, f"{product}:{alias}", {
        "product_id": str(product), "alias": alias, "registry_id": historical,
    })
    memory = TelegramCommunityRestrictionMemory(source)
    memory.remember(project, NAMES[2], reason="WRITE_FORBIDDEN")
    memory.remember(project, NAMES[3], reason="WRITE_FORBIDDEN", bind_current_account=False)
    memory.remember(project, NAMES[4], reason="WRITE_FORBIDDEN", publisher_account_key="other-account")
    token = CustomerAccountService(source)._create_session(owner)
    settings = Settings(
        workspace_llm_cost_project_id=project,
        workspace_llm_cost_operator_account_id=owner,
        partizan_public_base_url=ORIGIN,
        runtime_storage="database",
        partizan_release_sha="a" * 40,
    )

    databases = []

    def new_database():
        db = Database()
        databases.append(db)
        return db

    monkeypatch.setattr(form, "get_settings", lambda: settings)
    monkeypatch.setattr(form, "get_sync_session_factory", lambda: new_database)
    monkeypatch.setattr(form, "ReadOnlySnapshotStore", lambda _: Snapshot(source))
    monkeypatch.setattr(
        form, "get_runtime_store", lambda: pytest.fail("Writable production store used"),
    )
    monkeypatch.setattr(
        form, "runtime_advisory_lock", lambda *_: pytest.fail("Search lock acquired"),
    )
    app = FastAPI()
    app.include_router(form.router)
    client = TestClient(app, base_url=ORIGIN)
    client.cookies.set(CUSTOMER_ACCOUNT_SESSION_COOKIE, token)
    return SimpleNamespace(
        source=source, project=project, product=product, owner=owner, token=token,
        settings=settings, client=client, databases=databases,
        post=lambda batch=BATCH, **kwargs: client.post(
            form.COMPARE_PATH, headers=HEADERS, data={"handles": batch, **kwargs},
        ),
    )


def result_rows(response):
    return re.findall(r"<tr><td>(\d+)</td><td>([A-Z_]+)</td><td>([A-Z_]+)</td></tr>", response.text)


def assert_unchanged(env, before):
    assert env.source._payloads == before
    for db in env.databases:
        assert db.statements == [
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
            "SET LOCAL statement_timeout = '5s'",
        ]
        assert db.rollbacks == 1


def test_exact_batch_readonly_index_alias_and_restrictions(env):
    before = deepcopy(env.source._payloads)
    page = env.client.get(form.COMPARE_PATH)
    assert page.status_code == 200 and page.headers["cache-control"] == "private, no-store"
    assert form.COMPARE_PATH not in env.client.get("/openapi.json").json()["paths"]
    response = env.post("\r\n".join(reversed(NAMES)) + "\r\n")
    assert response.status_code == 200 and response.headers["cache-control"] == "private, no-store"
    rows = result_rows(response)
    assert len(rows) == 44 and [int(r[0]) for r in rows] == list(range(1, 45))
    assert rows[:5] == [
        ("1", "KNOWN_INDEX", "NO_MATCHED_RESTRICTION"),
        ("2", "KNOWN_INDEX", "NO_MATCHED_RESTRICTION"),
        ("3", "NOT_FOUND_BY_INDEX", "RESTRICTION_RECORDED"),
        ("4", "NOT_FOUND_BY_INDEX", "RESTRICTION_SCOPE_UNKNOWN"),
        ("5", "NOT_FOUND_BY_INDEX", "NO_MATCHED_RESTRICTION"),
    ]
    assert all(r[1:] == ("NOT_FOUND_BY_INDEX", "NO_MATCHED_RESTRICTION") for r in rows[5:])
    assert "KNOWN_INDEX: 2" in response.text and "NOT_FOUND_BY_INDEX: 42" in response.text
    assert "RESTRICTION_RECORDED: 1" in response.text
    assert "RESTRICTION_SCOPE_UNKNOWN: 1" in response.text
    assert "NO_MATCHED_RESTRICTION: 42" in response.text
    assert not any(name in response.text for name in NAMES)
    assert all(str(secret) not in response.text for secret in (
        env.project, env.product, env.owner, env.token,
        TelegramCommunityRestrictionMemory.account_key_from_user_id(123), "other-account",
    ))
    assert "<form" not in response.text and "Добавить" not in response.text
    assert "не доказывает" in response.text
    assert_unchanged(env, before)


@pytest.mark.parametrize("bad", [
    BATCH.replace(NAMES[-1], NAMES[0]),
    BATCH.replace(NAMES[-1], "othername"),
    BATCH.replace(NAMES[0], NAMES[0].upper()),
    BATCH.replace(NAMES[0], NAMES[0] + "/1"),
    BATCH.replace(NAMES[0], "@"+NAMES[0]),
    BATCH.replace(NAMES[0], NAMES[0] + " "),
    BATCH + "\nothername",
    BATCH.replace(NAMES[0], "<script>"),
    BATCH.replace(NAMES[0], "gamebot"),
    BATCH.replace(NAMES[0], "joinchat"),
    "",
])
def test_invalid_batches_never_echo_input(env, bad):
    before = deepcopy(env.source._payloads)
    response = env.post(bad)
    assert response.status_code == 400 and "KNOWN_INDEX" not in response.text
    assert NAMES[0] not in response.text and "<script>" not in response.text
    assert_unchanged(env, before)


def test_strict_origin_query_media_and_form(env):
    before = deepcopy(env.source._payloads)
    for headers in (
        {},
        {**HEADERS, "Origin": "https://other.example"},
        {**HEADERS, "Sec-Fetch-Site": "cross-site"},
        {**HEADERS, "Host": "other.example"},
    ):
        assert env.client.post(form.COMPARE_PATH, headers=headers, data={"handles": BATCH}).status_code == 404
    assert env.client.get(form.COMPARE_PATH + "?anything").status_code == 404
    assert env.client.get(form.COMPARE_PATH, headers={"Origin": "https://other.example"}).status_code == 404
    assert env.client.post(form.COMPARE_PATH, headers=HEADERS, json={"handles": BATCH}).status_code == 404
    assert env.post("x" * 4097).status_code == 413
    assert env.post(BATCH, confirm="yes").status_code == 400
    assert env.post([BATCH, BATCH]).status_code == 400
    assert env.client.post(
        form.COMPARE_PATH, headers={**HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
        content="handles=%Z0",
    ).status_code == 400
    assert not env.databases
    assert_unchanged(env, before)


@pytest.mark.parametrize("broken", ["missing", "other_owner", "foreign_session", "expired",
                                    "wrong_project", "wrong_product", "grant", "http", "memory"])
def test_owner_and_project_scope_no_session_cleanup(env, broken):
    if broken == "missing":
        env.client.cookies.clear()
    elif broken == "other_owner":
        env.settings.workspace_llm_cost_operator_account_id = uuid4()
    elif broken == "foreign_session":
        # A malformed foreign-account record cannot impersonate the configured owner.
        foreign = uuid4()
        env.source.put(form.CUSTOMER_ACCOUNT_NAMESPACE, str(foreign), {
            "id": str(env.owner), "project_ids": [str(env.project)],
        })
        key = CustomerAccountService._session_key(env.token)
        row = env.source.get(form.CUSTOMER_ACCOUNT_SESSION_NAMESPACE, key)
        row["account_id"] = str(foreign)
        env.source.put(form.CUSTOMER_ACCOUNT_SESSION_NAMESPACE, key, row)
    elif broken == "expired":
        key = CustomerAccountService._session_key(env.token)
        row = env.source.get(form.CUSTOMER_ACCOUNT_SESSION_NAMESPACE, key)
        row["expires_at"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        env.source.put(form.CUSTOMER_ACCOUNT_SESSION_NAMESPACE, key, row)
    elif broken == "wrong_project":
        env.settings.workspace_llm_cost_project_id = uuid4()
    elif broken == "wrong_product":
        row = env.source.get(form.CUSTOMER_PROJECT_NAMESPACE, str(env.project))
        row["product_id"] = str(uuid4())
        env.source.put(form.CUSTOMER_PROJECT_NAMESPACE, str(env.project), row)
    elif broken == "grant":
        env.source.delete(form.CUSTOMER_ACCOUNT_PROJECT_ACCESS_NAMESPACE, f"{env.owner}:{env.project}")
    elif broken == "http":
        env.settings.partizan_public_base_url = ORIGIN.replace("https", "http")
    else:
        env.settings.runtime_storage = "memory"
    before = deepcopy(env.source._payloads)
    assert env.client.get(form.COMPARE_PATH).status_code == 404
    assert env.post().status_code == 404
    assert_unchanged(env, before)


@pytest.mark.parametrize("sender", [
    None, {}, {"status": "ACTIVE", "telegram_user_id": True},
    {"status": "INACTIVE", "telegram_user_id": 123},
    {"status": "ACTIVE", "telegram_user_id": 123},
    {"status": "ACTIVE", "telegram_user_id": 123, "connected_at": "2100-01-01T00:00:00Z"},
])
def test_absent_or_invalid_sender_means_restriction_scope_unknown(env, sender):
    if sender is None:
        env.source.delete("customer_telegram_connection", str(env.project))
    else:
        env.source.put("customer_telegram_connection", str(env.project),
                       {**sender, "project_id": str(env.project)})
    before = deepcopy(env.source._payloads)
    response = env.post()
    assert response.status_code == 200
    assert result_rows(response) and all(
        row[2] == "RESTRICTION_SCOPE_UNKNOWN" for row in result_rows(response)
    )
    assert "RESTRICTION_SCOPE_UNKNOWN: 44" in response.text
    assert "NO_MATCHED_RESTRICTION: 0" in response.text
    assert_unchanged(env, before)


@pytest.mark.parametrize("damage", ["foreign_index", "wrong_alias", "foreign_row",
                                    "unrelated_row", "missing_row", "foreign_restriction",
                                    "foreign_scoped_key"])
def test_corrupt_snapshot_fails_closed_without_partial_counts(env, damage):
    alias_key = f"{env.product}:handle:{NAMES[1]}"
    alias = env.source.get(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, alias_key)
    target = alias["registry_id"]
    row = env.source.get(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, target)
    if damage == "foreign_index":
        alias["product_id"] = str(uuid4())
        env.source.put(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, alias_key, alias)
    elif damage == "wrong_alias":
        alias["alias"] = f"handle:{NAMES[5]}"
        env.source.put(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, alias_key, alias)
    elif damage == "foreign_row":
        row["product_id"] = str(uuid4())
        env.source.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, target, row)
    elif damage == "unrelated_row":
        row["aliases"] = []
        env.source.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, target, row)
    elif damage == "missing_row":
        env.source.delete(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, target)
    else:
        key = f"{env.project}:{NAMES[2]}"
        if damage == "foreign_scoped_key":
            key += ":" + TelegramCommunityRestrictionMemory.account_key_from_user_id(123)
        record = env.source.get(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, key)
        if damage == "foreign_restriction":
            # Remove the scoped copy so the fallback row is read.
            scoped = key + ":" + TelegramCommunityRestrictionMemory.account_key_from_user_id(123)
            env.source.delete(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, scoped)
            record["project_id"] = str(uuid4())
        else:
            record["publisher_account_key"] = "foreign"
        env.source.put(TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, key, record)
    before = deepcopy(env.source._payloads)
    response = env.post()
    assert response.status_code == 503 and "KNOWN_INDEX" not in response.text
    assert NAMES[1] not in response.text and str(target) not in response.text
    assert_unchanged(env, before)


def test_read_failure_does_not_substitute_unknown_or_echo_message(env, monkeypatch):
    original = Snapshot.get

    def fail_read(self, namespace, key):
        if namespace == TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE:
            raise RuntimeError("synthetic secret")
        return original(self, namespace, key)

    monkeypatch.setattr(Snapshot, "get", fail_read)
    before = deepcopy(env.source._payloads)
    response = env.post()
    assert response.status_code == 503 and "synthetic secret" not in response.text
    assert not result_rows(response)
    assert_unchanged(env, before)


@pytest.mark.skipif(
    os.getenv("CI") != "true"
    or os.getenv("DATABASE_URL") != "postgresql+asyncpg://partizan:partizan@localhost:5432/partizan",
    reason="Only the isolated PostgreSQL CI database",
)
def test_real_postgresql_comparison_transaction_is_readonly(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    settings = Settings(
        workspace_llm_cost_project_id=UUID(form.pilot._PROJECT_ID),
        workspace_llm_cost_operator_account_id=uuid4(),
        partizan_public_base_url=ORIGIN,
        runtime_storage="database",
        partizan_release_sha="a" * 40,
    )

    def inspect_transaction(store, *_):
        db = store._snapshot.session
        assert db.scalar(text("SHOW transaction_read_only")) == "on"
        assert db.scalar(text("SHOW transaction_isolation")) == "repeatable read"
        assert db.scalar(text("SHOW statement_timeout")) == "5s"
        # No rows can ever change, even if the read-only setting regresses.
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE runtime_snapshots SET payload=payload WHERE false"))
        return form._page("Transaction test")

    monkeypatch.setattr(form, "_compare_process", inspect_transaction)
    assert form._compare_handle(settings, "synthetic", None).status_code == 200
