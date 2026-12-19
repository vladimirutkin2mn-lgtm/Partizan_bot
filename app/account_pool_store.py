"""Isolated Partizan account intake and encrypted pool credentials.

This module never uses provider APIs, creates assignments, or grants publication
authority. Existing customer and managed connections remain untouched.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import re
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken

if TYPE_CHECKING:
    from app.config import Settings
    from app.runtime_store import RuntimeStateStore, SnapshotChange

PHONE_INDEX_NAMESPACE = "pool_phone_index"
INTAKE_NAMESPACE = "pool_intake"
ACCOUNT_NAMESPACE = "pool_account"
NATIVE_INDEX_NAMESPACE = "pool_native_index"
SESSION_NAMESPACE = "pool_session"
VAULT_NAMESPACE = "pool_vault"
IMPORT_NAMESPACE = "pool_import_receipt"
KEY_CHECK_NAMESPACE = "pool_key_check"
PHONE_LOGIN_NAMESPACE = "pool_phone_login"
_KEY_CHECK_ID = "v1"

_ROLES = {"SEARCH", "PUBLISH"}
_INTAKE_STATES = {
    "PENDING",
    "STARTING",
    "CODE_REQUIRED",
    "VERIFYING_CODE",
    "PASSWORD_REQUIRED",
    "VERIFYING_PASSWORD",
    "AUTHORIZED",
    "EXPIRED",
    "RETRY_REQUIRED",
    "BLOCKED",
    "IDENTITY_CONFLICT",
    "RECONCILIATION_REQUIRED",
}
_SESSION_STATES = {"ACTIVE", "CHECKING", "REVOKED", "QUARANTINED", "CHECK_REQUIRED"}
_INTAKE_TIMES = {
    "started_at",
    "expires_at",
    "retry_after",
    "last_started_at",
    "updated_at",
    "start_window_at",
    "verification_started_at",
}
_INTAKE_COUNTERS = {
    "attempts",
    "code_attempts",
    "password_attempts",
    "start_base_revision",
    "starts_in_window",
}
_INTAKE_TOKENS = {"attempt_id", "operation_token", "start_key_hash"}
_SESSION_TIMES = {"last_checked_at", "retry_after", "check_started_at", "updated_at"}
_LEGACY_NAMESPACES = ("customer_telegram_connection", "managed_telegram_connection")
_MAX_IMPORT_ROWS = 1000
_MAX_IMPORT_CHARS = 150_000
_APP_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_ERROR_CODE = re.compile(r"[A-Za-z0-9_]{1,64}\Z")
_USERNAME = re.compile(r"[A-Za-z0-9_]{1,64}\Z")


class PoolError(RuntimeError):
    """Only a fixed, safe error code is exposed to the caller."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class PoolConfigurationError(PoolError):
    pass


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _timestamp(value) -> str | None:
    if value is None:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError
        return parsed.astimezone(UTC).isoformat()
    except (ValueError, TypeError, OverflowError):
        raise PoolError("invalid_transition") from None


def _uuid(value: UUID | str) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise PoolError("invalid_id") from None


def _normalize_phone(value: str) -> str | None:
    if not re.fullmatch(r"[+0-9 ().\-\t]{1,64}", value):
        return None
    value = re.sub(r"[ ().\-\t]", "", value)
    if value.startswith("00"):
        value = "+" + value[2:]
    if re.fullmatch(r"\+[1-9][0-9]{6,14}", value) is None:
        return None
    return value


def _mask(phone: str) -> str:
    return "+" + "*" * (len(phone) - 5) + phone[-4:]


def _label(value: str) -> str | None:
    value = value.strip()
    if not value:
        return ""
    if (
        len(value) > 64
        or not any(c.isalpha() for c in value)
        or any(not (c.isalpha() or c in " -_" or c in "0123456789") for c in value)
    ):
        return None
    # Internal labels should not be another place to paste credentials or a number.
    if re.search(r"[0-9]{7,}", re.sub(r"[ _-]", "", value)) or re.search(r"[^ _-]{32,}", value):
        return None
    return value


def _application(application: str, role: str, revision: str) -> None:
    if (
        not isinstance(application, str)
        or not _APP_NAME.fullmatch(application)
        or not isinstance(role, str)
        or role not in _ROLES
        or not isinstance(revision, str)
        or not _SHA.fullmatch(revision)
    ):
        raise PoolError("invalid_application")


