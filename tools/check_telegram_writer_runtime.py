"""Read writer configuration from deployed containers; never generate or publish."""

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
from app.telegram_writer_v18 import PROMPT_VERSION, STANDALONE_PROMPT_VERSION

settings = get_settings()
print(json.dumps({
    "observed_at": datetime.now(UTC).isoformat(),
    "release_sha": os.environ.get("PARTIZAN_RELEASE_SHA", "unknown"),
    "telegram_writer_v18_enabled": settings.telegram_writer_v18_enabled,
    "telegram_catalog_discovery_enabled": settings.telegram_catalog_discovery_enabled,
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
