"""Bundle entrypoint, streamed to the existing diagnostic container; no deployment."""

import base64
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

# Replaced by the bundle builder; the checked-out application source contains no runtime data.
BUNDLE_BASE64 = "__PARTIZAN_SOURCE_BUNDLE__"


def main():
    from app.config import get_settings
    from app.runtime_store import get_runtime_store

    # The helpers are taken from the reviewed bundle; this first capture imports the
    # deployed baseline app and only calls read methods on its existing store.
    with tempfile.TemporaryDirectory(prefix="partizan-chain-") as directory:
        root = Path(directory)
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(BUNDLE_BASE64)), mode="r:gz") as archive:
            archive.extractall(root, filter="data")
        sys.path.insert(0, str(root / "tools"))
        from telegram_chain_snapshot import BASELINE, capture, digest, redact

        snapshot = capture(get_runtime_store(), get_settings())
        from telegram_chain_control import capture_control

        snapshot["control"] = capture_control(get_runtime_store())
        if "--control-only" in sys.argv:
            print(json.dumps(redact(snapshot), ensure_ascii=False))
            return
        if snapshot["release"] != BASELINE:
            print(json.dumps({"status": "BASELINE_RELEASE_MISMATCH", "release": snapshot["release"]}))
            return
        import app

        baseline_root = Path(app.__file__).resolve().parent.parent
        child_env = dict(os.environ)
        # The child cannot reach the production DB and cannot initialize Telegram providers.
        child_env.update(
            RUNTIME_STORAGE="memory",
            DATABASE_URL="postgresql+asyncpg://blocked:blocked@127.0.0.1:1/blocked",
            TELEGRAM_RESEARCH_PROVIDER="unavailable",
            TELEGRAM_CLIENT_PUBLISH_PROVIDER="unavailable",
            SEARCH_PROVIDER="mock",
            VOICE_INITIAL_RESERVATION_ENABLED="false",
            VOICE_GENERATION_WORKER_ENABLED="false",
        )
        if "--full-candidate" in sys.argv:
            frozen = json.loads((root / "docs/context/audits/2026-11-21-frozen-control.json").read_text())
            if digest(redact(snapshot["control"])) != digest(frozen["control"]):
                print(json.dumps({"status": "CONTROL_CHANGED_BEFORE_CANDIDATE"}))
                return
            child_env["PYTHONPATH"] = str(root)
            child = subprocess.run(
                [sys.executable, str(root / "tools/telegram_chain_full_candidate.py")],
                input=json.dumps(snapshot),
                text=True,
                capture_output=True,
                cwd=root,
                env=child_env,
                timeout=600,
                check=False,
            )
            if child.returncode:
                print(json.dumps({"status": "CANDIDATE_PROCESS_FAILED", "exit_code": child.returncode}))
                return
            result = json.loads(child.stdout)
            result.update(
                candidate_commit=sys.argv[1],
                baseline_commit=snapshot["release"],
                captured_at=snapshot["captured_at"],
                frozen_control_at=frozen["captured_at"],
                snapshot_hash=digest(snapshot),
                product_control=snapshot["product"],
                audience_control=snapshot["existing_audience"],
            )
            print(json.dumps(redact(result), ensure_ascii=False))
            return
        if "--semantic-only" in sys.argv:
            child_env["PYTHONPATH"] = str(root)
            command = [sys.executable, str(root / "tools/telegram_chain_semantic_replay.py")]
            child = subprocess.run(
                command,
                input=json.dumps(snapshot),
                text=True,
                capture_output=True,
                cwd=root,
                env=child_env,
                timeout=180,
                check=False,
            )
            if child.returncode:
                print(json.dumps({"status": "SEMANTIC_PROCESS_FAILED", "exit_code": child.returncode}))
                return
            result = json.loads(child.stdout)
            result.update(
                candidate_commit=sys.argv[1],
                baseline_commit=snapshot["release"],
                captured_at=snapshot["captured_at"],
                snapshot_hash=digest(snapshot),
            )
            print(json.dumps(redact(result), ensure_ascii=False))
            return
        arms = []
        for arm, source in (("baseline", baseline_root), ("candidate", root)):
            child_env["PYTHONPATH"] = str(source)
            command = [
                sys.executable,
                str(root / "tools" / "telegram_chain_replay.py"),
                "--root",
                str(source),
                "--arm",
                arm,
            ]
            if arm == "candidate":
                command.append("--live")
            child = subprocess.run(
                command,
                input=json.dumps(snapshot),
                text=True,
                capture_output=True,
                cwd=source,
                env=child_env,
                timeout=180,
                check=False,
            )
            if child.returncode:
                arms.append({"arm": arm, "status": "PROCESS_FAILED", "exit_code": child.returncode})
                break  # Never retry a possibly billed call.
            arms.append(json.loads(child.stdout))
        print(
            json.dumps(
                redact(
                    {
                        "status": "BOUNDED_PARTIAL_CHAIN_COMPARISON",
                        "candidate_commit": sys.argv[1],
                        "baseline_commit": snapshot["release"],
                        "snapshot_hash": digest(snapshot),
                        "captured_at": snapshot["captured_at"],
                        "product": snapshot["product"],
                        "arms": arms,
                        "max_real_model_calls": 1,
                        "max_output_tokens": 4000,
                        "new_search_calls": 0,
                        "telegram_calls": 0,
                        "production_writes": 0,
                        "actual_profile_readback": "NOT_PERFORMED",
                        "content_quality_compared": False,
                        "temporary_isolated_files_only": True,
                    }
                ),
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
