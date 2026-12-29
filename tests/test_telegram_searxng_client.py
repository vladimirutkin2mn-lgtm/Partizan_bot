"""Synthetic SearXNG JSON and transport errors. No live engine, web or Telegram requests."""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from urllib.parse import parse_qs

import httpx
import pytest

from app import telegram_searxng_client as api
from app.telegram_searxng_client import SearxngClient, SearxngError

QUERY = 'site:t.me "Клуб книг" чат'
WEB = '"Клуб книг" "наш телеграм"'


def _response(rows):
    return httpx.Response(200, json={"results": rows, "query": "private", "unresponsive_engines": []})


async def _search(response, *, query=QUERY, engine="duckduckgo", language="ru", evidence=False):
    calls = []

    def respond(request):
        calls.append(request)
        if isinstance(response, Exception):
            raise response
        return response

    client = SearxngClient(httpx.MockTransport(respond))
    try:
        method = client.search_with_evidence if evidence else client.search
        return await method(query=query, engine=engine, language=language)
    finally:
        assert len(calls) == 1
        request, = calls
        assert str(request.url) == "http://searxng:8080/search" and request.method == "POST"
        # Adding a category would expand the request to every engine in the category.
        assert parse_qs(request.content.decode()) == {
            "q": [query], "language": [language], "engines": [engine], "pageno": ["1"], "format": ["json"],
        }
        assert request.headers["Accept-Encoding"] == "identity"
        assert "Authorization" not in request.headers and "Cookie" not in request.headers


@pytest.mark.parametrize("query", [
    QUERY, 'site:t.me/s/ "Books"', 'site:t.me "Books" channel', 'site:t.me "Books" chat',
    'site:t.me "Клуб" канал', 'site:t.me "Клуб" обсуждение', 'site:t.me "Books" discussion',
])
async def test_site_queries_return_unique_public_identities_only(query):
    response = _response([
        {"url": "https://t.me/BOOK_club", "content": "https://t.me/from_text"},
        {"url": "https://telegram.me/book_club/311?single=1#anything"},
        {"url": "https://t.me/s/NewBooks/72/?hidden=value"},
        {"url": "https://T.ME/s/Books_123?before=4"},
        {"url": "https://example.org", "content": "https://t.me/wrong_host", "title": "https://t.me/fake"},
    ])
    assert await _search(response, query=query, engine="bing", language="en") == (
        "book_club", "newbooks", "books_123",
    )


async def test_reject_private_links_system_names_bots_non_https_and_lookalikes():
    urls = [
        "https://t.me/+private_invite", "https://t.me/joinchat/123", "https://t.me/c/123/45",
        "https://t.me/s/12345", "https://t.me/s/share", "https://t.me/boost?c=123",
        "https://t.me/oauth?startapp=abc", "https://t.me/auction/456", "https://t.me/BooksBot",
        "https://t.me/s/service_BOT/123", "tg://resolve?domain=books", "http://t.me/books",
        "//t.me/books", "https://t.me/../books", "https://t.me//books", "https://t.me/books/1/2",
        "https://t.me/mix//name", "https://t.me/from%2Finvite", "https://t.me/books/001",
        "https://t.me/books__abc", "https://t.me/books_", "https://t.me/other_name?startgroup=anything",
        "https://t.me/books/0", "https://t.me/books/-3", "https://t.me/books/post",
        "https://t.me:443/books", "https://name@t.me/books", "https://t.me@host.test/books",
        "https://t.me\\@fake.test/books", "https://t.me\n/books", "https://t.me/booKs",
        "https://fake.t.me/books", "https://telegram.me.example.org/books", "https://t.me/short name",
        "https://not.example/redirect?target=https://t.me/books", "https://t.me/" + "a" * 33,
    ]
    assert await _search(_response([{"url": url} for url in urls])) == ()


