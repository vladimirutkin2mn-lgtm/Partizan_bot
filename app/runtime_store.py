from functools import lru_cache
from threading import Lock
from typing import Protocol

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import get_settings
from app.db import get_sync_session_factory
from app.runtime_models import RuntimeSnapshot

SnapshotRow = tuple[str, str, dict]
SnapshotChange = tuple[str, str, dict, dict]

class RuntimeStateStore(Protocol):
    ephemeral: bool

    def get(self, namespace: str, entity_key: str) -> dict | None: ...

    def put(self, namespace: str, entity_key: str, payload: dict) -> None: ...

    def put_if_absent(self, namespace: str, entity_key: str, payload: dict) -> bool: ...

    def insert_snapshots(self, rows: list[SnapshotRow]) -> bool:
        """Insert the whole set of new keys or leave the store unchanged on conflict."""
        ...

    def compare_and_swap(
        self, namespace: str, entity_key: str, expected: dict, replacement: dict
    ) -> bool: ...

    def replace_snapshots(self, changes: list[SnapshotChange]) -> bool:
        """Replace existing rows together only when every expected value still matches."""
        ...

    def delete(self, namespace: str, entity_key: str) -> None: ...

    def clear_namespace(self, namespace: str) -> None: ...

    def list_namespace(self, namespace: str, *, match: dict[str, object] | None = None) -> list[dict]: ...


class MemoryRuntimeStateStore:
    ephemeral = True

    def __init__(self) -> None:
        self._payloads: dict[tuple[str, str], dict] = {}
        self._reservation_lock = Lock()

    def get(self, namespace: str, entity_key: str) -> dict | None:
        payload = self._payloads.get((namespace, entity_key))
        return dict(payload) if payload is not None else None

    def put(self, namespace: str, entity_key: str, payload: dict) -> None:
        self._payloads[(namespace, entity_key)] = dict(payload)

    def put_if_absent(self, namespace: str, entity_key: str, payload: dict) -> bool:
        key = (namespace, entity_key)
        with self._reservation_lock:
            if key in self._payloads:
                return False
            self._payloads[key] = dict(payload)
            return True

    def insert_snapshots(self, rows: list[SnapshotRow]) -> bool:
        values = {(ns, key): dict(payload) for ns, key, payload in rows}
        with self._reservation_lock:
            if len(values) != len(rows) or any(key in self._payloads for key in values):
                return False
            self._payloads.update(values)
        return True

    def compare_and_swap(
        self, namespace: str, entity_key: str, expected: dict, replacement: dict
    ) -> bool:
        key = (namespace, entity_key)
        with self._reservation_lock:
            if self._payloads.get(key) != expected:
                return False
            self._payloads[key] = dict(replacement)
            return True

    def replace_snapshots(self, changes: list[SnapshotChange]) -> bool:
        with self._reservation_lock:
            if any(self._payloads.get((ns, key)) != old for ns, key, old, _ in changes):
                return False
            for ns, key, _, new in changes:
                self._payloads[(ns, key)] = dict(new)
            return True

    def delete(self, namespace: str, entity_key: str) -> None:
        self._payloads.pop((namespace, entity_key), None)

    def clear_namespace(self, namespace: str) -> None:
        keys = [key for key in self._payloads if key[0] == namespace]
        for key in keys:
            self._payloads.pop(key, None)

    def list_namespace(self, namespace: str, *, match: dict[str, object] | None = None) -> list[dict]:
        rows = [
            (entity_key, payload)
            for (row_namespace, entity_key), payload in self._payloads.items()
            if row_namespace == namespace and all(payload.get(k) == v for k, v in (match or {}).items())
        ]
        rows.sort(key=lambda item: item[0])
        return [dict(payload) for _, payload in rows]


