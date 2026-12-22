"""Read writer and API story settings from deployed containers without provider calls."""

import json
import os
import shlex
import subprocess

PROBE = """
import json
import os
import sys
from datetime import UTC, datetime
from app.config import get_settings
from app.telegram_writer_v18 import PROMPT_VERSION, STANDALONE_PROMPT_VERSION

settings = get_settings()
report = {
    "observed_at": datetime.now(UTC).isoformat(),
    "release_sha": os.environ.get("PARTIZAN_RELEASE_SHA", "unknown"),
    "telegram_writer_v18_enabled": settings.telegram_writer_v18_enabled,
    "selected_writer": "v18.6" if settings.telegram_writer_v18_enabled else "legacy",
    "message_prompt_version": PROMPT_VERSION,
    "standalone_prompt_version": STANDALONE_PROMPT_VERSION,
    "persisted_voice_writer_enabled": settings.persisted_voice_writer_enabled,
    "probe_llm_calls": 0,
    "probe_telegram_calls": 0,
    "probe_production_writes": 0,
}
if sys.argv[1] == "api":
    try:
        from app.telegram_story_image import configuration_report
        report["telegram_story_images"] = configuration_report()
    except Exception:
        # Optional diagnostics must never leak an exception or stop a writer rollout.
        report["telegram_story_images"] = {"configuration": "PROBE_UNAVAILABLE"}
print(json.dumps(report))
"""


def main() -> None:
    host, path = os.environ["DEPLOY_HOST"], os.environ["DEPLOY_PATH"]
    expected_release = os.environ["PARTIZAN_RELEASE_SHA"]
    reports = []
    for service in ("api", "paid-control-worker", "autonomous-growth-worker"):
        command = (
            f"cd {shlex.quote(path)} && bash tools/compose_shared_host.sh exec -T "
            f"{service} python -B -c {shlex.quote(PROBE)} {service}"
        )
        completed = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", host, command],
            text=True, capture_output=True, timeout=60, check=True,
        )
        report = json.loads(completed.stdout)
        if report["release_sha"] != expected_release:
            raise RuntimeError(f"Writer probe found another release in {service}")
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
