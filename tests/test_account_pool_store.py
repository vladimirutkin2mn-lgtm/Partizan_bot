import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from app.account_pool_store import (
    ACCOUNT_NAMESPACE,
    IMPORT_NAMESPACE,
    INTAKE_NAMESPACE,
    KEY_CHECK_NAMESPACE,
    NATIVE_INDEX_NAMESPACE,
    PHONE_INDEX_NAMESPACE,
    PHONE_LOGIN_NAMESPACE,
    SESSION_NAMESPACE,
    VAULT_NAMESPACE,
    PoolConfigurationError,
    PoolError,
    PoolStore,
)
from app.config import Settings
from app.runtime_store import MemoryRuntimeStateStore

APP = "test_app"
REVISION = "a" * 64
PHONE = "+12025550100"
PHONE_TWO = "+12025550101"
SESSION = "fake-session-secret"
CHALLENGE = "fake-challenge-secret"
WHEN = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
POOL_NAMESPACES = (
    ACCOUNT_NAMESPACE,
    IMPORT_NAMESPACE,
    INTAKE_NAMESPACE,
    NATIVE_INDEX_NAMESPACE,
    PHONE_INDEX_NAMESPACE,
    SESSION_NAMESPACE,
    VAULT_NAMESPACE,
    KEY_CHECK_NAMESPACE,
    PHONE_LOGIN_NAMESPACE,
)


def _settings():
    return Settings(provider_secret_encryption_key=Fernet.generate_key().decode("ascii"))


def _pool(store=None, settings=None):
    store = store if store is not None else MemoryRuntimeStateStore()
    return store, PoolStore(store, settings or _settings())


def _preview(pool, text, application=APP, role="PUBLISH", revision=REVISION):
    return pool.import_preview(text, application, role, application_revision=revision)


def _confirm(pool, text, preview, key="first", application=APP, role="PUBLISH", revision=REVISION):
    return pool.import_confirm(
        text, application, role, preview["preview_hash"], key, application_revision=revision
    )


def _import(pool, phone=PHONE, *, key="first", application=APP, role="PUBLISH", revision=REVISION):
    text = f"phone,label\n{phone},Fake account"
    preview = _preview(pool, text, application, role, revision)
    result = _confirm(pool, text, preview, key, application, role, revision)
    return pool.get_intake(result["imported_intake_ids"][0])


def _reserve(pool, intake):
    return pool.transition_intake(
        intake,
        {"status": "VERIFYING_CODE", "attempt_id": "synthetic-attempt"},
        challenge_secret=CHALLENGE,
    )


def _promote(pool, intake, native=10001, username=None, secret=SESSION):
    return pool.promote(
        intake,
        native_id=native,
        username=username,
        application_id=intake["application_id"],
        session_secret=secret,
        now=WHEN,
    )


def _counts(store):
    return {name: len(store.list_namespace(name)) for name in POOL_NAMESPACES}


def _stored_text(store):
    # The MemoryRuntimeStateStore values and keys together must hide phones.
    return repr(store._payloads)


def _error(context, code):
    assert context.value.code == code


def test_preview_is_read_only_and_import_100_phones_does_not_authorize_any():
    store, pool = _pool()
    phones = [f"+12025550{i:03d}" for i in range(100)]
    text = "phone,label\n" + "\n".join(f"{phone},Account {i}" for i, phone in enumerate(phones))
    preview = _preview(pool, text)

    assert preview["new_count"] == 100
    assert preview["duplicate_count"] == preview["error_count"] == 0
    assert all(count == 0 for count in _counts(store).values())
    assert all(row["status"] == "NEW" for row in preview["rows"])
    assert _preview(pool, text) == preview

    result = _confirm(pool, text, preview)
    assert result["imported_count"] == 100
    assert len(pool.list_intakes()) == 100
    assert pool.list_accounts() == []
    assert _counts(store)[VAULT_NAMESPACE] == _counts(store)[PHONE_INDEX_NAMESPACE] == 100
    assert _counts(store)[ACCOUNT_NAMESPACE] == _counts(store)[SESSION_NAMESPACE] == 0
    assert all(record["status"] == "PENDING" for record in pool.list_intakes())
    for phone in phones:
        assert phone not in _stored_text(store)
        assert phone not in repr(result)
        assert phone[1:] not in _stored_text(store)


