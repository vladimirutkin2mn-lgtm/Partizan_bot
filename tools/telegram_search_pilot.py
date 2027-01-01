"""Offline-first comparison of web search results and catalog snapshots.

No application store, Telegram client, content generation or import.
Run from repository root: python -m tools.telegram_search_pilot --help
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from app.telegram_searxng_client import _address, public_handle

# Fixed before the test. These appeared in the actual FemDom search history.
QUERIES = (
    ("ru", 'site:t.me "FemDom" чат'),
    ("en", 'site:t.me "FemDom BDSM" community'),
    ("ru", 'site:t.me/s/ "FemDom" обсуждение'),
    ("en", 'site:t.me "BDSM" blog'),
    ("ru", '"BDSM" "наш телеграм"'),
    ("en", 'site:t.me "FemDom" community'),
    ("ru", 'site:t.me/s/ "BDSM" обсуждение'),
    ("en", 'site:t.me "FemDom" blog'),
    ("ru", 'site:t.me/s/ "FemDom BDSM"'),
    ("en", 'site:t.me "FemDom BDSM" channel'),
    ("ru", 'site:t.me "FemDom BDSM" сообщество'),
    ("en", 'site:t.me "FemDom" chat'),
    ("ru", '"FemDom" "чат участников"'),
    ("en", 'site:t.me "BDSM" discussion'),
    ("ru", 'site:t.me/s/ "FemDom"'),
    ("en", 'site:t.me "BDSM" channel'),
    ("ru", 'site:t.me/s/ "BDSM"'),
    ("en", 'site:t.me "FemDom" channel'),
    ("ru", 'site:t.me "FemDom" сообщество'),
    ("en", 'site:t.me/s/ "FemDom" discussion'),
)
PROVIDERS = ("serper", "tavily")
STATUSES = frozenset({
    "OK", "EMPTY", "BLOCKED", "RATE_LIMITED", "TIMEOUT", "UNKNOWN", "ERROR", "INVALID_RESPONSE",
})
PLAN = hashlib.sha256(json.dumps(QUERIES, ensure_ascii=False).encode()).hexdigest()[:16]
MAX_RESULTS = 10


def now() -> str:
    return datetime.now(UTC).isoformat()


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def registry_snapshot(path: Path | None) -> dict | None:
    """Explicitly supplied registry snapshot, never runtime data access."""
    if path is None:
        return None
    data = load_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("as_of"), str):
        raise ValueError("snapshot requires as_of and known/restricted lists")
    date = datetime.fromisoformat(data["as_of"])
    if date.tzinfo is None or date > datetime.now(UTC):
        raise ValueError("snapshot requires a non-future timestamp with timezone")
    lists = {}
    for key in ("known", "restricted"):
        entries = data.get(key)
        if not isinstance(entries, list) or len(entries) > 100000:
            raise ValueError("snapshot lists missing or too large")
        if not all(isinstance(h, str) and public_handle("https://t.me/" + h) == h for h in entries):
            raise ValueError("snapshot must contain canonical candidate handles")
        lists[key] = frozenset(entries)
    material = json.dumps({key: sorted(val) for key, val in lists.items()}, sort_keys=True)
    return {"as_of": data["as_of"], "id": hashlib.sha256(material.encode()).hexdigest(), **lists}


def classify(urls: list, snapshot: dict | None = None) -> dict:
    """Use SearXNG's existing address rules. Never persist rejected URLs or parameters."""
    counts = Counter()
    handles = set()
    for url in urls:
        if not isinstance(url, str) or not url or len(url) > 2048 or not url.isprintable():
            counts["INVALID"] += 1
            continue
        reason, handle, _ = _address(url)
        if handle is None:
            counts[reason] += 1
        elif handle in handles:
            counts["DUPLICATE"] += 1
        else:
            handles.add(handle)
            counts["CANDIDATE"] += 1
    return {
        "positions": len(urls), "reasons": dict(sorted(counts.items())),
        "handles": sorted(handles), "unique": len(handles),
        "new_unverified": sorted(handles - snapshot["known"] - snapshot["restricted"]) if snapshot else None,
        "suitable_count": None,
    }