@pytest.mark.parametrize("query", [
    WEB, '"Books" "telegram community"', '"Books" "telegram group"', '"Клуб" "чат участников"',
])
async def test_wider_queries_admit_direct_links_first_then_only_clear_links_from_public_snippets(query):
    rows = [
        {"url": "https://forum.example/news", "title": "https://t.me/private_title",
         "content": "Привет https://t.me/UpperCase. (https://telegram.me/s/Books2/12?foo=1)"},
        {"url": "https://t.me/books2", "content": "https://t.me/unrelated"},
        {"url": "https://t.me/Books3"},
        {"url": "https://example.com/", "content": "https://t.me/UPPERCASE/, https://telegram.me/s/Books4"},
        {"url": "https://forum.example/", "content": "https://example.com/?url=https://t.me/wrong_name"},
        {"url": "https://other.example/", "content": "t.me/unsupported https://t.me/bookbot"},
        {"url": "https://website.example/", "content": "https://t.me/oversized" + " " * 2048},
    ]
    for url in ["https://tgstat.ru/path", "https://en.tgstat.com", "http://example.org",
                "https://foo@blog.example", "https://t.me.evil.org/books", "https://tgstat.org"]:
        rows.append({"url": url, "content": "https://t.me/wrong_source"})
    assert await _search(_response(rows), query=query) == ("books2", "books3", "uppercase", "books4")


async def test_direct_results_take_priority_with_a_shared_limit():
    rows = [{"url": "https://example.org/", "content": "https://t.me/shared1 https://t.me/shared2"}]
    rows += [{"url": f"https://t.me/books{i}"} for i in range(19)]
    result = await _search(_response(rows), query=WEB)
    assert len(result) == 20 and result[-1] == "shared1"
    rows.extend({"url": f"https://t.me/additional{i}"} for i in range(5))
    result = await _search(_response(rows), query=WEB)
    assert len(result) == 20 and result[-1] == "additional0"


@pytest.mark.parametrize("options", [
    {"query": 'site:t.me "books !general" chat'}, {"query": 'site:t.me "books" :ru'},
    {"query": 'site:t.me/s/ "books" !!ddg'}, {"query": 'site:t.me/s/ "books" <1'},
    {"query": 'site:t.me/s/ "extra\nwords"'}, {"query": 'site:t.me/s/ "test@test.org"'},
    {"query": 'site:t.me/s/ "https://other.example/"'}, {"query": 'site:t.me/s/ "' + "a"*101 + '"'},
    {"query": '"books" "contact me @private"'}, {"language": "auto"}, {"engine": "bing,google"},
])
async def test_untrusted_parameters_cannot_override_engine_or_add_a_second_request(options):
    query = {"query": QUERY, "engine": "duckduckgo", "language": "ru", **options}
    client = SearxngClient(httpx.MockTransport(lambda _: pytest.fail("unexpected request")))
    with pytest.raises(ValueError, match="Invalid search parameters"):
        await client.search(**query)


@pytest.mark.parametrize("response,expected", [
    (httpx.Response(403), "BLOCKED"), (httpx.Response(429), "RATE_LIMITED"),
    (httpx.Response(302, headers={"Location": "https://bad.example/?q=private"}), "UNAVAILABLE"),
    (httpx.Response(503, text="private"), "UNAVAILABLE"), (httpx.ReadTimeout("private"), "TIMEOUT"),
    (httpx.ConnectError("private"), "UNAVAILABLE"),
    (httpx.Response(200, text="<h1>private</h1>"), "INVALID_RESPONSE"),
    (httpx.Response(200, content=b"bad", headers={"Content-Type": "application/json"}), "INVALID_RESPONSE"),
    (httpx.Response(200, json={"error": "private", "results": []}), "INVALID_RESPONSE"),
    (httpx.Response(200, json={"results": []}), "INVALID_RESPONSE"),
    (_response({}), "INVALID_RESPONSE"), (_response(["not an object"]), "INVALID_RESPONSE"),
    (_response([{"title": "private"}]), "INVALID_RESPONSE"),
    (httpx.Response(200, json={"results": [], "unresponsive_engines": [["bing", "private"]]}),
     "ENGINE_UNAVAILABLE"),
])
async def test_failed_checks_are_not_empty_searches_and_do_not_disclose_errors(response, expected, caplog):
    with pytest.raises(SearxngError) as error:
        await _search(response)
    assert error.value.status == str(error.value) == expected
    assert error.value.http_status == getattr(response, "status_code", None)
    assert "private" not in caplog.text and QUERY not in caplog.text


