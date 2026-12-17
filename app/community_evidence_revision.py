"""Serialize evidence changes with final synthetic action authorization.

The global revision is deliberately conservative: any catalog mutation invalidates a
concurrent read, including an inserted restriction not present in that read.
"""

from app.runtime_store import RuntimeStateStore, SnapshotChange

EVIDENCE_REVISION = "community_evidence_revision_v1"
_KEY = "global"


def evidence_guard(store: RuntimeStateStore) -> SnapshotChange:
    old = store.get(EVIDENCE_REVISION, _KEY)
    return EVIDENCE_REVISION, _KEY, old, old if old is not None else {"revision": 0}


def mutate_evidence(store: RuntimeStateStore, changes: list[SnapshotChange]) -> bool:
    for _ in range(3):
        ns, key, old, _ = evidence_guard(store)
        next_row = {"revision": (old or {}).get("revision", 0) + 1}
        if store.replace_snapshots([*changes, (ns, key, old, next_row)]):
            return True
        # A conflicting business revision is not retried with new data.
        if any(store.get(n, k) != expected for n, k, expected, _ in changes):
            return False
    return False
