"""Code-only one-call probe bundle, no deployed code changes or production database access."""

import base64
import io
import tarfile
from pathlib import Path

BOOTSTRAP = """import base64, io, json, os, subprocess, sys, tarfile, tempfile
from pathlib import Path
if os.environ.get("PARTIZAN_RELEASE_SHA") != "feb889c7cd07259ecac46c88cdc4a6308fb61a77":
    print(json.dumps({"status": "BASELINE_RELEASE_CHANGED_NO_CALL"}))
    sys.exit(0)
with tempfile.TemporaryDirectory(prefix="partizan-audience-") as directory:
    root = Path(directory)
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode("__BUNDLE__")), mode="r:gz") as archive:
        archive.extractall(root, filter="data")
    env = dict(os.environ)
    env.update(RUNTIME_STORAGE="memory", PYTHONPATH=str(root),
               DATABASE_URL="postgresql+asyncpg://blocked:blocked@127.0.0.1:1/blocked",
               TELEGRAM_RESEARCH_PROVIDER="unavailable", TELEGRAM_CLIENT_PUBLISH_PROVIDER="unavailable",
               SEARCH_PROVIDER="mock", VOICE_INITIAL_RESERVATION_ENABLED="false",
               VOICE_GENERATION_WORKER_ENABLED="false")
    child = subprocess.run([sys.executable, str(root/"tools/audience_expansion_probe.py"), "--live"],
                           env=env, cwd=root, text=True, capture_output=True, timeout=180)
    if child.returncode:
        print(json.dumps({"status": "PROCESS_FAILED_NO_RETRY", "exit_code": child.returncode}))
    else:
        result=json.loads(child.stdout)
        result["candidate_commit"]=sys.argv[1]
        print(json.dumps(result,ensure_ascii=False))
"""


def build(root):
    paths = [
        *sorted((root / "app").rglob("*.py")),
        root / "tools/audience_expansion_probe.py",
        root / "tools/telegram_chain_snapshot.py",
        root / "docs/context/audits/2026-11-21-full-chain/chain-full.json",
    ]
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for path in paths:
            archive.add(path, arcname=path.relative_to(root), recursive=False)
    return BOOTSTRAP.replace("__BUNDLE__", base64.b64encode(out.getvalue()).decode())


if __name__ == "__main__":
    print(build(Path(__file__).resolve().parents[1]))
