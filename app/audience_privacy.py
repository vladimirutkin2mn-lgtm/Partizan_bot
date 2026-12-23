"""Keep audience evidence private to the designated operator's own workspaces."""

import re
from uuid import UUID

from app.config import Settings, get_settings
from app.runtime_store import RuntimeStateStore
from app.telegram_production_diagnostics import redact

# Text can come from a public page, a user, or a model. Never render usable
# links, even scheme-less Telegram invitations, in the diagnostic copy.
_LINKS = re.compile(
    r"(?i)(?:\b(?:https?|tg)://|\b(?:[\w-]+\.)?(?:t\.me|telegram\.me|telegram\.dog)/)"
    r"[^\s<>\"'\]\)]+"
)
_PRIVATE = re.compile(
    r"(?i)(?:\b\d{6,12}:[\w-]{24,}|(?<![\w.+-])[\w.+-]+@[\w.-]+\.\w+|"
    r"\b(?:[\w-]*[_-])?(?:password|api[_-]?key|token|secret|session|authorization)"
    r"[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?[^\s,;\"']+)"
)


def redact_audience_data(value):
    """Only applied to typed, allowlisted fields. Do not mutate the source snapshot."""
    if isinstance(value, str):
        return redact(_PRIVATE.sub("[REDACTED]", _LINKS.sub("[URL]", value)))
    if isinstance(value, list):
        return [redact_audience_data(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_audience_data(item) for key, item in value.items()}
    return value


def audience_operator(settings: Settings, account_id: str | UUID) -> bool:
    # The existing operator account is the only principal eligible for this
    # view. The daily billing pilot's project allowlist remains unchanged.
    return (
        settings.workspace_llm_cost_project_id is not None
        and settings.workspace_llm_cost_operator_account_id is not None
        and str(settings.workspace_llm_cost_operator_account_id) == str(account_id)
    )


def audience_capture_enabled(store: RuntimeStateStore, product_id: UUID) -> bool:
    """Do not collect prompts before ownership is known or for shared products."""
    try:
        settings = get_settings()
        owner = settings.workspace_llm_cost_operator_account_id
        if owner is None or not audience_operator(settings, owner):
            return False
        # Imported lazily: the account service also depends on the ICP engine.
        from app.customer_account import CustomerAccountService
        from app.customer_funnel import CUSTOMER_PROJECT_NAMESPACE

        projects = store.list_namespace(CUSTOMER_PROJECT_NAMESPACE, match={"product_id": str(product_id)})
        if len(projects) != 1 or projects[0].get("customer_account_id") != str(owner):
            return False
        project = CustomerAccountService(store).read_owned_project(
            account_id=owner, project_id=UUID(projects[0]["id"]),
        )
        return project.get("product_id") == str(product_id) and not project.get("archived_at")
    except Exception:
        # Optional tracing must never block generation or make a failed check permissive.
        return False
