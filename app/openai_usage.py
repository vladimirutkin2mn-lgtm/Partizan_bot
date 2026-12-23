import json
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from app.config import get_settings
from app.logging import JsonFormatter

_logger = logging.getLogger(__name__)
# Workers and CLIs never call configure_logging(), so their root logger drops INFO.
# Usage lines are the only per-task spend record, so this logger always writes its own.
_handler = logging.StreamHandler()
_handler.setFormatter(JsonFormatter())
_logger.addHandler(_handler)
_logger.setLevel(logging.INFO)
_logger.propagate = False

_task: ContextVar[str] = ContextVar("openai_usage_task", default="unknown")
_preview: ContextVar[bool] = ContextVar("openai_usage_preview", default=False)
_product_id: ContextVar[str | None] = ContextVar("openai_usage_product_id", default=None)
_run_id: ContextVar[str | None] = ContextVar("openai_usage_run_id", default=None)
_step_id: ContextVar[str | None] = ContextVar("openai_usage_step_id", default=None)
_query_id: ContextVar[str | None] = ContextVar("openai_usage_query_id", default=None)
_collector: ContextVar[list[dict] | None] = ContextVar("openai_usage_collector", default=None)
_audience_capture: ContextVar[Callable[[Any, dict, Any], None] | None] = ContextVar(
    "openai_audience_capture", default=None,
)
_workspace_cost_scope: ContextVar[tuple[UUID, str] | None] = ContextVar(
    "openai_workspace_cost_scope", default=None,
)


@contextmanager
def workspace_llm_cost_context(
    project_id: UUID | str | None, product_id: UUID | str,
) -> Iterator[None]:
    """Opt in at a verified production workflow boundary, independently of logging."""
    scope = None
    settings = get_settings()
    pilot = settings.workspace_llm_cost_project_id
    owner = settings.workspace_llm_cost_operator_account_id
    if pilot is not None and owner is not None and str(project_id) == str(pilot):
        try:
            from app.runtime_store import get_runtime_store

            project = get_runtime_store().get("customer_acquisition_projects", str(pilot)) or {}
            if (
                not project.get("deleted_at")
                and str(project.get("product_id")) == str(product_id)
                and str(project.get("customer_account_id")) == str(owner)
            ):
                scope = (pilot, str(product_id))
        except Exception as exc:
            _logger.warning("Workspace LLM scope unavailable (%s)", type(exc).__name__)
    token = _workspace_cost_scope.set(scope)
    try:
        yield
    finally:
        _workspace_cost_scope.reset(token)


def _usage_field(value: Any, field: str) -> Any:
    # Older SDKs leave newer nested usage fields as dictionaries.
    return value.get(field) if isinstance(value, Mapping) else getattr(value, field, None)


def _pricing_payload(response: Any, payload: dict, input_details: Any) -> dict:
    cache_write_details = _usage_field(input_details, "cache_write_tokens_details")
    return {
        **payload,
        "response_model": getattr(response, "model", None),
        "service_tier": getattr(response, "service_tier", None),
        "provider_created_at": getattr(response, "created_at", None),
        "cache_write_tokens": _usage_field(input_details, "cache_write_tokens"),
        "cache_write_30m_tokens": _usage_field(cache_write_details, "ttl_30m_tokens"),
        "cache_write_12h_tokens": _usage_field(cache_write_details, "ttl_12h_tokens"),
        # This pilot prices text and hosted web search. Other hosted tool
        # charges cannot safely be folded into the token subtotal.
        "unsupported_usage": any(
            getattr(item, "type", None) in {
                "file_search_call", "image_generation_call",
                "code_interpreter_call", "computer_call",
            }
            for item in getattr(response, "output", None) or []
        ),
    }


