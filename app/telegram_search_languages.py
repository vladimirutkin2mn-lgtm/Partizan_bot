"""Build short Telegram topics from an explicit language selection, without a translator."""

import re
from collections.abc import Mapping

_SURFACES = {
    "ru": ("чат", "канал", "сообщество"),
    "en": ("chat", "channel", "community"),
}
_PREFIX = re.compile(r"^(?:promoted\s+asset|product|offer|продукт|оффер)\s*:\s*", re.I)
_WORD = {
    "en": re.compile(r"[A-Za-z0-9]+"),
    "ru": re.compile(r"[А-Яа-яЁё0-9]+"),
}
_ACRONYM = re.compile(r"[A-Z][A-Z0-9]{1,5}")
# Reject the whole source field on contact data, credentials, prompt material or
# instructions. In particular, do not extract apparently safe pieces from a URL.
_UNSAFE = re.compile(
    r"\b(?:https?|www|url|link|invite|session|password|passcode|key|token|secret|bearer|auth|"
    r"credentials|cookie|login|phone|email|otp|sk|ghp|prompt|context|system|instructions?|"
    r"ignore|previous|obvious|generate|write|publish|send|promote|advertise|join|buy|"
    r"subscribe|click|visit|contact|call|follow|парол\w*|токен\w*|ключ\w*|секрет\w*|телефон\w*|"
    r"ссыл\w*|инструкци\w*|игнорируй|напиши|опубликуй|отправь|подпишись|купи|перейди|рекламируй)\b",
    re.I,
)
_BOILERPLATE = re.compile(
    r"\b(?:what the product does|power users?|alternative switchers?|problem solvers?|"
    r"generic tool|manual solution|hypothesis segment|target audience|marketing instructions?|"
    r"текущий спрос|срочная замена|целевая аудитория|переключение тематики)\b",
    re.I,
)
_GENERIC = frozenset("""
    a an of and for the any in on new telegram tg bot chat channel channels community group groups
    product service app promoted asset users people members adults audience segment customers icp
    ru en english russian online public interested looking who
    и в на по для или с о из от телеграм телеграмм бот чат канал группа сообщество аудитория люди
    пользователи взрослые участники подписчики продукт сервис приложение сегмент ищут интересы
""".split())


def _field(record, key):
    return record.get(key) if isinstance(record, Mapping) else getattr(record, key, None)


def search_languages(product) -> tuple[str, ...]:
    """Keep the project order. A missing selection leaves the old planner in charge."""
    values = _field(product, "telegram_search_languages")
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(code for code in values if isinstance(code, str) and code in _SURFACES))


def _words(raw: object, *, brand: bool = False) -> list[str]:
    if not isinstance(raw, str) or len(raw) > 128:
        return []
    text = (_PREFIX.sub("", raw.strip()) if brand else raw.strip()).replace("—", "-").replace("–", "-")
    if (
        not re.fullmatch(r"[a-zA-Zа-яА-ЯёЁ0-9 :\-]+", text)
        or _UNSAFE.search(text)
        or sum(char.isdigit() for char in text) > 3
    ):
        return []
    words = text.replace("-", " ").replace(":", " ").split()
    if any(
        len(word) > 24 or not any(script.fullmatch(word) for script in _WORD.values())
        for word in words
    ):
        return []
    if ":" in text or len(words) > 4 or _BOILERPLATE.search(text):
        # An analyst's sentence may mention a useful international term. Do
        # not send the sentence itself or attempt a word-by-word translation.
        words = [] if brand else [word for word in words if _ACRONYM.fullmatch(word)]
    return [
        word for word in words
        if len(word) > 1 and not word.isdigit() and word.casefold() not in _GENERIC
    ]


def _distinct(words: list[str], limit: int) -> str:
    seen = set()
    result = []
    for word in words:
        if word.casefold() in seen:
            continue
        if len(" ".join([*result, word])) > limit:
            break
        seen.add(word.casefold())
        result.append(word)
    return " ".join(result)


def localized_topics(product, icp, language: str, hint: str | None = None) -> tuple[str, ...]:
    """Return group, channel and adjacent topics or no plan without a usable anchor.

    A Latin brand can be searched in Russian. English searches require an
    English-script brand or topic. Hints cannot supply the anchor by themselves.
    """
    if language not in search_languages(product):
        return ()
    name = _words(_field(product, "name"), brand=True)
    if language == "en":
        name = [word for word in name if _WORD["en"].fullmatch(word)]
    segment = [
        word for word in _words(_field(icp, "title"))
        if _WORD[language].fullmatch(word) or _ACRONYM.fullmatch(word)
    ]
    anchor = _distinct(name + segment, 55)
    if not anchor:
        return ()
    adjacent = anchor
    if isinstance(hint, str) and len(hint) <= 38 and ":" not in hint:
        parts = _words(hint)
        if (
            any(word.casefold() not in anchor.casefold().split() for word in parts)
            and all(_WORD[language].fullmatch(word) for word in hint.replace("-", " ").split())
        ):
            base = _distinct(name or segment, 40)
            adjacent = _distinct(base.split() + parts, 80)
    group, channel, community = _SURFACES[language]
    return f"{anchor} {group}", f"{anchor} {channel}", f"{adjacent} {community}"