class PoolStore:
    def __init__(self, store: RuntimeStateStore, settings: Settings) -> None:
        self._store = store
        self._settings = settings

    def _crypto(self) -> tuple[Fernet, bytes]:
        configured = self._settings.provider_secret_encryption_key
        if configured is None:
            raise PoolConfigurationError("encryption_required")
        try:
            encoded = configured.get_secret_value().encode("ascii")
            cipher = Fernet(encoded)
            key = base64.urlsafe_b64decode(encoded)
        except (ValueError, TypeError, UnicodeError):
            raise PoolConfigurationError("encryption_invalid") from None
        # Derive a different key for deterministic indexes/receipts. Never use
        # an unkeyed phone digest: phone-number space is easy to enumerate.
        index_key = hmac.digest(key, b"partizan.account-pool.index-key.v1", "sha256")
        sentinel = self._store.get(KEY_CHECK_NAMESPACE, _KEY_CHECK_ID)
        if sentinel is None and (
            self._store.list_namespace(PHONE_INDEX_NAMESPACE) or self._store.list_namespace(VAULT_NAMESPACE)
        ):
            # Re-read in case another process committed the first import just
            # after our initial read. Existing data without a sentinel is unsafe.
            sentinel = self._store.get(KEY_CHECK_NAMESPACE, _KEY_CHECK_ID)
            if sentinel is None:
                raise PoolConfigurationError("configuration_required")
        if sentinel is not None:
            expected = self._key_check(index_key)
            actual = sentinel.get("check")
            if not isinstance(actual, str) or not hmac.compare_digest(expected["check"], actual):
                raise PoolConfigurationError("configuration_required")
        return cipher, index_key

    @staticmethod
    def _key_check(index_key: bytes) -> dict:
        return {"check": hmac.digest(index_key, b"partizan.account-pool.key-check.v1", "sha256").hex()}

    def validate_configuration(self) -> None:
        self._crypto()

    def _mac(self, domain: str, value: str) -> str:
        _, key = self._crypto()
        return hmac.new(key, (domain + "\0" + value).encode("utf-8"), hashlib.sha256).hexdigest()

    def _vault_row(self, kind: str, value: str) -> tuple[str, dict]:
        if not isinstance(value, str) or not value:
            raise PoolError("invalid_secret")
        cipher, _ = self._crypto()
        reference = str(uuid4())
        encrypted = cipher.encrypt(
            _json({"reference": reference, "kind": kind, "value": value}).encode("utf-8")
        )
        return reference, {"kind": kind, "ciphertext": encrypted.decode("ascii")}

    def read_secret(self, reference: str | UUID | None) -> str:
        if reference is None:
            raise PoolError("secret_unavailable")
        reference = _uuid(reference)
        record = self._store.get(VAULT_NAMESPACE, reference)
        if record is None:
            raise PoolError("secret_unavailable")
        cipher, _ = self._crypto()
        try:
            payload = json.loads(cipher.decrypt(record["ciphertext"].encode("ascii")))
            if (
                payload["reference"] != reference
                or payload["kind"] != record["kind"]
                or not isinstance(payload["value"], str)
                or not payload["value"]
            ):
                raise ValueError
            return payload["value"]
        except (KeyError, TypeError, AttributeError, InvalidToken, ValueError, UnicodeError):
            raise PoolConfigurationError("secret_unavailable") from None

    def _remove_secret(self, reference: str | None) -> list:
        if reference is None:
            return []
        reference = _uuid(reference)
        record = self._store.get(VAULT_NAMESPACE, reference)
        return [(VAULT_NAMESPACE, reference, record, None)] if record is not None else []

    def _parse_rows(self, text: str) -> list[tuple[int, str | None, str | None, str | None]]:
        if not isinstance(text, str) or len(text) > _MAX_IMPORT_CHARS:
            raise PoolError("import_too_large")
        first = next((line for line in text.splitlines() if line.strip()), "")
        delimiter = ";" if ";" in first and "," not in first else ","
        counter = 0
        rows = []
        try:
            reader = csv.reader(
                io.StringIO(text.lstrip("\ufeff"), newline=""), delimiter=delimiter, strict=True
            )
            for values in reader:
                if not values or (len(values) == 1 and not values[0].strip()):
                    continue
                counter += 1
                row_no = reader.line_num
                if counter == 1 and values[0].strip().casefold() == "phone":
                    if [value.strip().casefold() for value in values] not in (["phone"], ["phone", "label"]):
                        rows.append((row_no, None, None, "invalid_columns"))
                    continue
                if len(rows) >= _MAX_IMPORT_ROWS:
                    raise PoolError("import_too_large")
                if len(values) not in (1, 2):
                    rows.append((row_no, None, None, "invalid_columns"))
                    continue
                phone = _normalize_phone(values[0].strip())
                label = _label(values[1]) if len(values) == 2 else ""
                if phone is None:
                    rows.append((row_no, None, None, "invalid_phone"))
                elif label is None:
                    rows.append((row_no, phone, None, "invalid_label"))
                else:
                    rows.append((row_no, phone, label, None))
        except csv.Error:
            # Never include the CSV reader exception or the malformed row itself.
            rows.append((counter + 1, None, None, "invalid_csv"))
        return rows

    def _inspect_import(self, text: str, application: str, role: str, application_revision: str):
        self.validate_configuration()
        _application(application, role, application_revision)
        results = []
        pending = []
        seen = set()
        dependencies = {}
        for row_no, phone, label, error in self._parse_rows(text):
            row = {
                "row": row_no,
                "phone_mask": _mask(phone) if phone else None,
                "label": label,
                "role": role,
                "application": application,
                "status": "ERROR" if error else "NEW",
                "error_code": error,
                "intake_id": None,
            }
            results.append(row)
            if error:
                continue
            index_key = self._mac("phone", phone)
            index = self._store.get(PHONE_INDEX_NAMESPACE, index_key)
            dependencies[index_key] = index
            if index_key in seen:
                row.update(status="DUPLICATE", error_code="duplicate_in_file")
                continue
            seen.add(index_key)
            existing = (index or {}).get("roles", {}).get(role)
            if existing:
                intake = self.get_intake(existing)
                if intake is None:
                    raise PoolError("pool_inconsistent")
                if (
                    intake["application"] != application
                    or intake["application_revision"] != application_revision
                ):
                    row.update(status="ERROR", error_code="application_conflict")
                else:
                    row.update(status="DUPLICATE", error_code="already_imported", intake_id=intake["id"])
                continue
            pending.append((phone, label, index_key, index))
        counts = {
            "new_count": sum(row["status"] == "NEW" for row in results),
            "duplicate_count": sum(row["status"] == "DUPLICATE" for row in results),
            "error_count": sum(row["status"] == "ERROR" for row in results),
        }
        intent_hash = self._mac("import-intent", _json([application, role, application_revision, text]))
        preview_hash = self._mac("import-preview", _json([intent_hash, results, dependencies]))
        return {"preview_hash": preview_hash, "rows": results, **counts}, pending, intent_hash

    def import_preview(self, text: str, application: str, role: str, *, application_revision: str) -> dict:
        preview, _, _ = self._inspect_import(text, application, role, application_revision)
        return preview

    def import_confirm(
        self,
        text: str,
        application: str,
        role: str,
        preview_hash: str,
        idempotency_key: str,
        *,
        application_revision: str,
    ) -> dict:
        self.validate_configuration()
        _application(application, role, application_revision)
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128:
            raise PoolError("invalid_idempotency_key")
        if not isinstance(preview_hash, str) or not _SHA.fullmatch(preview_hash):
            raise PoolError("invalid_preview")
        if not isinstance(text, str) or len(text) > _MAX_IMPORT_CHARS:
            raise PoolError("import_too_large")
        receipt_key = self._mac("import-receipt", idempotency_key)
        intent_hash = self._mac("import-intent", _json([application, role, application_revision, text]))
        request_hash = self._mac("import-confirm", _json([intent_hash, preview_hash]))

        def replay():
            old = self._store.get(IMPORT_NAMESPACE, receipt_key)
            if old is None:
                return None
            if not hmac.compare_digest(old["request_hash"], request_hash):
                raise PoolError("idempotency_conflict")
            return deepcopy(old["result"])

        existing = replay()
        if existing is not None:
            return existing
        preview, pending, _ = self._inspect_import(text, application, role, application_revision)
        if not hmac.compare_digest(preview_hash, preview["preview_hash"]):
            existing = replay()
            if existing is not None:
                return existing
            raise PoolError("preview_changed")
        if preview["error_count"]:
            raise PoolError("import_invalid_rows")
        ids, changes = self._import_changes(pending, application, role, application_revision)
        result = {**preview, "imported_intake_ids": ids, "imported_count": len(ids)}
        changes.append(
            (IMPORT_NAMESPACE, receipt_key, None, {"request_hash": request_hash, "result": result})
        )
        if self._store.replace_snapshots(changes):
            return deepcopy(result)
        self.validate_configuration()
        existing = replay()
        if existing is not None:
            return existing
        raise PoolError("preview_changed")

    def prepare_workspace_publish(
        self, phone: str, application: str, application_revision: str, scope: str, idempotency_key: str,
    ) -> tuple[dict, list[SnapshotChange]]:
        """Prepare a single *new* phone for the workspace's atomic ownership claim."""
        if not isinstance(phone, str) or not re.fullmatch(r"\+[1-9][0-9]{6,14}", phone):
            raise PoolError("invalid_phone")
        if not isinstance(idempotency_key, str) or not _TOKEN.fullmatch(idempotency_key):
            raise PoolError("invalid_idempotency_key")
        _application(application, "PUBLISH", application_revision)
        # Require absence of the entire phone index at commit, including SEARCH.
        # An existing intake from any scope can never be adopted or disclosed.
        pending = [(phone, "", self._mac("phone", phone), None)]
        ids, changes = self._import_changes(
            pending, application, "PUBLISH", application_revision, workspace_scope=scope,
        )
        return {
            "id": ids[0],
            "key": self._mac("workspace-key", _json([scope, idempotency_key])),
            "intent": self._mac("workspace-intent", _json([scope, phone, application, application_revision])),
            "created_at": _now(),
        }, changes

    def _import_changes(
        self, pending, application: str, role: str, application_revision: str, *, workspace_scope=None,
    ) -> tuple[list[str], list[SnapshotChange]]:
        changes = []
        _, index_secret = self._crypto()
        sentinel = self._store.get(KEY_CHECK_NAMESPACE, _KEY_CHECK_ID)
        key_check = self._key_check(index_secret)
        if sentinel is None:
            # First import under a key atomically establishes the pool key.
            # Concurrent first import using another key must fail this CAS.
            changes.append((KEY_CHECK_NAMESPACE, _KEY_CHECK_ID, None, key_check))
        elif sentinel != key_check:
            raise PoolConfigurationError("configuration_required")
        ids = []
        for phone, label, index_key, old in pending:
            if old is None:
                phone_ref, vault = self._vault_row("PHONE", phone)
                changes.append((VAULT_NAMESPACE, phone_ref, None, vault))
                index = {"phone_ref": phone_ref, "phone_mask": _mask(phone), "roles": {}, "account_id": None}
            else:
                index = deepcopy(old)
            intake_id = str(uuid4())
            index["roles"][role] = intake_id
            record = {
                "id": intake_id,
                "phone_ref": index["phone_ref"],
                "phone_mask": index["phone_mask"],
                "label": label,
                "platform": "TELEGRAM",
                "role": role,
                "application": application,
                "application_id": application,
                "application_revision": application_revision,
                "status": "PENDING",
                "revision": 0,
                "challenge_ref": None,
                "account_id": None,
                "session_id": None,
                "username": None,
                "attempts": 0,
                "code_attempts": 0,
                "password_attempts": 0,
                "created_at": _now(),
            }
            if workspace_scope is not None:
                record["workspace_scope"] = workspace_scope
            changes.append((INTAKE_NAMESPACE, intake_id, None, record))
            changes.append((PHONE_INDEX_NAMESPACE, index_key, old, index))
            ids.append(intake_id)
        return ids, changes

    def get_intake(self, intake_id: str | UUID) -> dict | None:
        return deepcopy(self._store.get(INTAKE_NAMESPACE, _uuid(intake_id)))

    def get_account(self, account_id: str | UUID) -> dict | None:
        return deepcopy(self._store.get(ACCOUNT_NAMESPACE, _uuid(account_id)))

    def get_session(self, session_id: str | UUID) -> dict | None:
        return deepcopy(self._store.get(SESSION_NAMESPACE, _uuid(session_id)))

    def intake_view(self, record: dict) -> dict:
        fields = (
            "id",
            "revision",
            "application",
            "application_id",
            "role",
            "status",
            "phone_mask",
            "label",
            "account_id",
            "session_id",
            "username",
            "error_code",
            "attempt_id",
            "started_at",
            "expires_at",
            "retry_after",
            "last_started_at",
            "attempts",
            "created_at",
            "updated_at",
        )
        view = {**{field: record.get(field) for field in fields}, "intake_id": record["id"]}
        account = self.get_account(record["account_id"]) if record.get("account_id") else None
        if account is not None:
            view.update(account_status=account["status"], username=account["username"])
        else:
            view["account_status"] = None
        return view

    def session_view(self, record: dict) -> dict:
        account = self.get_account(record["account_id"])
        if account is None:
            raise PoolError("pool_inconsistent")
        fields = (
            "revision",
            "application",
            "application_id",
            "role",
            "status",
            "account_id",
            "phone_mask",
            "label",
            "last_checked_at",
            "check_started_at",
            "error_code",
            "retry_after",
            "intake_id",
            "created_at",
        )
        return {
            **{field: record.get(field) for field in fields},
            "id": account["id"],
            "session_id": record["id"],
            "username": account["username"],
            "account_status": account["status"],
        }

    @staticmethod
    def _application_status(record: dict, applications: dict | None) -> dict:
        if applications is None:
            return {}
        app = applications.get(record["application_id"])
        return {
            "application_current": bool(
                app is not None
                and app.revision == record["application_revision"]
                and record["role"] in app.roles
            )
        }

    def list_intakes(self, applications: dict | None = None) -> list[dict]:
        return [
            {**self.intake_view(record), **self._application_status(record, applications)}
            for record in self._store.list_namespace(INTAKE_NAMESPACE)
        ]

    def list_accounts(self, applications: dict | None = None) -> list[dict]:
        return [
            {**self.session_view(record), **self._application_status(record, applications)}
            for record in self._store.list_namespace(SESSION_NAMESPACE)
        ]

    def _updated(self, expected: dict, updates: dict, *, session: bool = False) -> dict:
        states = _SESSION_STATES if session else _INTAKE_STATES
        times = _SESSION_TIMES if session else _INTAKE_TIMES
        counters = set() if session else _INTAKE_COUNTERS
        tokens = set() if session else _INTAKE_TOKENS
        if not isinstance(updates, dict) or set(updates) - (
            {"status", "error_code"} | times | counters | tokens
        ):
            raise PoolError("invalid_transition")
        normalized = {}
        for field, value in updates.items():
            if field == "status":
                if not isinstance(value, str) or value not in states:
                    raise PoolError("invalid_transition")
            elif field in times:
                value = _timestamp(value)
            elif field in counters:
                if type(value) is not int or not 0 <= value <= 10**9:
                    raise PoolError("invalid_transition")
            elif field in tokens:
                if value is not None and (not isinstance(value, str) or not _TOKEN.fullmatch(value)):
                    raise PoolError("invalid_transition")
            elif field == "error_code":
                if value is not None and (not isinstance(value, str) or not _ERROR_CODE.fullmatch(value)):
                    raise PoolError("invalid_transition")
            normalized[field] = value
        return {
            **expected,
            **normalized,
            "revision": expected["revision"] + 1,
            "updated_at": normalized.get("updated_at") or _now(),
        }

    def transition_intake(
        self,
        expected: dict,
        updates: dict,
        *,
        challenge_secret: str | None = None,
        clear_challenge: bool = False,
    ) -> dict:
        if clear_challenge and challenge_secret is not None:
            raise PoolError("invalid_transition")
        self.validate_configuration()
        updated = self._updated(expected, updates)
        changes = []
        if updates.get("status") == "STARTING":
            changes.append(
                self._claim_phone_login(
                    expected,
                    updated.get("last_started_at") or updated.get("started_at") or updated["updated_at"],
                )
            )
        if challenge_secret is not None or clear_challenge:
            changes += self._remove_secret(expected.get("challenge_ref"))
            if challenge_secret is not None:
                ref, vault = self._vault_row("CHALLENGE", challenge_secret)
                updated["challenge_ref"] = ref
                changes.append((VAULT_NAMESPACE, ref, None, vault))
            else:
                updated["challenge_ref"] = None
        changes.append((INTAKE_NAMESPACE, expected["id"], expected, updated))
        if not self._store.replace_snapshots(changes):
            raise PoolError("stale_revision")
        return deepcopy(updated)

    def _claim_phone_login(self, intake: dict, started_at: str) -> tuple:
        """One overlapping auth flow per phone, across explicit roles/applications.

        Keep the last holder so cooldown and uncertain outcomes cannot be
        bypassed by starting another role. This reads only pool state.
        """
        ref = intake["phone_ref"]
        old = self._store.get(PHONE_LOGIN_NAMESPACE, ref)
        if old is not None and old["intake_id"] != intake["id"]:
            holder = self.get_intake(old["intake_id"])
            if holder is None:
                raise PoolError("pool_inconsistent")
            if holder["status"] not in {"AUTHORIZED", "EXPIRED", "RETRY_REQUIRED"}:
                raise PoolError("phone_login_in_progress")
            now = datetime.fromisoformat(started_at)
            retry_after = holder.get("retry_after")
            last_start = holder.get("last_started_at")
            if (
                retry_after
                and datetime.fromisoformat(retry_after) > now
                or last_start
                and datetime.fromisoformat(last_start) + timedelta(seconds=60) > now
            ):
                raise PoolError("phone_login_in_progress")
        return (
            PHONE_LOGIN_NAMESPACE,
            ref,
            old,
            {"intake_id": intake["id"], "generation": uuid4().hex},
        )

    def transition_session(self, expected: dict, updates: dict, *, clear_secret: bool = False) -> dict:
        self.validate_configuration()
        updated = self._updated(expected, updates, session=True)
        changes = []
        if clear_secret:
            changes += self._remove_secret(expected.get("secret_ref"))
            updated["secret_ref"] = None
        changes.append((SESSION_NAMESPACE, expected["id"], expected, updated))
        if not self._store.replace_snapshots(changes):
            raise PoolError("stale_revision")
        return deepcopy(updated)

    def _legacy_collision(self, native_id: int, username: str | None) -> bool:
        for namespace in _LEGACY_NAMESPACES:
            for record in self._store.list_namespace(namespace):
                if any(
                    str(record.get(field)) == str(native_id)
                    for field in ("telegram_user_id", "native_account_id", "native_id", "user_id")
                ):
                    return True
                legacy_username = record.get("username")
                if (
                    username
                    and isinstance(legacy_username, str)
                    and (legacy_username.strip().lstrip("@").casefold() == username.casefold())
                ):
                    return True
        return False

    def assert_no_legacy_identity(self, native_id: int, username: str | None = None) -> None:
        if self._legacy_collision(native_id, self._validated_username(username)):
            raise PoolError("legacy_identity")

    def promote(
        self,
        expected_intake: dict,
        *,
        native_id: int,
        username: str | None,
        application_id: str,
        session_secret: str,
        now: datetime | None = None,
    ) -> dict:
        self.validate_configuration()
        if type(native_id) is not int or not 0 < native_id < 2**63:
            raise PoolError("identity_conflict")
        username = self._validated_username(username)
        intake = expected_intake
        if intake["application_id"] != application_id:
            raise PoolError("application_conflict")
        _application(application_id, intake["role"], intake["application_revision"])
        if intake["status"] not in {"VERIFYING_CODE", "VERIFYING_PASSWORD"}:
            raise PoolError("stale_revision")
        if self._legacy_collision(native_id, username):
            raise PoolError("legacy_identity")

        phone = self.read_secret(intake["phone_ref"])
        phone_key = self._mac("phone", phone)
        phone_index = self._store.get(PHONE_INDEX_NAMESPACE, phone_key)
        role = intake["role"]
        if not phone_index or phone_index["roles"].get(role) != intake["id"]:
            raise PoolError("identity_conflict")
        native_key = f"TELEGRAM:{native_id}"
        identity = self._store.get(NATIVE_INDEX_NAMESPACE, native_key)
        account_id = (identity or {}).get("account_id")
        if phone_index.get("account_id") != account_id:
            raise PoolError("identity_conflict")
        old = self.get_account(account_id) if account_id else None
        if account_id and (
            old is None or old["phone_ref"] != intake["phone_ref"] or old["native_id"] != native_id
        ):
            raise PoolError("identity_conflict")
        if old is not None and role in old["session_ids"]:
            raise PoolError("role_conflict")
        when = _timestamp(now or datetime.now(UTC))
        account_id = account_id or str(uuid4())
        session_id = str(uuid4())
        secret_ref, secret = self._vault_row("SESSION", session_secret)
        account = (
            deepcopy(old)
            if old is not None
            else {
                "id": account_id,
                "platform": "TELEGRAM",
                "ownership": "PARTIZAN",
                "native_id": native_id,
                "phone_ref": intake["phone_ref"],
                "phone_mask": intake["phone_mask"],
                "session_ids": {},
                "revision": -1,
                "created_at": when,
            }
        )
        account["session_ids"][role] = session_id
        account.update(
            username=username,
            status="AUTHORIZED" if username else "NEEDS_SETUP",
            revision=account["revision"] + 1,
            updated_at=when,
        )
        session = {
            "id": session_id,
            "account_id": account_id,
            "intake_id": intake["id"],
            "role": role,
            "phone_mask": intake["phone_mask"],
            "label": intake["label"],
            "native_id": native_id,
            "application": application_id,
            "application_id": application_id,
            "application_revision": intake["application_revision"],
            "secret_ref": secret_ref,
            "status": "ACTIVE",
            "revision": 0,
            "last_checked_at": when,
            "created_at": when,
        }
        updated = {
            **intake,
            "status": "AUTHORIZED",
            "revision": intake["revision"] + 1,
            "account_id": account_id,
            "session_id": session_id,
            "native_id": native_id,
            "username": username,
            "challenge_ref": None,
            "error_code": None,
            "retry_after": None,
            "updated_at": when,
        }
        changes = [
            (VAULT_NAMESPACE, secret_ref, None, secret),
            (SESSION_NAMESPACE, session_id, None, session),
            (ACCOUNT_NAMESPACE, account_id, old, account),
        ]
        changes += self._remove_secret(intake.get("challenge_ref"))
        changes += [
            (PHONE_INDEX_NAMESPACE, phone_key, phone_index, {**phone_index, "account_id": account_id}),
            (INTAKE_NAMESPACE, intake["id"], intake, updated),
        ]
        if identity is None:
            changes.append((NATIVE_INDEX_NAMESPACE, native_key, None, {"account_id": account_id}))
        if not self._store.replace_snapshots(changes):
            raise PoolError("stale_revision")
        return deepcopy(updated)

    @staticmethod
    def _validated_username(username: str | None) -> str | None:
        if username is not None:
            if not isinstance(username, str):
                raise PoolError("identity_conflict")
            username = username.strip().lstrip("@") or None
            if username is not None and not _USERNAME.fullmatch(username):
                raise PoolError("identity_conflict")
        return username

    def complete_recheck(self, expected_session: dict, *, username: str | None, now: datetime) -> dict:
        """Finish a check without replacing the credential or altering another role."""
        self.validate_configuration()
        if expected_session["status"] != "CHECKING" or expected_session.get("secret_ref") is None:
            raise PoolError("stale_revision")
        username = self._validated_username(username)
        native_id = expected_session["native_id"]
        when = _timestamp(now)
        updated = self._updated(
            expected_session,
            {
                "status": "ACTIVE",
                "last_checked_at": when,
                "retry_after": None,
                "error_code": None,
                "updated_at": when,
            },
            session=True,
        )
        for _ in range(2):
            self.assert_no_legacy_identity(native_id, username)
            account = self.get_account(expected_session["account_id"])
            if (
                account is None
                or account["platform"] != "TELEGRAM"
                or account["ownership"] != "PARTIZAN"
                or account["native_id"] != native_id
                or account["session_ids"].get(expected_session["role"]) != expected_session["id"]
            ):
                raise PoolError("identity_conflict")
            updated_account = {
                **account,
                "username": username,
                "status": "AUTHORIZED" if username else "NEEDS_SETUP",
                "revision": account["revision"] + 1,
                "updated_at": when,
            }
            if self._store.replace_snapshots(
                [
                    (ACCOUNT_NAMESPACE, account["id"], account, updated_account),
                    (SESSION_NAMESPACE, expected_session["id"], expected_session, updated),
                ]
            ):
                return deepcopy(updated)
            # Another role may have checked this same account concurrently.
            # Retry metadata CAS only, never another provider read.
            if self.get_session(expected_session["id"]) != expected_session:
                break
        raise PoolError("stale_revision")