def _record_workspace_response(response: Any, payload: dict, input_details: Any) -> None:
    scope = _workspace_cost_scope.get()
    if scope is None:
        return
    project_id, product_id = scope
    if payload.get("product_id") not in (None, product_id):
        return
    try:
        from app.workspace_llm_costs import record_openai_response

        record_openai_response(
            project_id,
            _pricing_payload(response, payload, input_details),
            settings=get_settings(),
        )
    except Exception as exc:
        _logger.warning("Workspace LLM usage was not saved (%s)", type(exc).__name__)


@contextmanager
def capture_audience_usage(task: str, product_id: UUID | str) -> Iterator[list[dict]]:
    """Observe one task within a product without changing its own usage context or ledger."""
    rows: list[dict] = []
    seen: set[str] = set()
    active = True

    def collect(response: Any, payload: dict, input_details: Any) -> None:
        if not active or payload["task"] != task or payload["product_id"] != str(product_id):
            return
        from app.workspace_llm_costs import _count, _label, price_openai_response

        response_id = _label(payload["response_id"])
        if response_id is None or response_id in seen:
            return
        observed = _pricing_payload(response, payload, input_details)
        if getattr(response, "output", None) is None:
            observed["web_search_calls"] = None
        priced = price_openai_response(observed, settings=get_settings())
        rows.append({
            "model": priced["model"],
            "reasoning_effort": _label(payload["reasoning_effort"]),
            "input_tokens": priced["input_tokens"],
            "cached_input_tokens": priced["cached_input_tokens"],
            "output_tokens": priced["output_tokens"],
            "reasoning_tokens": _count(payload["reasoning_tokens"]),
            "duration_ms": _count(payload["duration_ms"]),
            "web_search_calls": priced["web_search_calls"],
            "estimated_cost_usd": priced["estimated_cost_usd"],
            "pricing_version": priced["tariff_version"],
        })
        seen.add(response_id)

    token = _audience_capture.set(collect)
    try:
        yield rows
    finally:
        active = False  # A child task may still hold a copy of this context.
        _audience_capture.reset(token)


@contextmanager
def openai_usage_context(
    task: str,
    product_id: UUID | str | None = None,
    *,
    run_id: str | None = None,
    collector: list[dict] | None = None,
    preview: bool = False,
) -> Iterator[None]:
    """Label OpenAI calls with task/product and optional diagnostic-run context."""
    task_token = _task.set(task)
    preview_token = _preview.set(preview)
    product_token = _product_id.set(str(product_id) if product_id is not None else None)
    run_token = _run_id.set(run_id)
    collector_token = _collector.set(collector)
    try:
        yield
    finally:
        _collector.reset(collector_token)
        _run_id.reset(run_token)
        _product_id.reset(product_token)
        _preview.reset(preview_token)
        _task.reset(task_token)


@contextmanager
def capture_openai_usage_rows(
    rows: list[dict], *, task: str, product_id: UUID | str | None = None
) -> Iterator[None]:
    """Capture a paid subcall without dropping the parent run and usage trace.

    The outer collector must still receive the same provider response once.
    The existing run/step/query contextvars remain unchanged.
    """
    parent = _collector.get()

    class _ForwardingCollector(list):
        def append(self, payload: dict) -> None:
            rows.append(dict(payload))
            if parent is not None:
                parent.append(dict(payload))

    token = _collector.set(_ForwardingCollector())
    task_token = _task.set(task)
    product_token = _product_id.set(
        str(product_id) if product_id is not None else _product_id.get()
    )
    try:
        yield
    finally:
        _product_id.reset(product_token)
        _task.reset(task_token)
        _collector.reset(token)


@contextmanager
def openai_usage_step_context(
    *,
    step_id: str | None = None,
    query_id: str | None = None,
) -> Iterator[None]:
    """Attach one provider call to a run step/query without replacing task context."""
    step_token = _step_id.set(step_id)
    query_token = _query_id.set(query_id)
    try:
        yield
    finally:
        _query_id.reset(query_token)
        _step_id.reset(step_token)


