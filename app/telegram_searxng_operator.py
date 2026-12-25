"""Private, read-only review of the pilot's actual SearXNG results, outside Activity."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID

from app import workspace_llm_cost_pilot as pilot
from app.config import get_settings
from app.customer_telegram_activity import timestamp
from app.runtime_store import RuntimeStateStore
from app.telegram_searxng_history import (
    ATTEMPTS,
    WINDOW,
    history_binding,
    scoped_attempts,
    validated_attempt,
)
from app.telegram_searxng_preview import preview

PAGES = "telegram_searxng_operator_pages"
RUN_ID = re.compile("[1-9][0-9]{0,19}")


def _authorized(store, owner):
    """HTTP reads require the configured operator. Server checks use the reviewed pilot binding."""
    settings = get_settings()
    current = pilot.resolve_pilot_owner(store)
    if not current:
        return False
    operator = settings.workspace_llm_cost_operator_account_id
    project = settings.workspace_llm_cost_project_id
    if owner is not None and (current != owner or operator != owner or str(project) != pilot._PROJECT_ID):
        return False
    if operator not in (None, current) or project not in (None, UUID(pilot._PROJECT_ID)):
        return False
    projects = store.list_namespace(
        "customer_acquisition_projects", match={"product_id": pilot._PRODUCT_ID},
    )
    return (
        len(projects) == 1 and projects[0].get("id") == pilot._PROJECT_ID
        and not projects[0].get("archived_at") and projects[0].get("status") not in ("ARCHIVED", "DELETED")
    )


def capture_allowed(store, ctx):
    if ctx.key != pilot._PRODUCT_ID or ctx.project != pilot._PROJECT_ID:
        return False
    try:
        return _authorized(store, None)
    except Exception:
        # Optional evidence must not change the worker's scheduling or eligibility.
        return False


def operator_change(store, ctx, entry, previews, *, started, completed, scheduled, run_id):
    """Include a scoped copy in the same transaction as the final link decisions."""
    if not entry or (not scheduled and not RUN_ID.fullmatch(run_id or "")):
        return None
    current = {**entry, "mode": "scheduled" if scheduled else "manual"}
    if not scheduled:
        current["run_id"] = run_id
    if "rows" in entry and len(previews) == min(100, entry["result_count"]):
        current["previews"] = previews
    previous = store.get(PAGES, ctx.key)
    history = [
        item for item in scoped_attempts(previous, ctx)
        if isinstance(item, dict) and (at := timestamp(item.get("started_at")))
        and completed - WINDOW <= at < started
    ]
    snapshot = {**history_binding(ctx), "attempts": [current, *history[:ATTEMPTS - 1]]}
    return PAGES, ctx.key, previous, snapshot


def _results(raw, evidence):
    # Results and extracted addresses are different: a WEB snippet can contain
    # several Telegram URLs, while a rejected site hit still has its own title.
    previews = raw.get("previews")
    if not isinstance(previews, list) or len(previews) != min(100, evidence["result_count"]):
        return None
    decisions = defaultdict(list)
    for row in evidence["rows"]:
        decisions[row["rank"]].append({k: v for k, v in row.items() if k != "rank"})
    items = []
    for rank, row in enumerate(previews, 1):
        if not isinstance(row, dict) or type(row.get("rank")) is not int or row["rank"] != rank:
            return None
        item = preview({k: row.get(k) for k in ("title", "snippet", "url", "shortened")}, rank)
        items.append({**item, "decisions": decisions[rank]})
    return items


def read_attempts(store: RuntimeStateStore, *, owner: UUID | None = None) -> list[dict]:
    """No requests or writes. Rebuild each report from validated fields in the current scope."""
    from app.telegram_searxng import saved_context

    if not _authorized(store, owner):
        return []
    ctx = saved_context(store, pilot._PRODUCT_ID, pilot._PROJECT_ID)
    if not ctx:
        return []
    now, phrases, reports = datetime.now(UTC), {}, []
    for raw in scoped_attempts(store.get(PAGES, ctx.key), ctx):
        entry = validated_attempt(raw, ctx, now, phrases)
        if not entry or raw.get("mode") not in ("manual", "scheduled"):
            continue
        entry["mode"] = raw["mode"]
        if raw["mode"] == "manual":
            run_id = raw.get("run_id")
            if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
                continue
            entry["run_id"] = run_id
        if "rows" in entry and (results := _results(raw, entry)) is not None:
            entry["results"] = results
        reports.append(entry)
    return reports
