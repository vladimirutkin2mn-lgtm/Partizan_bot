from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.preview_progress import PreviewAlreadyRunning, preview_run, preview_status
from app.runtime_store import MemoryRuntimeStateStore


def test_exception_releases_only_own_progress():
    store, project, other = MemoryRuntimeStateStore(), uuid4(), uuid4()
    with preview_run(store, other):
        with pytest.raises(ValueError, match="interrupted"):
            with preview_run(store, project) as run:
                run.searching()
                raise ValueError("interrupted")
        assert preview_status(store, project) == {"stage": "IDLE"}
        assert preview_status(store, other)["stage"] == "AUDIENCE"


@pytest.mark.parametrize("broken", [None, "invalid", "2025-01-01T00:00:00"])
def test_abandoned_progress_recovers_without_late_cleanup_deleting_replacement(broken):
    store, project = MemoryRuntimeStateStore(), uuid4()
    abandoned = preview_run(store, project)
    previous = abandoned.__enter__()
    expired = (datetime.now(UTC) - timedelta(minutes=16)).isoformat()
    store.put("customer_preview_progress", str(project), {
        **previous.row, "updated_at": broken or expired, "started_at": broken or expired,
    })
    assert preview_status(store, project) == {"stage": "IDLE"}
    with preview_run(store, project) as current:
        current.searching()
        with pytest.raises(PreviewAlreadyRunning):
            previous.searching()
        abandoned.__exit__(None, None, None)
        assert preview_status(store, project)["stage"] == "SEARCH"
    assert preview_status(store, project) == {"stage": "IDLE"}