def _task_map(raw: str) -> dict[str, str]:
    pairs = (item.split("=", 1) for item in raw.split(",") if "=" in item)
    return {task.strip(): value.strip() for task, value in pairs if task.strip() and value.strip()}


def openai_task_options(default_model: str, *, task: str | None = None) -> dict[str, Any]:
    """Resolve the selected model and effort for one task without changing process settings."""
    settings = get_settings()
    task = task if task is not None else _task.get()
    options: dict[str, Any] = {
        "model": _task_map(settings.openai_task_models).get(task, default_model),
    }
    effort = _task_map(settings.openai_task_reasoning_effort).get(task)
    # The initial ranking runs on the customer's critical path. Keep the configured model,
    # the original usage category, and any explicitly lower effort.
    if (
        task == "icp_generation" and _preview.get()
        and options["model"] in {"gpt-6.1-sol", "gpt-5.6-luna", "gpt-6-luna"}
        and effort in {None, "medium", "high", "xhigh", "max"}
    ):
        effort = "low"
    if effort:
        options["reasoning"] = {"effort": effort}
    return options


def log_openai_usage(
    response: Any,
    *,
    options: dict[str, Any],
    duration_seconds: float,
) -> None:
    """Write one JSON line with the call's token usage and collect it when requested."""
    response_id = None
    try:
        response_id = getattr(response, "id", None)
        usage = getattr(response, "usage", None)
        input_details = getattr(usage, "input_tokens_details", None)
        output_details = getattr(usage, "output_tokens_details", None)
        payload = {
            "event": "openai_usage",
            "task": _task.get(),
            "model": options["model"],
            "reasoning_effort": options.get("reasoning", {}).get("effort"),
            "product_id": _product_id.get(),
            "response_id": response_id,
            "input_tokens": getattr(usage, "input_tokens", None),
            "cached_input_tokens": getattr(input_details, "cached_tokens", None),
            "output_tokens": getattr(usage, "output_tokens", None),
            "reasoning_tokens": getattr(output_details, "reasoning_tokens", None),
            "web_search_calls": sum(
                1
                for item in getattr(response, "output", None) or []
                if getattr(item, "type", None) == "web_search_call"
            ),
            "duration_ms": round(duration_seconds * 1000),
        }
        correlations = {
            "run_id": _run_id.get(),
            "step_id": _step_id.get(),
            "query_id": _query_id.get(),
        }
        payload.update({key: value for key, value in correlations.items() if value is not None})
        collector = _collector.get()
        if collector is not None:
            collector.append(dict(payload))
        _logger.info(json.dumps(payload))
        _record_workspace_response(response, payload, input_details)
        capture = _audience_capture.get()
        if capture is not None:
            try:
                capture(response, payload, input_details)
            except Exception as exc:
                _logger.warning("Audience usage unavailable (%s)", type(exc).__name__)
    except Exception as exc:
        # JsonFormatter drops tracebacks, so keep the error itself in the message.
        _logger.exception(
            "openai_usage logging failed task=%s response_id=%s error=%r",
            _task.get(),
            response_id,
            exc,
        )


def summarize_openai_usage(rows: list[dict]) -> dict:
    """Aggregate captured provider usage without inventing a pricing model."""

    def _sum(field: str) -> int:
        return sum(int(row.get(field) or 0) for row in rows)

    return {
        "response_count": len(rows),
        "input_tokens": _sum("input_tokens"),
        "cached_input_tokens": _sum("cached_input_tokens"),
        "output_tokens": _sum("output_tokens"),
        "reasoning_tokens": _sum("reasoning_tokens"),
        "web_search_calls": _sum("web_search_calls"),
        "duration_ms": _sum("duration_ms"),
        "estimated_cost_usd": None,
        "estimated_cost_status": "PRICING_NOT_CONFIGURED",
        "actual_billed_cost_usd": None,
        "actual_billed_cost_status": "NOT_AVAILABLE_FROM_RESPONSE_USAGE",
    }
