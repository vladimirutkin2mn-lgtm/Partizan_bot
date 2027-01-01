import json
from functools import lru_cache
from threading import Lock
from typing import Protocol

from sqlalchemy import delete, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import get_settings
from app.db import get_sync_session_factory
from app.runtime_models import RuntimeSnapshot

SnapshotRow = tuple[str, str, dict]
SnapshotChange = tuple[str, str, dict | None, dict | None]

SnapshotGuards = dict[tuple[str, str], dict | None]


def _replacement_guards(
    changes: list[SnapshotChange], expected: SnapshotGuards | None,
) -> SnapshotGuards | None:
    guards = dict(expected or {})
    targets = set()
    for ns, key, old, new in changes:
        target = (ns, key)
        if old is None and new is None:
            raise ValueError("An insert requires a snapshot payload")
        if target in targets or (
            target in guards and not _same_snapshot(guards[target], old)
        ):
            return None
        targets.add(target)
        guards[target] = old
    return guards


def _same_snapshot(left: dict | None, right: dict | None) -> bool:
    # Python treats True == 1, unlike PostgreSQL JSONB.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


class RuntimeStateStore(Protocol):
    ephemeral: bool

    def get(self, namespace: str, entity_key: str) -> dict | None: ...

    def get_many(self, namespace: str, keys: list[str]) -> dict[str, dict]: ...

    def put(self, namespace: str, entity_key: str, payload: dict) -> None: ...

    def put_if_absent(self, namespace: str, entity_key: str, payload: dict) -> bool: ...

    def insert_snapshots(
        self, rows: list[SnapshotRow], *, expected: SnapshotGuards | None = None,
    ) -> bool:
        """Insert all new keys only if every supplied guard still matches. None means absent."""
        ...

    def compare_and_swap(
        self, namespace: str, entity_key: str, expected: dict, replacement: dict
    ) -> bool: ...

    def replace_snapshots(
        self, changes: list[SnapshotChange], *, expected: SnapshotGuards | None = None,
    ) -> bool:
        """Apply changes together if their old values and optional read-only guards match."""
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

    def get_many(self, namespace: str, keys: list[str]) -> dict[str, dict]:
        return {
            key: dict(row) for key in keys
            if (row := self._payloads.get((namespace, key))) is not None
        }

    def put(self, namespace: str, entity_key: str, payload: dict) -> None:
        with self._reservation_lock:
            self._payloads[(namespace, entity_key)] = dict(payload)

    def put_if_absent(self, namespace: str, entity_key: str, payload: dict) -> bool:
        key = (namespace, entity_key)
        with self._reservation_lock:
            if key in self._payloads:
                return False
            self._payloads[key] = dict(payload)
            return True

    def insert_snapshots(
        self, rows: list[SnapshotRow], *, expected: SnapshotGuards | None = None,
    ) -> bool:
        values = {(ns, key): dict(payload) for ns, key, payload in rows}
        with self._reservation_lock:
            if any(self._payloads.get(key) != old for key, old in (expected or {}).items()):
                return False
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

    def replace_snapshots(
        self, changes: list[SnapshotChange], *, expected: SnapshotGuards | None = None,
    ) -> bool:
        with self._reservation_lock:
            if expected is None:
                if any(self._payloads.get((ns, key)) != old for ns, key, old, _ in changes):
                    return False
            else:
                guards = _replacement_guards(changes, expected)
                if guards is None or any(
                    not _same_snapshot(self._payloads.get(key), old) for key, old in guards.items()
                ):
                    return False
            for ns, key, _, new in changes:
                if new is None:
                    self._payloads.pop((ns, key), None)
                else:
                    self._payloads[(ns, key)] = dict(new)
            return True

    def delete(self, namespace: str, entity_key: str) -> None:
        with self._reservation_lock:
            self._payloads.pop((namespace, entity_key), None)

    def clear_namespace(self, namespace: str) -> None:
        with self._reservation_lock:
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

    def get_many(self, namespace: str, keys: list[str]) -> dict[str, dict]:
        """Read only the requested keys. Limit the number of bound parameters per query."""
        result = {}
        if not keys:
            return result
        session_factory = get_sync_session_factory()
        with session_factory() as session:
            for offset in range(0, len(keys), 500):
                query = select(RuntimeSnapshot.entity_key, RuntimeSnapshot.payload).where(
                    RuntimeSnapshot.namespace == namespace,
                    RuntimeSnapshot.entity_key.in_(keys[offset : offset + 500]),
                )
                result.update((key, dict(payload)) for key, payload in session.execute(query))
        return result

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

    def insert_snapshots(
        self, rows: list[SnapshotRow], *, expected: SnapshotGuards | None = None,
    ) -> bool:
        if not rows and not expected:
            return True
        # FOR UPDATE cannot lock a missing row. Reserve absent keys through the same
        # unique index as ordinary writers and remove reservations before commit.
        targets = {(ns, key) for ns, key, _ in rows}
        absent = sorted(key for key, old in (expected or {}).items() if old is None and key not in targets)
        values = [{"namespace": ns, "entity_key": key, "payload": payload} for ns, key, payload in rows]
        values.extend({"namespace": ns, "entity_key": key, "payload": {}} for ns, key in absent)
        keys = (RuntimeSnapshot.namespace, RuntimeSnapshot.entity_key)
        with get_sync_session_factory().begin() as session:
            if expected:
                check = (
                    select(*keys, RuntimeSnapshot.payload).where(tuple_(*keys).in_(list(expected)))
                    .order_by(*keys).with_for_update()
                )
                current = {(ns, key): value for ns, key, value in session.execute(check)}
                if any(current.get(key) != old for key, old in expected.items()):
                    return False
            if values:
                statement = (
                    pg_insert(RuntimeSnapshot).values(values)
                    .on_conflict_do_nothing(index_elements=["namespace", "entity_key"])
                    .returning(RuntimeSnapshot.entity_key)
                )
                if len(session.scalars(statement).all()) != len(values):
                    session.rollback()
                    return False
            if absent:
                session.execute(delete(RuntimeSnapshot).where(tuple_(*keys).in_(absent)))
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

    def replace_snapshots(
        self, changes: list[SnapshotChange], *, expected: SnapshotGuards | None = None,
    ) -> bool:
        if expected is None:
            ordered = [(*row, False) for row in sorted(changes, key=lambda row: row[:2])]
        else:
            guards = _replacement_guards(changes, expected)
            if guards is None:
                return False
            replacements = {(ns, key): new for ns, key, _, new in changes}
            ordered = [
                (ns, key, old, replacements.get((ns, key)), (ns, key) not in replacements)
                for (ns, key), old in sorted(guards.items())
            ]
        absent = []
        keys = (RuntimeSnapshot.namespace, RuntimeSnapshot.entity_key)
        with get_sync_session_factory().begin() as session:
            if expected is not None:
                # A reviewed operation must not wait indefinitely on a writer.
                # An interrupted transaction rolls back; callers read the receipt.
                session.execute(text("SET LOCAL lock_timeout = '2s'"))
                session.execute(text("SET LOCAL statement_timeout = '5s'"))
            # Lock guards and apply writes in the same stable key order. An
            # absent read-only guard must reserve its unique key until commit,
            # just as insert_snapshots does; SELECT FOR UPDATE alone is insufficient.
            for ns, key, old, new, guard_only in ordered:
                if guard_only:
                    if old is None:
                        new = {}
                        absent.append((ns, key))
                    else:
                        stmt = select(RuntimeSnapshot.entity_key).where(
                            RuntimeSnapshot.namespace == ns, RuntimeSnapshot.entity_key == key,
                            RuntimeSnapshot.payload == old,
                        ).with_for_update()
                        if session.execute(stmt).scalar_one_or_none() is None:
                            session.rollback()
                            return False
                        continue
                if old is None:
                    if new is None:
                        raise ValueError("An insert requires a snapshot payload")
                    stmt = (
                        pg_insert(RuntimeSnapshot).values(namespace=ns, entity_key=key, payload=new)
                        .on_conflict_do_nothing(index_elements=["namespace", "entity_key"])
                        .returning(RuntimeSnapshot.entity_key)
                    )
                else:
                    stmt = delete(RuntimeSnapshot) if new is None else update(RuntimeSnapshot)
                    if new is not None:
                        stmt = stmt.values(payload=new)
                    stmt = stmt.where(
                        RuntimeSnapshot.namespace == ns, RuntimeSnapshot.entity_key == key,
                        RuntimeSnapshot.payload == old,
                    ).returning(RuntimeSnapshot.entity_key)
                if session.execute(stmt).scalar_one_or_none() is None:
                    session.rollback()
                    return False
            if absent:
                session.execute(delete(RuntimeSnapshot).where(tuple_(*keys).in_(absent)))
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
