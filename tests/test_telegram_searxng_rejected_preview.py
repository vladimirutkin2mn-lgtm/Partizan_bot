"""The closed Google report can describe a rejected hit without keeping its address."""

import pytest

from app.telegram_searxng_client import _extract
from app.telegram_searxng_preview import preview, rejected_preview


def test_rejected_excerpt_has_no_dependency_on_a_usable_url():
    row = {
        "rank": 19, "url": "http:///url?url=https://t.me/s/CodeCoach#private",
        "title": " <b>Клуб</b> Python\n", "content": "Книги &amp; новости <script>hidden</script>\tиз клуба",
        "redirect_hint": True, "headers": {"token": "hidden"}, "reason": "NEW",
    }
    clean = rejected_preview(row, 2)
    assert clean == {"rank": 2, "title": "Клуб Python", "snippet": "Книги & новости из клуба"}
    assert rejected_preview(clean, 2) == clean
    assert preview(row, 2) == {"rank": 2}


def test_keep_sentences_and_useful_text_around_an_invite():
    clean = rejected_preview({"title": "Книги 1", "content": "Глава 1 https://t.me/+hiddenlink"}, 1)
    assert clean == {"rank": 1, "title": "Книги 1", "snippet": "Глава 1 [REDACTED]"}
    for text in ("Книги. Новые обзоры в пятницу.", "Python. New weekly reviews."):
        assert rejected_preview({"content": text}, 2) == {"rank": 2, "snippet": text}


@pytest.mark.parametrize("url", [
    "http://t.me/+hidden", "http://t.me/joinchat/hidden", "http://t.me/c/123/456",
    "//t.me/samplebot", "http://t.me/share/url", "http://t.me/sample?start=hidden",
    "http:///url?url=https%3A%2F%2Ft.me%2F%2Bhidden", "tg://join?invite=hidden",
    "/url?url=https%253A%252F%252Ftelegram.me%252Fjoinchat%252Fhidden", "tg://resolve?domain=samplebot",
])
def test_rejected_invites_services_and_bots_retain_only_the_reason(url):
    row = {"url": url, "title": "Книжный клуб", "content": "Review"}
    page = _extract({"results": [row]}, web=False, capture=True, google=True)
    assert page.rows[0]["reason"] == "INVALID" and page.rows[0]["url_issue"]
    assert page.previews == [{"rank": 1}] and not page.handles


@pytest.mark.parametrize("field", ["content", "snippet"])
def test_rejected_excerpt_masks_contacts_before_storage_and_on_read(field):
    row = {
        "title": "Новости &#64;hidden +7 (999) 222-33-44",
        field: "Обзор https://t.<em>me/+</em>hidden t.me/joinchat/hidden hidden@example.org",
    }
    clean = rejected_preview(row, 1)
    assert "Новости" in clean["title"] and "Обзор" in clean["snippet"]
    assert all(key not in str(clean) for key in ("hidden", "999", "t.me", "@", "+", "http"))
    assert rejected_preview(clean, 1) == clean


@pytest.mark.parametrize("value", [
    "Private secret", "authori<b>zation</b>: Bearer hidden", "password hidden",
    "token=hidden", "session\u200b_id hidden", "api-key hidden", "sk-hidden", "cookie: id=hidden",
    "xyUkPOX8ZaMqfKe_LPmTzQ", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.hidden",
    "&#64; hidden", "＠hidden", "t。me/＋hidden", "t. me/+ hidden", "t.me/+<b> hidden</b>",
    "a%2540hidden", "joinchat hidden", "+hidden", "javascript:hidden", "tg:resolve?domain=hidden",
    "hidden . com", "https: //t.me/hidden", "my_secret_code", "hidden" * 1000,
    "Клуб 8–999–111–22–33", "Клуб 8‑999‑111‑22‑33", "Связь 8 · 999 · 111 · 22 · 33",
    "пароль: hidden", "Код доступа 1234", "pwd: hidden", "ключ API hidden", "токен: hidden",
    "Пин-код 4321", "доступ по коду 4321", "код подтверждения 1234", "парол&#1100;: hidden",
    "access code 1234", "passcode 4321", "otp: 1234", "t. me hidden", "tg : hidden",
    "//hidden", "/url?url=hidden", "https:\\\\hidden", "127.0.0.1", "&amp;lt;script&amp;gt;hidden",
    "\u202e\u001bhidden\x00@example.com", "invite: hidden",
])
def test_suspicious_text_never_appears_on_either_pass(value):
    for field in ("title", "content", "snippet"):
        clean = rejected_preview({field: value}, 1)
        assert clean.get("title", "") in ("", "[REDACTED]")
        assert clean.get("snippet", "") in ("", "[REDACTED]")
        assert rejected_preview(clean, 1) == clean


def test_safe_fields_are_independent_bounded_and_stable():
    assert rejected_preview(None, 1) == {"rank": 1}
    assert rejected_preview({"title": [], "snippet": True}, 3) == {"rank": 3}
    assert rejected_preview({"title": "Клуб", "content": "private secret"}, 2) == {
        "rank": 2, "title": "Клуб",
    }
    clean = rejected_preview({"title": "Book " * 42, "content": "Книга " * 99}, 1)
    assert len(clean["title"]) == 199 and len(clean["snippet"]) == 500 and clean["shortened"]
    assert rejected_preview(clean, 1) == clean
