"""Run inside the pinned image on CI's internal network. No HTTP to a live provider."""

import html
import os
import secrets
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit

import curl_cffi

calls = []
google_params = []
disconnect = False
status = 200


async def simulated(self, method, url, **kwargs):
    from searx.extended_types import SXNG_Response
    from searx.network.network import CurlConnectionError

    parts = urlsplit(url)
    query = parse_qs(parts.query)["q"][0]
    calls.append((parts.hostname, query))
    assert method == "GET" and parts.path == "/search" and not kwargs["allow_redirects"]
    if disconnect:
        raise CurlConnectionError("synthetic disconnect")
    response = SXNG_Response()
    response.url = url
    response.status_code = status
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    if parts.hostname == "www.bing.com":
        page = (
            f'<input id="sb_form_q" value="{html.escape(query)}"/><ol id="b_results">'
            '<li class="b_algo"><h2><a href="https://t.me/s/sample_books/1">Books</a></h2>'
            '<p>Excerpt</p></li></ol><a href="https://t.me/hiddenbooks">alt</a>'
        )
    else:
        assert parts.hostname == "www.google.com"
        google_params.append(parse_qs(parts.query, keep_blank_values=True))
        page = (
            f'<textarea name="q">{html.escape(query)}</textarea>'
            '<div class="zMzFAb"><a href="https://t.me/s/sample_books/2" class="fuLhoc">'
            '<span class="CVA68e">Books</span></a></div>'
            '<div class="zMzFAb"><a href="/url?q=https%3A%2F%2Ft.me%2Fmore_books" class="fuLhoc">'
            '<span class="CVA68e">More books</span></a></div>'
            '<div class="zMzFAb"><a href="https://t.me/notitle" class="fuLhoc">No title</a></div>'
            '<a href="https://t.me/outside">Outside</a>'
            '<table class="HExoMb"><tr><td><a class="ZWRArf">Suggestion</a></td></tr></table>'
        )
        if query == 'site:t.me/s/ "Nested"':
            page = (
                '<div class="zMzFAb"><a href="https://example.org/?q=https%3A%2F%2Ft.me%2Fnestedbooks" '
                'class="fuLhoc"><span class="CVA68e">Nested books</span></a></div>'
            )
        if query == 'site:t.me/s/ "Wrapped"':
            page = "".join(
                f'<div class="zMzFAb"><a href="/url?url=https%3A%2F%2Ft.me%2Fbooks{i}" class="fuLhoc">'
                f'<span class="CVA68e">Books {i}</span></a>'
                f'<span class="FrIlee"><span class="fYyStc">Review {i}</span></span></div>'
                for i in range(10)
            )
    response.content = f"<html><body>{page}</body></html>".encode()
    if parts.hostname == "www.google.com" and query == 'site:t.me/s/ "Книги"':
        # The pinned Google parser accepts this declaration, SXNG_Response.html() does not.
        response.content = b'<?xml version="1.0" encoding="utf-8"?>' + response.content
    return response


def deny(*args, **kwargs):
    raise AssertionError("Real network forbidden")


def check():
    global disconnect, status
    sys.path[:0] = ["/etc/searxng", "/usr/local/searxng"]
    os.environ["SEARXNG_SECRET"] = secrets.token_hex(32)
    curl_cffi.AsyncSession.request = simulated
    curl_cffi.Session.request = deny
    curl_cffi.Curl.perform = deny
    curl_cffi.AsyncCurl.add_handle = deny

    import partizan_wsgi as service

    client = service.app.test_client()
    phrase = 'site:t.me/s/ "Books and Reading"'
    path = "/partizan/google-compare-no-lr"
    form = {"q": phrase, "language": "en", "pageno": "1", "engines": "google", "format": "json"}
    assert client.get("/config").headers["X-Partizan-Google-Trace"] == "1"
    assert client.post("/search", data=form).status_code == 400
    assert client.post("/partizan/google-compare", data=form).status_code == 404
    processor = service.PROCESSORS.pop("google")
    assert client.post(path, data=form).status_code == 503
    service.PROCESSORS["google"] = processor
    assert not calls
    russian = 'site:t.me/s/ "Книги"'
    for language, text in (("en", phrase), ("ru", russian)):
        page = client.post(path, data={**form, "language": language, "q": text}).get_json()
        assert page["query"] == text and page["results"][0]["engine"] == "google"
        assert {r["url"] for r in page["results"]} == {"https://t.me/s/sample_books/2", "https://t.me/more_books"}
        params = google_params[-1]
        assert params["q"] == [text] and params["hl"] == [language] and "lr" not in params
        assert params["adtest"] == ["on", "preview"] and "start" not in params
        assert page["google_trace"] == {
            "request_q": "SAME", "page_q": "SAME", "http_status": 200, "lr_present": False, "hl": language,
            "html_status": "OK",
            "html_tme": 4, "html_card_tme": 3, "parsed_count": 2, "parsed_tme": 2,
            "origins": ["DIRECT" if row["url"].endswith("/2") else "GOOGLE" for row in page["results"]],
        }
        assert "bing_trace" not in page
    assert calls == [("www.google.com", phrase), ("www.google.com", russian)]
    bing = {**form, "engines": "bing"}
    traced = client.post("/search", data={**bing, "engine_data-bing-trace": "1"}).get_json()
    assert traced["bing_trace"] == {
        "request_q": "SAME", "page_q": "SAME", "http_status": 200,
        "correction": False, "html_tme": 2, "parsed_tme": 1,
    }
    assert "bing_trace" not in client.post("/search", data=bing).get_json()
    assert "google_trace" not in traced and calls[2:] == [("www.bing.com", phrase)] * 2
    # The pinned parser unwraps q even on unrelated domains.
    nested = 'site:t.me/s/ "Nested"'
    page = client.post(path, data={**form, "q": nested}).get_json()
    assert calls[4:] == [("www.google.com", nested)]
    assert page["results"][0]["url"] == "https://t.me/nestedbooks"
    trace = page["google_trace"]
    assert trace["html_status"] == "OK"
    assert trace["html_tme"] == trace["html_card_tme"] == 0 and trace["parsed_tme"] == 1
    assert trace["origins"] == ["QUERY"]
    # Unlike q, url survives in a relative path. SearXNG supplies a scheme, but no host.
    wrapped = 'site:t.me/s/ "Wrapped"'
    page = client.post(path, data={**form, "q": wrapped}).get_json()
    assert calls[5:] == [("www.google.com", wrapped)]
    assert [(r["url"], r["title"], r["content"]) for r in page["results"]] == [
        (f"http:///url?url=https%3A%2F%2Ft.me%2Fbooks{i}", f"Books {i}", f"Review {i}") for i in range(10)
    ]
    trace = page["google_trace"]
    assert trace["html_status"] == "OK" and trace["parsed_count"] == 10
    assert trace["html_tme"] == trace["html_card_tme"] == trace["parsed_tme"] == 0
    # A partial page or redirect is not an empty search. Never follow it.
    status = 307
    partial = client.post(path, data=form).get_json()
    assert partial["unresponsive_engines"] and not partial["results"]
    assert partial["google_trace"]["http_status"] == 307 and "html_tme" not in partial["google_trace"]
    assert calls[6:] == [("www.google.com", phrase)]
    status = 200
    disconnect = True
    failed = client.post(path, data=form).get_json()
    assert failed["unresponsive_engines"] and not failed["results"]
    assert "google_trace" not in failed and calls[7:] == [("www.google.com", phrase)]
    print("Offline transport and selection checks passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as cache:
        os.environ["SEARXNG_CACHE_PATH"] = cache
        check()
