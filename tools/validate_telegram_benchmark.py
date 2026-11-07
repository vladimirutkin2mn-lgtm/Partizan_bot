"""Validate the frozen 10x3 human benchmark; no model, network or runtime writes."""

import hashlib
import json
from collections import Counter
from pathlib import Path

DATASET = Path(__file__).resolve().parents[1] / "benchmarks/telegram_comments/2026-11-04"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def validate(dataset: Path = DATASET) -> dict:
    manifest = json.loads((dataset / "manifest.json").read_text())
    for relative, expected in manifest["sha256"].items():
        actual = hashlib.sha256((dataset / relative).read_bytes()).hexdigest()
        require(actual == expected, f"Frozen evidence changed: {relative}")
    for source in manifest["provenance"]:
        path = dataset / source["path"]
        require(path.stat().st_size == source["bytes"], f"Source size changed: {source['path']}")
        require(hashlib.sha256(path.read_bytes()).hexdigest() == source["sha256"], "Source digest mismatch")

    review = json.loads((dataset / "user_review.json").read_text())
    cases = json.loads((dataset / "cases.json").read_text())["cases"]
    require([c["number"] for c in cases] == list(range(1, 11)), "Expected the original ten cases")
    variants = []
    for case in cases:
        number = case["number"]
        require(len(case["variants"]) == 3, f"Expected three variants at case {number}")
        require([v["variant"] for v in case["variants"]] == list("ABC"), "Variant labels changed")
        expected_mode = "CHANNEL_COMMENT" if number <= 6 else "STANDALONE_POST"
        require(case["surface"] == expected_mode, f"Wrong surface at case {number}")
        expected_target = case["source_url"] if number <= 6 else case["community_url"]
        require(case["target_url"] == expected_target, f"Wrong target at case {number}")
        text_hash = hashlib.sha256(case["source_text"].strip().encode()).hexdigest()
        require(text_hash == case["source_text_sha256"], f"Source text changed at case {number}")
        feedback = review["posts"][str(number)]
        require(case["feedback"] == feedback, f"Human feedback changed at case {number}")
        for variant in case["variants"]:
            require(variant["post"] == number and variant["url"] == case["source_url"], "Variant misbound")
            selected = variant["variant"] in feedback["approved"]
            edited = feedback["edits"].get(variant["variant"])
            status = "одобрен с правкой" if edited else "одобрен без правок"
            require(variant["status"] == (status if selected else "не выбран"), "Human selection changed")
            approved = (edited or variant["original"]) if selected else None
            require(variant["approved_text"] == approved, "Approved text does not match human edit")
        variants.extend(case["variants"])

    require(variants == review["variants"], "Canonical variants differ from the original review")
    counts = dict(Counter(v["status"] for v in variants))
    expected_counts = {"одобрен без правок": 17, "одобрен с правкой": 6, "не выбран": 7}
    require(
        counts == review["summary"] == manifest["rating_summary"] == expected_counts, "Rating counts changed"
    )
    require(len(variants) == manifest["variant_count"] == 30, "Expected thirty original variants")
    require(len(cases) == manifest["case_count"] == 10, "Case count mismatch")
    for path in sorted((dataset / "results").glob("v18_*.json")):
        result = json.loads(path.read_text())
        require(result["published"] == 0, f"Unexpected publication in {path.name}")
        require(len(result["cases"]) == 10, f"Incomplete result: {path.name}")
        for case, measured in zip(cases, result["cases"], strict=True):
            require(case["number"] == measured["number"], "Result numbering changed")
            require(case["source_url"] == measured["url"], "Result source URL mismatch")
            require(case["source_text_sha256"] == measured["source_sha256"], "Result source hash mismatch")
            require(case["surface"] == measured["surface"], "Result surface mismatch")
    return {"posts": len(cases), "variants": len(variants), "ratings": counts, "integrity": "verified"}


if __name__ == "__main__":
    print(json.dumps(validate(), ensure_ascii=False, indent=2))