def test_normalized_duplicate_numbers_share_one_encrypted_phone_ref():
    store, pool = _pool()
    text = "phone,label\n+1 (202) 555-0100,Account one\n0012025550100,Duplicate"
    preview = _preview(pool, text)
    assert preview["new_count"] == preview["duplicate_count"] == 1
    first = _confirm(pool, text, preview)
    intake = pool.get_intake(first["imported_intake_ids"][0])
    assert pool.read_secret(intake["phone_ref"]) == PHONE
    assert pool.list_intakes()[0]["phone_mask"] == "+*******0100"
    assert "phone_ref" not in pool.list_intakes()[0]
    assert hashlib.sha256(PHONE.encode()).hexdigest() not in _stored_text(store)
    assert PHONE not in _stored_text(store)
    other_store, other_pool = _pool()
    _import(other_pool)
    first_key = next(key for namespace, key in store._payloads if namespace == PHONE_INDEX_NAMESPACE)
    other_key = next(key for namespace, key in other_store._payloads if namespace == PHONE_INDEX_NAMESPACE)
    assert first_key != other_key


@pytest.mark.parametrize(
    "text",
    [
        "phone,label,password\n+12025550100,Good,fake-password",
        "+12025550100,https://example.invalid/credential",
        "+12025550100,+12025550101",
        "+12025550100,123456",
        "+12025550100,999-999-9999",
        "+12025550100,abcdef0123456789abcdef0123456789",
        "invalid-phone,Good",
        "+12025550100,Good,extra",
        '+12025550100,"unclosed',
    ],
)
def test_invalid_import_never_echoes_raw_phone_or_secret_and_cannot_commit(text):
    store, pool = _pool()
    preview = _preview(pool, text)
    assert preview["error_count"] >= 1
    assert PHONE not in repr(preview)
    assert "fake-password" not in repr(preview)
    assert "example.invalid" not in repr(preview)
    assert "abcdef0123456789abcdef0123456789" not in repr(preview)
    with pytest.raises(PoolError) as error:
        _confirm(pool, text, preview)
    _error(error, "import_invalid_rows")
    assert all(count == 0 for count in _counts(store).values())


@pytest.mark.parametrize("key", [None, "not-a-fernet-key"])
def test_missing_or_bad_encryption_config_blocks_import_without_write(key):
    store, pool = _pool(settings=Settings(provider_secret_encryption_key=key))
    with pytest.raises(PoolConfigurationError):
        _preview(pool, PHONE)
    assert all(count == 0 for count in _counts(store).values())


def test_import_confirm_replays_only_exact_intent_and_rejects_stale_preview():
    store, pool = _pool()
    preview = _preview(pool, PHONE)
    first = _confirm(pool, PHONE, preview)
    assert _confirm(pool, PHONE, preview) == first
    with pytest.raises(PoolError) as error:
        _confirm(pool, PHONE, preview, key="another")
    _error(error, "preview_changed")

    other = _preview(pool, PHONE_TWO)
    with pytest.raises(PoolError) as error:
        _confirm(pool, PHONE_TWO, other)
    _error(error, "idempotency_conflict")
    assert _counts(store)[INTAKE_NAMESPACE] == _counts(store)[IMPORT_NAMESPACE] == 1


def test_existing_phone_role_cannot_be_imported_to_another_application_or_revision():
    store, pool = _pool()
    intake = _import(pool)
    duplicate = _preview(pool, PHONE)
    assert duplicate["duplicate_count"] == 1
    assert duplicate["rows"][0]["intake_id"] == intake["id"]
    for application, revision in ((APP, "b" * 64), ("different_app", REVISION)):
        preview = _preview(pool, PHONE, application, revision=revision)
        assert preview["rows"][0]["error_code"] == "application_conflict"
        with pytest.raises(PoolError):
            _confirm(pool, PHONE, preview, key=application, application=application, revision=revision)
    assert pool.get_intake(intake["id"]) == intake
    assert _counts(store)[INTAKE_NAMESPACE] == 1


