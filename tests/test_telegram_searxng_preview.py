"""Synthetic operator excerpts. No pages are opened and no searches are made."""

import pytest

from app.telegram_searxng_preview import preview


def test_preview_external_keeps_position_and_plain_description_only():
    row = {
        "url": "https://Forum.example/books/42?token=private#fragment",
        "title": "  <b>Пример</b> 1\n",
        "content": "Книги &amp; новости <script>private</script>\tиз клуба",
        "rank": 99, "reason": "RESERVED", "headers": {"secret": "private"},
    }
    clean = preview(row, 2)
    assert clean == {
        "rank": 2, "url": "https://forum.example/books/42", "title": "Пример 1",
        "snippet": "Книги & новости из клуба",
    }
    assert preview(clean, 2) == clean
    assert row["rank"] == 99


def test_public_telegram_has_canonical_url_and_no_links_contacts_or_secrets_in_text():
    row = {
        "url": "https://telegram.me/s/READERS/12?only=1#private",
        "title": "Books &#64;private contact@example.test +7 (999) 222-33-44",
        "content": (
            "Welcome! https://t.me/+private t.me/joinchat/private "
            "tg://resolve?domain=private https://example.org/private "
            "token=private <a href='private'>now</a> \u202e\u001b\x00 "
            "Authorization: Bearer private &amp;#64;private private.example "
            "&amp;lt;script&amp;gt;private&amp;lt;/script&amp;gt;"
        ),
    }
    clean = preview(row, 1)
    assert clean["url"] == "https://t.me/s/readers/12"
    assert "Books" in clean["title"] and "Welcome!" in clean["snippet"]
    for marker in ("private", "contact@", "999", "<", "token=", "\u202e", "\x00", "\u001b"):
        assert marker not in str(clean)
    assert preview(clean, 1) == clean


@pytest.mark.parametrize("url", [
    None, {}, "", 2, False, "//forum.test", "http://forum.test/", "https://user:pass@forum.test/",
    "https://forum.test:8443/path", "https://forum.test/%2binvite", "https://forum.test/token/private",
    "https://forum.test/r/0123456789abcdef", "https://forum.test/abc%3Fkey%3Dprivate",
    "https://forum.test/../books", "https://forum.test/unsafe\ntext", "https://[",
    "https://forum.test/" + "a" * 3000, "https://forum.test/%00", "https://t.me/+invite",
    "https://t.me/joinchat/invite", "https://t.me/c/123/456", "https://t.me/BookBot",
    "https://t.me/books?start=private", "https://t.me/share/url", "https://t.me.evil.test/books",
    "https://subdomain.tgstat.example/page", "https://127.0.0.1/path", "javascript:private",
    "https://telegram.dog/secret_bot", "https://chat.whatsapp.com/code", "https://discord.gg/code",
])
def test_invalid_private_and_unsafe_results_only_retain_their_position(url):
    assert preview({"url": url, "title": "private", "content": "private"}, 4) == {"rank": 4}


def test_missing_fields_and_large_text_are_bounded_and_rechecked():
    assert preview(None, 1) == {"rank": 1}
    url = "https://example.test/"
    assert preview({"url": url, "title": [1], "content": False}, 2) == {"rank": 2, "url": url}
    out = preview({"url": url, "title": "Б" * 201, "content": "x" * 10000}, 3)
    assert out == {"rank": 3, "url": url, "title": "Б" * 200, "snippet": "x" * 500, "shortened": True}
    assert preview(out, 3) == out
    clean = preview({**out, "title": "<b>Книги</b>", "snippet": "t.me/+private"}, 3)
    assert clean["title"] == "Книги" and "private" not in str(clean)


def test_highlighting_does_not_split_invite_codes_and_ordinary_paths_remain_visible():
    url = "https://forum.example/r/books/20261226/Book%20one/9780000000000"
    row = {
        "url": url + "?secret=private", "title": "A <b>book</b>",
        "content": "See https://t.me/+<b>ABCDXYZ</b> and t.<em>me/joinchat/</em>ABCDXYZ",
    }
    item = preview(row, 1)
    assert item["url"] == url and item["title"] == "A book"
    assert "ABCDXYZ" not in str(item) and "private" not in str(item)
    assert preview(item, 1) == item


@pytest.mark.parametrize("path", [
    "contact/79995550000", "news/sk-DEMO-CODE", "news/ghp_fakeexample", "user/7-999-555-00-00",
    "phone/79995550000", "contact/%37%39%39%39%35%35%35%30%30%30%30",
])
def test_contacts_and_keys_are_removed_from_paths_on_capture_and_read(path):
    for key in ("content", "snippet"):
        row = {"url": "https://forum.example/" + path, "title": "Hidden", key: "Hidden"}
        assert preview(row, 1) == {"rank": 1}
