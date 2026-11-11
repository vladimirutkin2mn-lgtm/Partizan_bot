"""Optional human-graded examples appended to the Telegram writer prompt.

The v18.6 message prompt stays frozen. When TELEGRAM_WRITER_EXAMPLES_PATH names a
reviewed examples file, its accepted and rejected messages are appended for the one
product the file belongs to. Other products and an unset path keep plain v18.6.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.config import get_settings

_LEAD = """Human-graded examples from this project's own audience and communities.
✅ = accepted by the owner as written or after a small edit. ❌ = rejected, reason in brackets.
Match the accepted examples in length, register and angle; avoid the rejected patterns.
They are style evidence, not facts about the author, and never text to reuse verbatim.
The accepted examples carry no closing emoji and no closing period on purpose: end the
message without them by default, and do not join clauses with a dash. Use an emoji only
when it adds something the words do not."""


@dataclass(frozen=True, slots=True)
class WriterExamples:
    version: str
    product_id: str
    block: str


@lru_cache(maxsize=4)
def _load(path: str) -> WriterExamples:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    parts = []
    for index, example in enumerate(payload["examples"], 1):
        lines = [
            f"### Example {index}. {example['community']}, {example['surface']}",
            "Post:",
            example["post_excerpt"],
            "",
        ]
        lines.extend(f"✅ {text}" for text in example["accepted"])
        lines.extend(f"❌ {item['text']} ({item['reason']})" for item in example["rejected"])
        parts.append("\n".join(lines))
    return WriterExamples(
        version=str(payload["examples_version"]),
        product_id=str(payload["product_id"]),
        block=_LEAD + "\n\n" + "\n\n".join(parts),
    )


def writer_examples(product_id: object) -> WriterExamples | None:
    """Examples for this product, or None when the layer is off or belongs to another product.

    A configured but unreadable file raises: a draft must not silently fall back to a
    different prompt than the operator selected.
    """
    path = get_settings().telegram_writer_examples_path.strip()
    if not path:
        return None
    examples = _load(path)
    return examples if examples.product_id == str(product_id) else None