def test_challenge_secret_is_replaced_atomically_not_leaked_and_old_attempt_cannot_write():
    store, pool = _pool()
    original = _import(pool)
    started = pool.transition_intake(original, {"status": "CODE_REQUIRED"}, challenge_secret=CHALLENGE)
    password = pool.transition_intake(
        started, {"status": "PASSWORD_REQUIRED"}, challenge_secret="fake-password"
    )
    assert pool.read_secret(password["challenge_ref"]) == "fake-password"
    assert started["challenge_ref"] != password["challenge_ref"]
    with pytest.raises(PoolError):
        pool.read_secret(started["challenge_ref"])
    before = _counts(store)
    with pytest.raises(PoolError) as error:
        pool.transition_intake(started, {"status": "VERIFYING_CODE"}, challenge_secret="other-secret")
    _error(error, "stale_revision")
    assert _counts(store) == before
    assert "fake-password" not in _stored_text(store)
    assert "fake-password" not in repr(pool.list_intakes())
    expired = pool.transition_intake(password, {"status": "EXPIRED"}, clear_challenge=True)
    assert expired["challenge_ref"] is None
    assert _counts(store)[VAULT_NAMESPACE] == 1


def test_promotion_without_username_creates_needs_setup_not_a_publish_authority():
    store, pool = _pool()
    prepared = _reserve(pool, _import(pool))
    authorized = _promote(pool, prepared)
    account = pool.get_account(authorized["account_id"])
    session = pool.get_session(authorized["session_id"])

    assert account["ownership"] == "PARTIZAN"
    assert account["native_id"] == 10001
    assert account["status"] == "NEEDS_SETUP"
    assert account["session_ids"] == {"PUBLISH": session["id"]}
    assert session["status"] == "ACTIVE"
    assert session["application_revision"] == REVISION
    assert pool.read_secret(session["secret_ref"]) == SESSION
    assert authorized["challenge_ref"] is None
    assert authorized["status"] == "AUTHORIZED"
    assert pool.list_accounts()[0]["account_status"] == "NEEDS_SETUP"
    assert pool.list_intakes()[0]["attempt_id"] == "synthetic-attempt"
    for public in (pool.list_accounts(), pool.list_intakes()):
        assert "secret_ref" not in repr(public)
        assert "phone_ref" not in repr(public)
        assert "native_id" not in repr(public)
        assert "application_revision" not in repr(public)
    assert SESSION not in _stored_text(store)
    assert CHALLENGE not in _stored_text(store)
    assert _counts(store)[VAULT_NAMESPACE] == 2


def test_explicit_second_role_same_phone_reuses_identity_with_independent_credentials():
    store, pool = _pool()
    first = _promote(pool, _reserve(pool, _import(pool)), username="AccountOne")
    first_session_record = pool.get_session(first["session_id"])
    second = _import(pool, key="second-role", role="SEARCH", application="search_app", revision="b" * 64)
    assert first["phone_ref"] == second["phone_ref"]
    authorized = _promote(pool, _reserve(pool, second), username="AccountOne", secret="search-session-secret")
    assert authorized["account_id"] == first["account_id"]
    assert authorized["session_id"] != first["session_id"]
    assert _counts(store)[NATIVE_INDEX_NAMESPACE] == _counts(store)[ACCOUNT_NAMESPACE] == 1
    assert _counts(store)[VAULT_NAMESPACE] == 3
    assert pool.get_session(first["session_id"]) == first_session_record
    search = pool.get_session(authorized["session_id"])
    revoked = pool.transition_session(search, {"status": "REVOKED"}, clear_secret=True)
    assert revoked["secret_ref"] is None
    assert pool.get_session(first["session_id"]) == first_session_record
    assert pool.read_secret(first_session_record["secret_ref"]) == SESSION


