"""Read Telegram writer and discovery configuration without calling any provider."""

import json
import os
import shlex
import subprocess
import sys

PROBE = """
import json
import os
from datetime import UTC, datetime
from app.config import get_settings
from app.openai_usage import openai_task_options
from app.telegram_paid_discovery_budget import _positive_amount
from app.telegram_writer_v18 import PROMPT_VERSION, STANDALONE_PROMPT_VERSION

settings = get_settings()
monthly = _positive_amount(settings.telegram_paid_discovery_monthly_budget_usd)
estimate = _positive_amount(settings.telegram_paid_discovery_query_reservation_usd)
model = openai_task_options(settings.search_model, task="telegram_paid_discovery")["model"]
# The deployment log is public. Report configuration booleans only, without
# opening a client, reading product state or reserving a query.
print(json.dumps({
    "observed_at": datetime.now(UTC).isoformat(),
    "release_sha": os.environ.get("PARTIZAN_RELEASE_SHA", "unknown"),
    "telegram_writer_v18_enabled": settings.telegram_writer_v18_enabled,
    "telegram_catalog_discovery_enabled": settings.telegram_catalog_discovery_enabled,
    "telegram_paid_discovery_configuration": {
        "operator_enabled": settings.telegram_paid_discovery_enabled,
        "project_restricted": bool(getattr(settings, "telegram_paid_discovery_project_id", None)),
        "monthly_budget_positive": monthly is not None,
        "query_reservation_positive": estimate is not None,
        "monthly_budget_fits_one_reservation": (
            monthly is not None and estimate is not None and monthly >= estimate
        ),
        "web_provider_configured": (
            settings.search_provider == "openai"
            and bool((settings.openai_api_key or "").strip())
            and bool(model.strip())
        ),
        "project_eligibility_checked": False,
    },
    "selected_writer": "v18.6" if settings.telegram_writer_v18_enabled else "legacy",
    "message_prompt_version": PROMPT_VERSION,
    "standalone_prompt_version": STANDALONE_PROMPT_VERSION,
    "persisted_voice_writer_enabled": settings.persisted_voice_writer_enabled,
    "probe_llm_calls": 0,
    "probe_telegram_calls": 0,
    "probe_production_writes": 0,
}))
"""


def main() -> None:
    host, path = os.environ["DEPLOY_HOST"], os.environ["DEPLOY_PATH"]
    expected_release = os.environ["PARTIZAN_RELEASE_SHA"]
    reports = []
    for service in ("api", "paid-control-worker", "autonomous-growth-worker"):
        command = (
            f"cd {shlex.quote(path)} && bash tools/compose_shared_host.sh exec -T "
            f"{service} python -B -c {shlex.quote(PROBE)}"
        )
        completed = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", host, command],
            text=True, capture_output=True, timeout=60, check=True,
        )
        report = json.loads(completed.stdout)
        if report["release_sha"] != expected_release:
            raise RuntimeError(f"Writer probe found another release in {service}")
        if service == "autonomous-growth-worker" and not report["telegram_catalog_discovery_enabled"]:
            print("::warning::TGStat disabled. Check TELEGRAM_CATALOG_DISCOVERY_ENABLED.", file=sys.stderr)
        if report["telegram_writer_v18_enabled"] and (
            report["message_prompt_version"] != "telegram_message_v18_6"
            or report["standalone_prompt_version"] != "telegram_standalone_v18_6"
        ):
            raise RuntimeError(f"Writer prompt version mismatch in {service}")
        reports.append({"service": service, **report})
    if len({r["selected_writer"] for r in reports}) != 1:
        raise RuntimeError("API and workers select different Telegram writers")
    print(json.dumps({"telegram_writer_runtime": reports}, indent=2))


if __name__ == "__main__":
    main()
