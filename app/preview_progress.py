"""One short-lived progress row per project, independent of customer and product snapshots."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.runtime_store import RuntimeStateStore

_NAMESPACE = "customer_preview_progress"
# Recover after process death. Normal completion, errors and cancellation release immediately.
_STAGE_LIMIT = timedelta(minutes=15)


class PreviewAlreadyRunning(RuntimeError):
    def __init__(self) -> None:
        super().__init__("PREVIEW_ALREADY_RUNNING")


def _active(row: dict | None) -> bool:
    if not row or row.get("stage") not in ("AUDIENCE", "SEARCH"):
        return False
    try:
        started = datetime.fromisoformat(row["started_at"])
        updated = datetime.fromisoformat(row["updated_at"])
        if started > updated or not started.tzinfo:
            return False
        age = datetime.now(UTC) - updated
        return timedelta(seconds=-30) <= age < _STAGE_LIMIT
    except (KeyError, ValueError, TypeError):
        return False


def preview_status(store: RuntimeStateStore, project_id: UUID) -> dict:
    row = store.get(_NAMESPACE, str(project_id))
    if row and _active(row):
        return {"stage": row["stage"], "started_at": row["started_at"]}
    return {"stage": "IDLE"}


class PreviewRun:
    def __init__(self, store: RuntimeStateStore, project_id: UUID):
        self.store = store
        self.key = str(project_id)
        now = datetime.now(UTC).isoformat()
        self.row = {"id": str(uuid4()), "started_at": now, "updated_at": now, "stage": "AUDIENCE"}

    def searching(self) -> None:
        updated = {**self.row, "stage": "SEARCH", "updated_at": datetime.now(UTC).isoformat()}
        if not self.store.compare_and_swap(_NAMESPACE, self.key, self.row, updated):
            raise PreviewAlreadyRunning()
        self.row = updated


@contextmanager
def preview_run(store: RuntimeStateStore, project_id: UUID) -> Iterator[PreviewRun]:
    # Do not pin another database connection while waiting on remote calls.
    run = PreviewRun(store, project_id)
    old = store.get(_NAMESPACE, run.key)
    if _active(old) or not store.replace_snapshots([(_NAMESPACE, run.key, old, run.row)]):
        raise PreviewAlreadyRunning()
    try:
        yield run
    finally:
        # A delayed request can never remove a replacement run.
        store.replace_snapshots([(_NAMESPACE, run.key, run.row, None)])