@pytest.mark.parametrize("collision", ["same_native_other_phone", "same_phone_other_native", "stale"])
def test_identity_conflicts_or_stale_promotion_never_replace_first_session(collision):
    store, pool = _pool()
    first_pending = _reserve(pool, _import(pool))
    first = _promote(pool, first_pending)
    first_session = pool.get_session(first["session_id"])
    if collision == "stale":
        contender = first_pending
        native = 10001
    elif collision == "same_native_other_phone":
        contender = _reserve(pool, _import(pool, PHONE_TWO, key="other-phone"))
        native = 10001
    else:
        contender = _reserve(pool, _import(pool, key="other-role", role="SEARCH"))
        native = 10002
    before = _counts(store)
    with pytest.raises(PoolError):
        _promote(pool, contender, native=native, secret="replacement-forbidden")
    assert pool.get_session(first["session_id"]) == first_session
    assert pool.read_secret(first_session["secret_ref"]) == SESSION
    assert _counts(store) == before


@pytest.mark.parametrize(
    ("namespace", "legacy", "username"),
    [
        ("customer_telegram_connection", {"telegram_user_id": 10001, "status": "REVOKED"}, None),
        ("managed_telegram_connection", {"username": "@KnownLegacy"}, "knownlegacy"),
        ("managed_telegram_connection", {"native_id": "10001"}, None),
    ],
)
def test_known_legacy_identity_collision_preserves_old_records(namespace, legacy, username):
    store, pool = _pool()
    store.put(namespace, "existing", {**legacy, "secret_reference": "existing-ref"})
    prepared = _reserve(pool, _import(pool))
    before = _counts(store)

    with pytest.raises(PoolError) as error:
        _promote(pool, prepared, username=username)
    _error(error, "legacy_identity")
    assert _counts(store) == before
    assert store.get(namespace, "existing") == {**legacy, "secret_reference": "existing-ref"}
    assert pool.get_intake(prepared["id"]) == prepared


def test_recheck_refreshes_username_and_keeps_session_ref_and_legacy_conflict_blocks_change():
    store, pool = _pool()
    intake = _promote(pool, _reserve(pool, _import(pool)))
    session = pool.get_session(intake["session_id"])
    checking = pool.transition_session(session, {"status": "CHECKING", "check_started_at": WHEN})
    complete = pool.complete_recheck(checking, username="UpdatedName", now=WHEN)
    assert complete["secret_ref"] == session["secret_ref"]
    assert pool.read_secret(complete["secret_ref"]) == SESSION
    assert pool.list_accounts()[0]["username"] == pool.list_intakes()[0]["username"] == "UpdatedName"
    assert pool.list_accounts()[0]["account_status"] == "AUTHORIZED"
    checking = pool.transition_session(complete, {"status": "CHECKING"})
    store.put("customer_telegram_connection", "existing", {"telegram_user_id": 10001})
    with pytest.raises(PoolError) as error:
        pool.complete_recheck(checking, username="Changed", now=WHEN)
    _error(error, "legacy_identity")
    assert pool.get_session(checking["id"]) == checking
    assert pool.list_accounts()[0]["username"] == "UpdatedName"


class _BarrierStore(MemoryRuntimeStateStore):
    barrier = None

    def replace_snapshots(self, changes):
        if self.barrier is not None:
            self.barrier.wait(timeout=10)
        return super().replace_snapshots(changes)


@pytest.mark.parametrize("same_key", [True, False])
def test_racing_imports_produce_one_intake_and_no_orphan_vault_rows(same_key):
    store, pool = _pool(store=_BarrierStore())
    settings = pool._settings
    preview = _preview(pool, PHONE)
    store.barrier = Barrier(2)

    def writer(index):
        worker = PoolStore(store, settings)
        try:
            return _confirm(worker, PHONE, preview, key="same" if same_key else f"key-{index}")
        except PoolError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(writer, [1, 2]))
    assert _counts(store)[INTAKE_NAMESPACE] == _counts(store)[VAULT_NAMESPACE] == 1
    assert _counts(store)[IMPORT_NAMESPACE] == _counts(store)[PHONE_INDEX_NAMESPACE] == 1
    if same_key:
        assert outcomes[0] == outcomes[1]
    else:
        assert sum(isinstance(item, PoolError) for item in outcomes) == 1
        assert next(item.code for item in outcomes if isinstance(item, PoolError)) == "preview_changed"


