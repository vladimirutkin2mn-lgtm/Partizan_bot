"""The real Crawlee path is exercised when optional isolated dependencies are installed."""
import importlib.util

import pytest

from tools.telegram_search_pilot_crawl import crawl_snapshot

PAGES = {
    "/index": """
        <a href="/second">more</a><a href="/second">duplicate page</a>
        <a href="/blocked">blocked</a><a href="https://t.me/ExampleOne">one</a>
        <a href="https://example.org/other">external</a><a href="//outside.example/path">external</a>
        <img src="/unlisted"><script src="https://outside.example/script"></script>
    """,
    "/second": """
        <a href="/index">cycle</a><a href="/unlisted">no</a>
        <a href="https://t.me/ExampleOne">duplicate</a><a href="https://t.me/SecondOne/2">post</a>
        <a href="https://telegram.me/s/ThirdOne/3">preview</a><a href="https://t.me/ExampleBot">bot</a>
        <a href="https://t.me/+private">invite</a><a href="https://t.me.evil.example/bad">bad authority</a>
    """,
    "/blocked": (403, '<a href="/never">no</a><a href="https://t.me/NoRead">blocked body</a>'),
    "/never": '<a href="https://t.me/NoReadAgain">never</a>',
}
EXPECTED = [
    "https://t.me/ExampleOne", "https://t.me/ExampleOne", "https://t.me/SecondOne/2",
    "https://telegram.me/s/ThirdOne/3", "https://t.me/ExampleBot", "https://t.me/+private",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["http", "crawlee"])
async def test_cycle_rejects_outside_graph_and_does_not_retry_block(engine):
    if engine == "crawlee":
        pytest.importorskip("crawlee")
    result = await crawl_snapshot(PAGES, ["/index", "/index"], engine=engine)
    assert result["status"] == "PARTIAL"
    assert result["pages"] == 3
    assert result["urls"] == EXPECTED
    assert {row["path"]: (row["http_status"], row["status"]) for row in result["page_statuses"]} == {
        "/index": (200, "OK"), "/second": (200, "OK"), "/blocked": (403, "FAILED"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["http", "crawlee"])
@pytest.mark.parametrize(
    ("code", "expected"), [(200, "EMPTY"), (301, "FAILED"), (429, "FAILED"), (503, "FAILED")],
)
async def test_no_urls_distinguishes_empty_from_failure(engine, code, expected):
    if engine == "crawlee":
        pytest.importorskip("crawlee")
    result = await crawl_snapshot({"/catalog": (code, "<p>none</p>")}, ["/catalog"], engine=engine)
    assert result["status"] == expected
    assert result["pages"] == 1
    assert result["urls"] == []
    assert result["page_statuses"][0]["http_status"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("pages,seeds", [
    ({"/ok": ""}, ["https://example.org/path"]),
    ({"https://example.org/path": ""}, ["https://example.org/path"]),
    ({"//evil.test/path": ""}, ["//evil.test/path"]),
    ({"/a/../b": ""}, ["/a/../b"]),
    ({"/a?q=1": ""}, ["/a?q=1"]),
    ({f"/page{i}": "" for i in range(11)}, ["/page0"]),
])
async def test_rejects_invalid_snapshots_before_network(pages, seeds):
    with pytest.raises(ValueError):
        await crawl_snapshot(pages, seeds, engine="http")


@pytest.mark.asyncio
async def test_missing_crawlee_is_explicit():
    if importlib.util.find_spec("crawlee") is not None:
        pytest.skip("Optional dependencies present")
    report = await crawl_snapshot({"/catalog": '<a href="https://t.me/TestOne">one</a>'},
                                  ["/catalog"], engine="crawlee")
    assert report["status"] == "UNAVAILABLE"
    assert report["pages"] == 0
    assert report["urls"] == []
