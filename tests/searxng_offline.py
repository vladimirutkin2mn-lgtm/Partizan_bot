"""Run inside the pinned image on CI's internal network. No HTTP to a live provider."""

import html
import os
import secrets
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit

import curl_cffi

calls = []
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
        page = (
            '<div class="zMzFAb"><a href="https://t.me/s/sample_books/2" class="fuLhoc">'
            '<span class="CVA68e">Books</span></a></div>'
        )
    response.content = f"<html><body>{page}</body></html>".encode()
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
    path = "/partizan/google-compare"
    form = {"q": phrase, "language": "en", "pageno": "1", "engines": "google", "format": "json"}
    assert client.post("/search", data=form).status_code == 400
    processor = service.PROCESSORS.pop("google")
    assert client.post(path, data=form).status_code == 503
    service.PROCESSORS["google"] = processor
    assert not calls
    page = client.post(path, data=form).get_json()
    assert page["query"] == phrase and page["results"][0]["engine"] == "google"
    assert calls == [("www.google.com", phrase)]
    bing = {**form, "engines": "bing"}
    traced = client.post("/search", data={**bing, "engine_data-bing-trace": "1"}).get_json()
    assert traced["bing_trace"] == {
        "request_q": "SAME", "page_q": "SAME", "http_status": 200,
        "correction": False, "html_tme": 2, "parsed_tme": 1,
    }
    assert "bing_trace" not in client.post("/search", data=bing).get_json()
    assert calls[1:] == [("www.bing.com", phrase)] * 2
    # A partial page or redirect is not an empty search. Never follow it.
    status = 307
    partial = client.post(path, data=form).get_json()
    assert partial["unresponsive_engines"] and not partial["results"]
    assert calls[3:] == [("www.google.com", phrase)]
    status = 200
    disconnect = True
    failed = client.post(path, data=form).get_json()
    assert failed["unresponsive_engines"] and not failed["results"]
    assert calls[4:] == [("www.google.com", phrase)]
    print("Offline transport and selection checks passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as cache:
        os.environ["SEARXNG_CACHE_PATH"] = cache
        check()
