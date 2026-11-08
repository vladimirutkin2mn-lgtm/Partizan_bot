from collections.abc import Iterator
from contextlib import contextmanager
from threading import RLock

from app.database_advisory_lock import postgres_session_advisory_lock
from app.runtime_store import RuntimeStateStore

_memory_lock = RLock()
_LOCK_KEY = 5786936977300718402


@contextmanager
def growth_balance_budget_lock(store: RuntimeStateStore) -> Iterator[None]:
    """Serialize MVP wallet/treasury commitments across processes, without leases.

    Keep provider/network calls outside this lock. One global lock deliberately
    favors correctness over throughput for the bounded MVP.
    """
    if store.ephemeral:
        with _memory_lock:
            yield
        return
    with postgres_session_advisory_lock(_LOCK_KEY) as acquired:
        if not acquired:
            raise ValueError("Growth Balance budget is busy; retry without provider calls")
        yield
