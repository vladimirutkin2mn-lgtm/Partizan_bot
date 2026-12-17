"""Persistence for an explicitly saved, immutable project growth forecast.

The caller must authorize access and recompute the sanitized preview before
saving. Neither a saved forecast nor a revision grants execution permissions.
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

if TYPE_CHECKING:
    from app.runtime_store import RuntimeStateStore

HEAD_NAMESPACE = "growth_plan_heads"
VERSION_NAMESPACE = "growth_plan_versions"
IDEMPOTENCY_NAMESPACE = "growth_plan_idempotency"


class GrowthPlanConflictError(Exception):
    def __init__(self, reason: str, *, current_revision: int | None = None) -> None:
        self.reason = reason
        self.current_revision = current_revision
        super().__init__(reason)


def _canonical_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(payload: dict) -> str:
    """Hash JSON content independent of insertion order, without persisting it."""
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _scope(project_id: UUID | str, product_id: UUID | str) -> str:
    return f"{UUID(str(project_id))}:{UUID(str(product_id))}"


def _version_key(scope: str, revision: int) -> str:
    return f"{scope}:{revision}"


def _idempotency_key(scope: str, key: str) -> str:
    if not isinstance(key, str) or not key.strip() or len(key) > 128:
        raise ValueError("idempotency_key must contain 1–128 characters")
    return f"{scope}:{hashlib.sha256(key.encode('utf-8')).hexdigest()}"


def _validate_hash(request_hash: str) -> None:
    if not isinstance(request_hash, str) or len(request_hash) != 64 or any(
        c not in "0123456789abcdef" for c in request_hash
    ):
        raise ValueError("request_hash must be a lowercase hexadecimal SHA-256 digest")


def _validate_revision(revision: int, *, allow_zero: bool = False) -> None:
    if type(revision) is not int or not (0 if allow_zero else 1) <= revision < 2**63:
        raise ValueError("revision is invalid")


class GrowthPlanVersionStore:
    def __init__(self, store: RuntimeStateStore) -> None:
        self._store = store

    def get_current(self, project_id: UUID | str, product_id: UUID | str) -> dict | None:
        scope = _scope(project_id, product_id)
        head = self._store.get(HEAD_NAMESPACE, scope)
        if head is None:
            return None
        return self._read_history(scope, head["revision"])

    def get_version(self, project_id: UUID | str, product_id: UUID | str, revision: int) -> dict | None:
        _validate_revision(revision)
        version = self._store.get(VERSION_NAMESPACE, _version_key(_scope(project_id, product_id), revision))
        return deepcopy(version)

    def find_idempotent(
        self,
        project_id: UUID | str,
        product_id: UUID | str,
        *,
        idempotency_key: str,
        request_hash: str,
    ) -> dict | None:
        """Resolve an exact retry before a fresh preview computes a different hash.

        The caller must bind request_hash to the complete intent, including the
        expected revision and preview fingerprint, and authorize the scope first.
        """
        _validate_hash(request_hash)
        scope = _scope(project_id, product_id)
        record = self._store.get(IDEMPOTENCY_NAMESPACE, _idempotency_key(scope, idempotency_key))
        if record is None:
            return None
        if record["request_hash"] != request_hash:
            raise GrowthPlanConflictError("idempotency_conflict")
        return self._read_history(scope, record["revision"])

    def save(
        self,
        project_id: UUID | str,
        product_id: UUID | str,
        *,
        expected_revision: int,
        idempotency_key: str,
        request_hash: str,
        payload: dict,
        now: datetime | None = None,
    ) -> dict:
        """Save a new plan as one atomic head update and two immutable inserts.

        Existing versions and idempotency receipts are never replaced. The
        runtime store's replace_snapshots transaction prevents lost updates
        between separate workers and avoids partly saved revisions.
        """
        _validate_hash(request_hash)
        _validate_revision(expected_revision, allow_zero=True)
        scope = _scope(project_id, product_id)
        idem_key = _idempotency_key(scope, idempotency_key)

        def replay() -> dict | None:
            return self.find_idempotent(
                project_id, product_id, idempotency_key=idempotency_key, request_hash=request_hash
            )

        existing = replay()
        if existing is not None:
            return existing

        head = self._store.get(HEAD_NAMESPACE, scope)
        current_revision = head["revision"] if head is not None else 0
        if current_revision != expected_revision:
            # Another process may have committed this exact retry between the
            # idempotency read and the head read.
            existing = replay()
            if existing is not None:
                return existing
            raise GrowthPlanConflictError("revision_conflict", current_revision=current_revision)

        revision = expected_revision + 1
        _validate_revision(revision)
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        now = datetime.now(UTC) if now is None else now
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("created_at must have a timezone")

        # Normalize tuples etc. to JSON values and break nested mutable aliases.
        # The in-memory store copies only the top-level mapping.
        project, product = scope.split(":")
        version = {
            "id": str(uuid4()),
            "project_id": project,
            "product_id": product,
            "revision": revision,
            "created_at": now.astimezone(UTC).isoformat(),
            "payload": json.loads(_canonical_json(payload)),
        }
        replacement = {"project_id": project, "product_id": product, "revision": revision}
        receipt = {**replacement, "request_hash": request_hash}
        if self._store.replace_snapshots([
            (VERSION_NAMESPACE, _version_key(scope, revision), None, version),
            (IDEMPOTENCY_NAMESPACE, idem_key, None, receipt),
            (HEAD_NAMESPACE, scope, head, replacement),
        ]):
            return deepcopy(version)

        existing = replay()
        if existing is not None:
            return existing

        latest = self._store.get(HEAD_NAMESPACE, scope)
        raise GrowthPlanConflictError(
            "revision_conflict", current_revision=latest["revision"] if latest else 0
        )

    def _read_history(self, scope: str, revision: int) -> dict:
        version = self._store.get(VERSION_NAMESPACE, _version_key(scope, revision))
        if version is None:
            raise RuntimeError("Growth plan history is inconsistent")
        return deepcopy(version)