async def test_completed_empty_response_and_retry_hints():
    assert await _search(_response([])) == ()
    for header, expected in [("300", 300), ("0", 0), ("bad", None), ("9" * 100, None)]:
        with pytest.raises(SearxngError) as error:
            await _search(httpx.Response(429, headers={"Retry-After": header}))
        assert error.value.retry_after_seconds == expected
    stamp = format_datetime(datetime.now(UTC) + timedelta(hours=2), usegmt=True)
    with pytest.raises(SearxngError) as error:
        await _search(httpx.Response(503, headers={"Retry-After": stamp}))
    assert 7195 <= error.value.retry_after_seconds <= 7200


@pytest.mark.parametrize("declared", [True, False])
async def test_transport_stops_before_reading_the_rest_of_a_large_response(declared):
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            if not declared:
                yield b" " * api._MAX_BYTES
                yield b" "
            pytest.fail("oversize response read to end")

    headers = {"Content-Type": "application/json"}
    if declared:
        headers["Content-Length"] = str(api._MAX_BYTES + 1)
    with pytest.raises(SearxngError, match="RESPONSE_TOO_LARGE"):
        await _search(httpx.Response(200, stream=Body(), headers=headers))


async def test_total_deadline_covers_streaming(monkeypatch):
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"{"
            await asyncio.sleep(1)
            yield b"}"

    monkeypatch.setattr(api, "_TIMEOUT", 0.02)
    with pytest.raises(SearxngError, match="TIMEOUT") as error:
        await _search(httpx.Response(200, stream=Body(), headers={"Content-Type": "application/json"}))
    assert error.value.http_status == 200


@pytest.mark.parametrize(("reason", "status"), [
    ("too many requests", "ENGINE_RATE_LIMITED"),
    ("Suspended: too many requests", "ENGINE_RATE_LIMITED"),
    ("HTTP error 429", "ENGINE_RATE_LIMITED"),
    ("Приостановлено: слишком много запросов", "ENGINE_RATE_LIMITED"),
    ("access denied", "ENGINE_BLOCKED"),
    ("HTTP error 403", "ENGINE_BLOCKED"),
    ("Suspended: CAPTCHA", "ENGINE_BLOCKED"),
    ("Приостановлено: доступ запрещён", "ENGINE_BLOCKED"),
    ("КАПЧА", "ENGINE_BLOCKED"),
    ("timeout", "ENGINE_UNAVAILABLE"),
    ("HTTP error", "ENGINE_UNAVAILABLE"),
    ("private upstream 14290", "ENGINE_UNAVAILABLE"),
    ({"internal": "CAPTCHA"}, "ENGINE_UNAVAILABLE"),
])
async def test_single_engine_refusal_in_success_response_is_not_a_service_refusal(reason, status, caplog):
    response = httpx.Response(200, headers={"Retry-After": "190000"}, json={
        "results": [{"url": "https://t.me/do_not_enqueue"}],
        "unresponsive_engines": [["bing", reason]],
    })
    with pytest.raises(SearxngError) as error:
        await _search(response, engine="bing")
    assert error.value.status == str(error.value) == status
    assert error.value.retry_after_seconds == 190000
    assert "private" not in caplog.text and QUERY not in caplog.text