def _int(value, *, minimum=0, maximum=1_000_000):
    return value if type(value) is int and minimum <= value <= maximum else None


def summarize(provider: str, records: list[dict], snapshot: dict | None) -> dict:
    found = set()
    for item in records:
        found.update(item.get("handles", ()))
    attempted = sum(item["status"] != "NOT_RUN" for item in records)
    completed = sum(item["status"] in ("OK", "EMPTY") for item in records)
    metered = [item["credits"] for item in records if item["status"] != "NOT_RUN"]
    observed = sorted(found - snapshot["known"] - snapshot["restricted"]) if snapshot else None
    return {
        "provider": provider, "plan": PLAN,
        "snapshot": {"id": snapshot["id"], "as_of": snapshot["as_of"]} if snapshot else None,
        "planned": len(QUERIES), "attempted": attempted, "completed": completed,
        "not_run": len(QUERIES) - attempted, "complete": completed == len(QUERIES),
        "returned_positions_observed": sum(item["raw_count"] or 0 for item in records),
        "inspected_positions_observed": sum(item["inspected_count"] or 0 for item in records),
        "positions_complete": completed == len(QUERIES)
        and all(item["raw_count"] is not None for item in records),
        "unique_observed": len(found), "handles": sorted(found),
        "new_unverified_observed": observed, "suitable_count": None,
        "confirmed_credits": sum(metered) if metered and all(v is not None for v in metered) else None,
        "states": dict(Counter(item["status"] for item in records)),
    }


def _row(index: int, status: str = "NOT_RUN") -> dict:
    language, query = QUERIES[index]
    return {
        "id": index + 1, "language": language, "query": query, "status": status,
        "started_at": None, "ended_at": None, "http_status": None,
        "raw_count": None, "inspected_count": None, "credits": None, "latency_ms": None, "handles": [],
        "reasons": None,
    }


def _result(row: dict, response: object, snapshot: dict | None) -> dict:
    payload = response if isinstance(response, dict) else {}
    status, urls = payload.get("status"), payload.get("urls")
    status = status if isinstance(status, str) and status in STATUSES else "INVALID_RESPONSE"
    raw_count = _int(payload.get("raw_count"))
    if status in ("OK", "EMPTY") and not (
        isinstance(urls, list) and len(urls) <= MAX_RESULTS
        and raw_count is not None and len(urls) == min(raw_count, MAX_RESULTS)
        and ((status == "OK") == bool(urls))
        and all(isinstance(u, str) and u for u in urls)
    ):
        status = "INVALID_RESPONSE"
    classified = classify(urls, snapshot) if status in ("OK", "EMPTY") else None
    return {
        **row, "status": status, "ended_at": now(),
        "http_status": _int(payload.get("http_status"), minimum=100, maximum=599),
        "raw_count": raw_count if classified is not None else None,
        "inspected_count": len(urls) if classified is not None else None,
        "credits": _int(payload.get("credits")),
        "latency_ms": _int(payload.get("latency_ms"), maximum=86_400_000),
        "handles": classified["handles"] if classified else [],
        "reasons": classified["reasons"] if classified else None,
    }


def write_record(path: Path, value: dict, *, exclusive=False) -> None:
    """Durable receipt before every HTTP call. A crashed pilot is not resumable."""
    temp = path if exclusive else path.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    if not exclusive:
        os.replace(temp, path)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


async def run_provider(provider: str, key: str, free_credits: int, directory: Path,
                       snapshot: dict | None, *, search=None) -> dict:
    if provider not in PROVIDERS or not key or type(free_credits) is not int or free_credits < len(QUERIES):
        raise ValueError("missing provider, key or confirmed outstanding free credits")
    if search is None:
        from tools.telegram_search_pilot_providers import search
    path = directory / f"{PLAN}-{provider}.json"
    rows = [_row(i) for i in range(len(QUERIES))]
    journal = {"created_at": now(), "records": rows, "summary": summarize(provider, rows, snapshot)}
    write_record(path, journal, exclusive=True)
    for i, (language, query) in enumerate(QUERIES):
        rows[i].update(status="UNKNOWN", started_at=now())
        journal["summary"] = summarize(provider, rows, snapshot)
        write_record(path, journal)
        try:
            reply = await search(provider, query, language, key)
        except Exception:
            reply = {"status": "UNKNOWN"}
        rows[i] = _result(rows[i], reply, snapshot)
        journal["summary"] = summarize(provider, rows, snapshot)
        write_record(path, journal)
        # Both documented basic searches cost one credit. Stop on unexpected
        # metering, uncertain outcome or HTTP failure. Never resume this receipt.
        if rows[i]["status"] not in ("OK", "EMPTY") or rows[i]["credits"] != 1:
            break
        if free_credits < i + 2:
            break
    return journal


