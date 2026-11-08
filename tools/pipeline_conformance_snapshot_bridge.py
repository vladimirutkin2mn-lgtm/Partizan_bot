"""Run the read-only probe through the existing pinned production SSH connection."""

import json
import os
import shlex
import subprocess
from pathlib import Path

source = Path("tools/pipeline_conformance_snapshot.py").read_text()
command = (
    "cd "
    + shlex.quote(os.environ["DEPLOY_PATH"])
    + " && bash tools/compose_shared_host.sh exec -T api python -B -c "
    + shlex.quote(source)
)
completed = subprocess.run(
    [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=12",
        os.environ["DEPLOY_HOST"],
        command,
    ],
    check=False,
    text=True,
    capture_output=True,
    timeout=90,
)
data = json.loads(completed.stdout)
assert (
    completed.returncode == 0
    and data["status"] == "READ_ONLY_CONFORMANCE_SNAPSHOT_COMPLETE"
)
assert data["read_counts"]["write_attempts"] == 0
assert (
    data["paid_llm_calls"]
    == data["telegram_api_calls"]
    == data["production_writes"]
    == data["publications"]
    == 0
)
Path("pipeline-conformance-runtime-20261108.json").write_text(
    json.dumps(data, ensure_ascii=False, indent=2)
)
print(json.dumps(data, ensure_ascii=False))