def test_racing_native_id_promotion_has_one_winner_and_no_orphan_sessions():
    store, pool = _pool(store=_BarrierStore())
    prepared = [
        _reserve(pool, _import(pool, PHONE)),
        _reserve(pool, _import(pool, PHONE_TWO, key="second")),
    ]
    settings = pool._settings
    store.barrier = Barrier(2)

    def writer(intake):
        try:
            return _promote(PoolStore(store, settings), intake)
        except PoolError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(writer, prepared))
    assert sum(isinstance(item, dict) for item in outcomes) == 1
    assert _counts(store)[ACCOUNT_NAMESPACE] == _counts(store)[NATIVE_INDEX_NAMESPACE] == 1
    assert _counts(store)[SESSION_NAMESPACE] == 1
    # Two encrypted phones, the winner session, and the still-pending challenge.
    assert _counts(store)[VAULT_NAMESPACE] == 4


def test_key_rotation_attempt_fails_closed_and_cannot_duplicate_phone():
    store, pool = _pool()
    intake = _import(pool)
    before = _counts(store)
    rotated = PoolStore(store, _settings())
    for action in (
        lambda: _preview(rotated, PHONE),
        lambda: rotated.read_secret(intake["phone_ref"]),
        lambda: rotated.transition_intake(intake, {"status": "STARTING"}),
        lambda: rotated.validate_configuration(),
    ):
        with pytest.raises(PoolConfigurationError) as error:
            action()
        _error(error, "configuration_required")
    assert _counts(store) == before
    assert pool.read_secret(intake["phone_ref"]) == PHONE


def test_racing_first_import_with_different_encryption_keys_persists_only_winner():
    store = _BarrierStore()
    workers = [PoolStore(store, _settings()), PoolStore(store, _settings())]
    previews = [_preview(worker, PHONE) for worker in workers]
    store.barrier = Barrier(2)

    def writer(index):
        try:
            return _confirm(workers[index], PHONE, previews[index])
        except PoolError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(writer, (0, 1)))
    assert len([item for item in outcomes if isinstance(item, dict)]) == 1
    assert next(item.code for item in outcomes if isinstance(item, PoolError)) == "configuration_required"
    assert _counts(store)[INTAKE_NAMESPACE] == _counts(store)[VAULT_NAMESPACE] == 1
    assert _counts(store)[KEY_CHECK_NAMESPACE] == 1


def _start(pool, record, when):
    return pool.transition_intake(record, {"status": "STARTING", "last_started_at": when, "started_at": when})


def test_phone_gate_prevents_cross_role_overlap_and_cooldown_bypass():
    store, pool = _pool()
    publish = _import(pool)
    search = _import(pool, role="SEARCH", key="search")
    started = _start(pool, publish, WHEN)
    with pytest.raises(PoolError) as error:
        _start(pool, search, WHEN + timedelta(minutes=20))
    _error(error, "phone_login_in_progress")
    expired = pool.transition_intake(started, {"status": "EXPIRED"})
    assert expired["status"] == "EXPIRED"
    with pytest.raises(PoolError):
        _start(pool, search, WHEN + timedelta(seconds=30))
    new = _start(pool, search, WHEN + timedelta(seconds=61))
    assert new["status"] == "STARTING"
    assert _counts(store)[PHONE_LOGIN_NAMESPACE] == 1


@pytest.mark.parametrize("status", ["BLOCKED", "IDENTITY_CONFLICT", "RECONCILIATION_REQUIRED"])
def test_cross_role_gate_blocks_unresolved_or_blocked_phone_even_later(status):
    _, pool = _pool()
    first = _start(pool, _import(pool), WHEN)
    pool.transition_intake(first, {"status": status})
    next_role = _import(pool, role="SEARCH", key="search")
    with pytest.raises(PoolError) as error:
        _start(pool, next_role, WHEN + timedelta(days=1))
    _error(error, "phone_login_in_progress")