def compare(first: dict, second: dict) -> dict:
    """Compare journals from the same fixed plan and the same registry snapshot."""
    if (
        first["plan"] != PLAN or second["plan"] != PLAN
        or first["snapshot"] != second["snapshot"]
        or {first["provider"], second["provider"]} != set(PROVIDERS)
    ):
        raise ValueError("need the two providers on the same plan and registry snapshot")
    a, b = set(first["handles"]), set(second["handles"])
    first_new, second_new = first["new_unverified_observed"], second["new_unverified_observed"]
    return {
        "complete": first["complete"] and second["complete"],
        "shared_observed": len(a & b), "only_first_observed": len(a - b),
        "only_second_observed": len(b - a),
        "shared_new_unverified": (
            len(set(first_new) & set(second_new))
            if first_new is not None and second_new is not None else None
        ),
        "suitable_count": None,
    }


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="mode", required=True)
    sub.add_parser("plan", help="Show the fixed query list without network calls")
    live = sub.add_parser("search", help="Explicit isolated API pilot, no automatic retries")
    live.add_argument("provider", choices=PROVIDERS)
    live.add_argument("--directory", type=Path, required=True,
                      help="Same persistent private journal directory for the entire fixed pilot")
    live.add_argument("--registry", type=Path)
    live.add_argument("--confirmed-free-credits", type=int, required=True)
    live.add_argument("--confirm-free-only", action="store_true",
                      help="Confirm sufficient free credits and paid fallback disabled")
    cross = sub.add_parser("compare", help="Compare the summary of both saved journals")
    cross.add_argument("first", type=Path)
    cross.add_argument("second", type=Path)
    crawl = sub.add_parser("crawl", help="Compare isolated catalog snapshots, never remote links")
    crawl.add_argument("snapshot", type=Path)
    crawl.add_argument("--registry", type=Path)
    args = p.parse_args()
    if args.mode == "plan":
        result = {"plan": PLAN, "queries": QUERIES, "positions_per_query": MAX_RESULTS}
    elif args.mode == "compare":
        result = compare(load_json(args.first)["summary"], load_json(args.second)["summary"])
    elif args.mode == "crawl":
        manifest = load_json(args.snapshot)
        snapshot = registry_snapshot(args.registry)
        from tools.telegram_search_pilot_crawl import crawl_snapshot
        result = {}
        for engine in ("http", "crawlee"):
            measured = await crawl_snapshot(manifest["pages"], manifest["seeds"], engine=engine)
            complete = measured["status"] in ("OK", "EMPTY")
            counts = classify(measured["urls"], snapshot)
            observed = measured["status"] in ("OK", "EMPTY", "PARTIAL")
            result[engine] = {
                **{k: v for k, v in measured.items() if k != "urls"},
                "complete": complete,
                **(counts if observed else {k: None for k in counts}),
            }
    else:
        key = os.environ.get(args.provider.upper() + "_API_KEY")
        if not args.confirm_free_only or not key or args.confirmed_free_credits < len(QUERIES):
            p.error("requires key in environment and confirmation of sufficient free-only credits")
        if not args.directory.is_dir():
            p.error("journal directory must already exist")
        snapshot = registry_snapshot(args.registry)
        try:
            journal = await run_provider(
                args.provider, key, args.confirmed_free_credits, args.directory, snapshot,
            )
        except FileExistsError:
            p.error("pilot already claimed or interrupted; read the existing journal; do not retry")
        result = journal["summary"]
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (ValueError, OSError) as error:
        # Never print arbitrary error strings including secrets or user-controlled paths.
        sys.exit(f"Pilot stopped: {type(error).__name__}")