class DatabaseRuntimeStateStore:
    ephemeral = False

    def get(self, namespace: str, entity_key: str) -> dict | None:
        session_factory = get_sync_session_factory()
        with session_factory() as session:
            row = session.get(
                RuntimeSnapshot,
                {"namespace": namespace, "entity_key": entity_key},
            )
            return dict(row.payload) if row is not None else None

    def put(self, namespace: str, entity_key: str, payload: dict) -> None:
        session_factory = get_sync_session_factory()
        with session_factory.begin() as session:
            row = session.get(
                RuntimeSnapshot,
                {"namespace": namespace, "entity_key": entity_key},
            )
            if row is None:
                session.add(
                    RuntimeSnapshot(
                        namespace=namespace,
                        entity_key=entity_key,
                        payload=payload,
                    )
                )
            else:
                row.payload = payload

    def put_if_absent(self, namespace: str, entity_key: str, payload: dict) -> bool:
        session_factory = get_sync_session_factory()
        statement = (
            pg_insert(RuntimeSnapshot)
            .values(namespace=namespace, entity_key=entity_key, payload=payload)
            .on_conflict_do_nothing(index_elements=["namespace", "entity_key"])
            .returning(RuntimeSnapshot.entity_key)
        )
        with session_factory.begin() as session:
            inserted_key = session.execute(statement).scalar_one_or_none()
            return inserted_key is not None

    def insert_snapshots(self, rows: list[SnapshotRow]) -> bool:
        if not rows:
            return True
        statement = (
            pg_insert(RuntimeSnapshot)
            .values([{"namespace": ns, "entity_key": key, "payload": payload} for ns, key, payload in rows])
            .on_conflict_do_nothing(index_elements=["namespace", "entity_key"])
            .returning(RuntimeSnapshot.entity_key)
        )
        with get_sync_session_factory().begin() as session:
            if len(session.scalars(statement).all()) != len(rows):
                session.rollback()
                return False
        return True

    def compare_and_swap(
        self, namespace: str, entity_key: str, expected: dict, replacement: dict
    ) -> bool:
        # PostgreSQL atomic conditional UPDATE, not read/modify/write.
        statement = (
            update(RuntimeSnapshot)
            .where(
                RuntimeSnapshot.namespace == namespace,
                RuntimeSnapshot.entity_key == entity_key,
                RuntimeSnapshot.payload == expected,
            )
            .values(payload=replacement)
        )
        with get_sync_session_factory().begin() as session:
            result = session.execute(statement)
            return result.rowcount == 1

    def replace_snapshots(self, changes: list[SnapshotChange]) -> bool:
        with get_sync_session_factory().begin() as session:
            for ns, key, old, new in sorted(changes, key=lambda row: row[:2]):
                result = session.execute(
                    update(RuntimeSnapshot).where(
                        RuntimeSnapshot.namespace == ns, RuntimeSnapshot.entity_key == key,
                        RuntimeSnapshot.payload == old,
                    ).values(payload=new)
                )
                if result.rowcount != 1:
                    session.rollback()
                    return False
        return True

    def delete(self, namespace: str, entity_key: str) -> None:
        session_factory = get_sync_session_factory()
        with session_factory.begin() as session:
            row = session.get(
                RuntimeSnapshot,
                {"namespace": namespace, "entity_key": entity_key},
            )
            if row is not None:
                session.delete(row)

    def clear_namespace(self, namespace: str) -> None:
        session_factory = get_sync_session_factory()
        with session_factory.begin() as session:
            session.execute(
                delete(RuntimeSnapshot).where(RuntimeSnapshot.namespace == namespace)
            )

    def list_namespace(self, namespace: str, *, match: dict[str, object] | None = None) -> list[dict]:
        session_factory = get_sync_session_factory()
        with session_factory() as session:
            query = select(RuntimeSnapshot).where(RuntimeSnapshot.namespace == namespace)
            if match:
                query = query.where(RuntimeSnapshot.payload.contains(match))
            rows = session.scalars(query.order_by(RuntimeSnapshot.entity_key)).all()
            return [dict(row.payload) for row in rows]


@lru_cache
def get_runtime_store() -> RuntimeStateStore:
    mode = get_settings().runtime_storage.strip().lower()
    if mode == "memory":
        return MemoryRuntimeStateStore()
    if mode == "database":
        return DatabaseRuntimeStateStore()
    raise ValueError("RUNTIME_STORAGE must be either 'memory' or 'database'")
