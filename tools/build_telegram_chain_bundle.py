"""Build reviewed code-only stdin bundle, never include .env or live data."""

import base64
import io
import tarfile
from pathlib import Path


def build(root):
    buffer = io.BytesIO()
    allowed = [
        *sorted((root / "app").rglob("*.py")),
        root / "tools/telegram_chain_snapshot.py",
        root / "tools/telegram_chain_control.py",
        root / "tools/telegram_chain_full_candidate.py",
        root / "ops/femdom/telegram_writer_examples_v1.json",
        root / "benchmarks/telegram_comments/2026-11-09/blind_review.json",
        root / "benchmarks/telegram_comments/2026-11-09/rerun_examples_v1.json",
        root / "docs/context/audits/2026-11-21-frozen-control.json",
        root / "tools/telegram_chain_replay.py",
        root / "tools/telegram_chain_semantic_replay.py",
        root / "docs/context/audits/2026-11-20-chain-comparison.json",
    ]
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in allowed:
            archive.add(path, arcname=path.relative_to(root), recursive=False)
    bootstrap = (root / "tools/telegram_chain_remote.py").read_text()
    return bootstrap.replace("__PARTIZAN_SOURCE_BUNDLE__", base64.b64encode(buffer.getvalue()).decode())


if __name__ == "__main__":
    print(build(Path(__file__).resolve().parents[1]))