def test_two_roles_racing_start_only_claim_one_phone():
    store, pool = _pool(store=_BarrierStore())
    roles = [_import(pool), _import(pool, role="SEARCH", key="search")]
    store.barrier = Barrier(2)

    def writer(record):
        try:
            return _start(PoolStore(store, pool._settings), record, WHEN)
        except PoolError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(writer, roles))
    assert sum(isinstance(item, dict) for item in outcomes) == 1
    assert sum(record["status"] == "STARTING" for record in pool.list_intakes()) == 1
    assert _counts(store)[PHONE_LOGIN_NAMESPACE] == 1


def test_isolated_postgresql_phone_import_race_and_native_identity_uniqueness():
    database = urlsplit(os.environ.get("DATABASE_URL", ""))
    if os.environ.get("CI") != "true" or database.hostname not in ("localhost", "127.0.0.1", "::1"):
        pytest.skip("requires an isolated migrated CI PostgreSQL service")
    from app.runtime_store import DatabaseRuntimeStateStore

    class ScopedStore(DatabaseRuntimeStateStore):
        prefix = f"pooltest-{uuid4().hex[:12]}-"
        barrier = None

        def get(self, namespace, key):
            return super().get(self.prefix + namespace, key)

        def list_namespace(self, namespace, *, match=None):
            return super().list_namespace(self.prefix + namespace, match=match)

        def replace_snapshots(self, changes):
            if self.barrier is not None:
                self.barrier.wait(timeout=10)
            return super().replace_snapshots(
                [
                    (self.prefix + namespace, key, expected, replacement)
                    for namespace, key, expected, replacement in changes
                ]
            )

        def cleanup(self):
            for namespace in POOL_NAMESPACES:
                super().clear_namespace(self.prefix + namespace)

    store, pool = _pool(store=ScopedStore())
    try:
        preview = _preview(pool, PHONE)
        store.barrier = Barrier(2)

        def import_writer(key):
            try:
                return _confirm(PoolStore(store, pool._settings), PHONE, preview, key=key)
            except PoolError as error:
                return error

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(import_writer, ("db-one", "db-two")))
        assert sum(isinstance(item, dict) for item in outcomes) == 1
        assert _counts(store)[INTAKE_NAMESPACE] == _counts(store)[VAULT_NAMESPACE] == 1

        store.barrier = None
        first = pool.get_intake(pool.list_intakes()[0]["id"])
        prepared = [_reserve(pool, first), _reserve(pool, _import(pool, PHONE_TWO, key="another"))]
        store.barrier = Barrier(2)

        def promote_writer(record):
            try:
                return _promote(PoolStore(store, pool._settings), record)
            except PoolError as error:
                return error

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(promote_writer, prepared))
        assert sum(isinstance(item, dict) for item in outcomes) == 1
        assert _counts(store)[ACCOUNT_NAMESPACE] == _counts(store)[NATIVE_INDEX_NAMESPACE] == 1
        assert _counts(store)[SESSION_NAMESPACE] == 1
    finally:
        store.cleanup()


def test_public_list_marks_missing_changed_or_disallowed_app_without_exposing_revision():
    _, pool = _pool()
    _promote(pool, _reserve(pool, _import(pool)))
    cases = (
        ({APP: SimpleNamespace(revision=REVISION, roles={"PUBLISH"})}, True),
        ({APP: SimpleNamespace(revision="b" * 64, roles={"PUBLISH"})}, False),
        ({APP: SimpleNamespace(revision=REVISION, roles={"SEARCH"})}, False),
        ({}, False),
    )
    for mapping, expected in cases:
        for row in pool.list_intakes(mapping) + pool.list_accounts(mapping):
            assert row["application_current"] is expected
            assert "application_revision" not in row
            assert REVISION not in repr(row)
    assert "application_current" not in pool.list_intakes()[0]
