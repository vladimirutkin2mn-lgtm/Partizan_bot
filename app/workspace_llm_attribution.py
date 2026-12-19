"""Only explicitly selected, real workspace work may enter the LLM cost pilot."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

from app.config import get_settings
from app.runtime_store import RuntimeStateStore

_scheduled_workspace_work: ContextVar[bool] = ContextVar(
    "scheduled_workspace_llm_work", default=False
)


def is_scheduled_workspace_work() -> bool:
    """Only a recurring worker may consume an automatic pool assignment."""
    return _scheduled_workspace_work.get()


@contextmanager
def scheduled_workspace_llm_work(enabled: bool) -> Iterator[None]:
    """Opt in at the recurring worker, never at the shared services/one-shot CLI."""
    token = _scheduled_workspace_work.set(enabled)
    try:
        yield
    finally:
        _scheduled_workspace_work.reset(token)


@contextmanager
def scheduled_workspace_llm_cost_context(
    store: RuntimeStateStore, product_id: UUID
) -> Iterator[None]:
    """Bind a scheduled product to a project only if the pilot uniquely owns it."""
    if not _scheduled_workspace_work.get():
        yield
        return

    from app.openai_usage import workspace_llm_cost_context

    project_id = None
    try:
        settings = get_settings()
        if settings.workspace_llm_cost_project_id and settings.workspace_llm_cost_operator_account_id:
            configured = str(settings.workspace_llm_cost_project_id)
            project = store.get("customer_acquisition_projects", configured)
            if _matches_product(project, product_id):
                matches = [
                    row for row in store.list_namespace("customer_acquisition_projects")
                    if _matches_product(row, product_id)
                ]
                if len(matches) == 1 and str(matches[0].get("id")) == configured:
                    project_id = settings.workspace_llm_cost_project_id
    except Exception:
        # Attribution is optional and must never interrupt the scheduled work.
        project_id = None

    with workspace_llm_cost_context(project_id, product_id):
        yield


def _matches_product(project: dict | None, product_id: UUID) -> bool:
    return bool(
        project
        and not project.get("deleted_at")
        and str(project.get("product_id")) == str(product_id)
    )