async def test_unrelated_engine_error_cannot_trigger_a_refusal_for_requested_engine():
    response = httpx.Response(200, json={
        "results": [], "unresponsive_engines": [["duckduckgo", "CAPTCHA"], ["bing", "timeout"]],
    })
    with pytest.raises(SearxngError) as error:
        await _search(response, engine="bing")
    assert error.value.status == "ENGINE_UNAVAILABLE"
    assert error.value.detail == "TIMEOUT"


@pytest.mark.parametrize(("message", "detail"), [
    ("Suspended: CAPTCHA", "CAPTCHA"), ("HTTP error 403", "DENIED"),
    ("превышено время ожидания: timeout", "TIMEOUT"), ("too many requests", "RATE_LIMIT"),
    ("unknown upstream detail", "OTHER"),
])
async def test_evidence_only_exposes_engine_classification_and_gateway_status(message, detail):
    response = httpx.Response(200, json={
        "results": [{"url": "https://t.me/s/ignored"}],
        "unresponsive_engines": [["bing", message + " upstream-secret"]],
    })
    with pytest.raises(SearxngError) as error:
        await _search(response, engine="bing", evidence=True)
    assert (error.value.http_status, error.value.detail) == (200, detail)
    assert "upstream-secret" not in str(vars(error.value)) and "ignored" not in str(vars(error.value))


async def test_evidence_distinguishes_empty_page_from_page_without_public_telegram_addresses():
    empty = await _search(_response([]), evidence=True)
    assert empty == api.SearxngEvidence((), 0, [], False)
    urls = [
        "https://t.me/+private", "https://t.me/joinchat/private", "https://t.me/c/123/456",
        "https://t.me/readerbot", "https://t.me/reader?start=private", "https://t.me/share/url?x=private",
        "https://t.me/s/login", "https://t.me/books__club", "http://t.me/not_secure",
        "https://example.org/redirect?target=https://t.me/ignored",
    ]
    result = await _search(_response([{"url": url, "title": "private"} for url in urls]), evidence=True)
    assert result.handles == () and result.result_count == len(urls) and not result.truncated
    reasons = ["PRIVATE", "PRIVATE", "PRIVATE", "BOT", "BOT", "SERVICE", "SERVICE", "INVALID",
               "INVALID", "NOT_TELEGRAM"]
    assert result.rows == [{"rank": i, "reason": reason} for i, reason in enumerate(reasons, 1)]


async def test_evidence_tracks_canonical_public_occurrences_and_retains_direct_priority():
    page = await _search(_response([
        {"url": "https://example.org/", "content": "private (https://t.me/book_club) https://t.me/+private "
                                                  "https://telegram.me/S/NewBooks/72/?secret#private"},
        {"url": "https://T.ME/book_CLUB/14#private"},
        {"url": "https://telegram.me/s/Book_Club/55?private"},
        {"url": "https://example.com/", "content": "https://example.com/?q=https://t.me/ignored"},
    ]), query=WEB, evidence=True)
    assert page.handles == ("book_club", "newbooks") and page.result_count == 4 and not page.truncated
    assert page.rows == [
        {"rank": 1, "reason": "DUPLICATE", "url": "https://t.me/book_club"},
        {"rank": 1, "reason": "PRIVATE"},
        {"rank": 1, "reason": "CANDIDATE", "url": "https://t.me/s/newbooks/72"},
        {"rank": 2, "reason": "CANDIDATE", "url": "https://t.me/book_club/14"},
        {"rank": 3, "reason": "DUPLICATE", "url": "https://t.me/s/book_club/55"},
        {"rank": 4, "reason": "NO_PUBLIC_LINK"},
    ]
    assert "private" not in str(page) and "example" not in str(page)


async def test_evidence_caps_details_but_keeps_every_selected_handle_and_original_row_count():
    rows = [{"url": "https://example.org/", "content": "https://t.me/shared " * 70}] * 2
    rows.extend({"url": f"https://t.me/bookclub{i}"} for i in range(98))
    rows.extend([{}, {"url": "https://t.me/ignored"}])
    page = await _search(_response(rows), query=WEB, evidence=True)
    assert page.result_count == 102 and page.truncated and len(page.rows) == 100
    assert page.handles == tuple(f"bookclub{i}" for i in range(20))
    assert {item["rank"] for item in page.rows} == set(range(1, 101))
    assert page.rows[0]["reason"] == "LIMIT"
    assert page.rows[-1] == {"rank": 100, "reason": "LIMIT", "url": "https://t.me/bookclub97"}
    selected = [api.public_handle(i["url"]) for i in page.rows if i["reason"] == "CANDIDATE"]
    assert tuple(selected) == page.handles


async def test_uninspected_rows_cannot_invalidate_a_full_set_of_direct_hits():
    rows = [{"url": f"https://t.me/books{i}"} for i in range(20)] + [None]
    page = await _search(_response(rows), evidence=True)
    assert len(page.handles) == 20 and page.rows[-1] == {"rank": 21, "reason": "LIMIT"}


def test_evidence_url_revalidation_rejects_any_noncanonical_or_private_input():
    assert api.public_handle("https://t.me/s/books/123") == "books"
    assert api.public_handle("https://t.me/" + "a" * 32 + "/" + "1" * 15) == "a" * 32
    for url in (None, {}, "https://t.me/userbot", "https://telegram.me/books", "https://t.me/Books",
                "https://t.me/books?foo", "https://t.me/books/", "https://t.me/books#secret",
                "https://t.me/+private", "https://t.me/c/123/456", "https://t.me/share",
                "https://t.me.evil.org/books", "https://t.me/books/12?comment=25"):
        assert api.public_handle(url) is None


def test_operator_evidence_distinguishes_external_hits_without_changing_site_or_web_selection():
    hits = [
        {"url": "https://forum.example/books", "content": "See https://t.me/BookOne"},
        {"url": "https://forum.example/books", "content": "See https://t.me/+hidden"},
        {"url": "https://forum.example/books", "content": "See https://other.example/books"},
        {"url": "https://forum.example/books", "content": "See https://t.me/BookBot"},
        {"url": "https://forum.example/books", "content": "See https://t.me/share/url"},
        {"url": "https://forum.example/books"},
        {"url": "https://forum.example/books", "content": "x" * 2049 + " https://t.me/BookOne"},
        {"url": "https://www.bing.com/ck/a?u=hidden", "content": "Book club"},
        {"url": "https://forum.example/out?url=hidden", "content": "Book https://t.me/s/BookTwo/2"},
        {"url": "https://forum.example/books?q=hidden", "content": "Book https://t.me/BookOne"},
    ]
    for web in (False, True):
        unchanged = api._extract({"results": hits}, web=web)
        page = api._extract({"results": hits}, web=web, capture=True)
        assert page.handles == unchanged.handles == (("bookone", "booktwo") if web else ())
        assert page.rows == unchanged.rows and not unchanged.previews
        assert page.result_count == 10 and not page.truncated
        assert [p["snippet_check"] for p in page.previews] == [
            "PUBLIC_LINK", "NONE", "NONE", "NONE", "NONE", "MISSING", "TOO_LONG",
            "NONE", "PUBLIC_LINK", "PUBLIC_LINK",
        ]
        assert [p["rank"] for p in page.previews if p["redirect_hint"]] == [8, 9]
        assert not any(s in str(page.previews) for s in ("BookOne", "BookTwo", "hidden", "?"))
        if not web:
            assert all(r["reason"] == "NOT_TELEGRAM" for r in page.rows)


def test_optional_previews_cannot_discard_valid_results(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("private data")

    monkeypatch.setattr("app.telegram_searxng_preview.preview", broken)
    page = api._extract({"results": [{"url": "https://t.me/BookOne"}]}, web=False, capture=True)
    assert page.handles == ("bookone",) and not page.previews
