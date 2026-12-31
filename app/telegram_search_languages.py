"""Build short Telegram topics for default and explicitly selected search languages."""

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
_COMPOUND_NAME = re.compile(r"[A-Z][a-z]+(?:[A-Z][a-z]+)+")
# Reject the whole source field on contact data, credentials, prompt material or
# instructions. In particular, do not extract apparently safe pieces from a URL.
_UNSAFE = re.compile(
    r"\b(?:https?|www|url|link|invite|session|password|passcode|key|token|secret|bearer|auth|"
    r"credentials|cookie|login|phone|email|otp|sk|ghp|prompt|context|system|instructions?|"
    r"private|confidential|internal|приватн\w*|конфиденциал\w*|личн(?:ые|ых|ая|ую)|"
    r"ignore|previous|obvious|generate|write|publish|send|promote|advertise|join|buy|"
    r"subscribe|click|visit|contact|call|follow|парол\w*|токен\w*|ключ\w*|секрет\w*|телефон\w*|"
    r"ссыл\w*|инструкци\w*|игнорируй|напиши|опубликуй|отправь|подпишись|купи|перейди|рекламируй)\b",
    re.I,
)
_BOILERPLATE = re.compile(
    r"\b(?:what the product does|power users?|alternative switchers?|problem solvers?|"
    r"generic tool|manual solution|hypothesis segment|target audience|marketing instructions?|"
    r"price[- ](?:sensitive|switchers?)|early adopters?|high[- ]intent|alternative seekers?|"
    r"outcome-maximizing buyers|convenience-first users|category enthusiasts|repeat habit builders|"
    r"budget-conscious testers|community-led discoverers|lapsed category users|premium experience seekers|"
    r"pain points?|customer segments?|switchers?|sales funnel|audience hypothesis|"
    r"word of mouth|сарафанное радио|"
    r"ценов\w* переключател\w*|переключател\w*|сегмент\w*|горячий спрос|ранние последователи|"
    r"текущий спрос|срочная замена|целевая аудитория|переключение тематики)\b",
    re.I,
)
# A venue address and an internal label are not audience vocabulary. Discard
# the entire field rather than salvaging pieces of an address as keywords.
_ADDRESS = re.compile(
    r"\b(?:avenue|boulevard|suite|postcode|address|адрес|улица|ул|проспект|"
    r"переулок|набережная|шоссе|слобода|корпус|строение)\b|\b(?:street|road)$|\b\d+(?:[а-яa-z]\d*)?\b",
    re.I,
)
_GENERIC = frozenset("""
    a an of and for the any in on new telegram tg bot chat channel channels community group groups
    product service app promoted asset users people members adults audience segment customers icp
    ru en english russian online public interested looking who kpi cpa cac
    want wants need needs when feel feels their find them about have with they that this which
    around problem solution solutions generic manual alternative product value unknown private
    хотят хочет найти нужно нужен могут может чтобы когда быть свой свои русском английском
    обсуждать обсуждение желающие интересующиеся своими сейчас которые активные
    и в на по для или с о из от телеграм телеграмм бот чат канал группа сообщество аудитория люди
    пользователи взрослые участники подписчики продукт сервис приложение сегмент ищут интересы
""".split())


# ICP alternatives sometimes describe the way a person finds a group. Keep
# a topic such as "book recommendations", but skip a referral method on its own.
_DISCOVERY_METHODS = frozenset("""
    рекомендация рекомендации рекомендациям рекомендаций советы совету советам отзывы отзывам поиск
    переход переходы переходить переходят просмотр просмотры посещение посещения посещают
    recommendation recommendations recommended referral referrals reviews searching search
    browse browsing visits visiting navigation
""".split())
_DISCOVERY_WORDS = _DISCOVERY_METHODS | frozenset("""
    других другие знакомых знакомые друзей подписчиков участников пользователей людей
    похожие похожих каналы каналов групп группы чаты чатов сообществ сообщества
    ручной самостоятельно самостоятельный через тематические тематических профильные профильных
    тематическим профильным сайт сайты сайтов сайтам форум форумы форумов форумам
    ресурс ресурсы ресурсов ресурсам площадки площадок площадкам группам каналам
    страницы страниц каталоги каталогов веб интернет интернете теме
    by from to through other friends subscribers subscriber participants similar communities chats manually
    niche topical thematic related relevant web site sites website websites forum forums pages
    resources platforms directories
""".split())


def _analyst_label(text: str) -> bool:
    return bool(_BOILERPLATE.search(text) or _BOILERPLATE.search(" ".join(text.replace("-", " ").split())))


def _field(record, key):
    return record.get(key) if isinstance(record, Mapping) else getattr(record, key, None)


def search_languages(product) -> tuple[str, ...]:
    """Keep the project order. An empty selection does not authorize a change of search languages."""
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
        or _ADDRESS.search(text)
        or sum(char.isdigit() for char in text) > 3
    ):
        return []
    words = text.replace("-", " ").replace(":", " ").split()
    if any(
        len(word) > 24 or not any(script.fullmatch(word) for script in _WORD.values())
        for word in words
    ):
        return []
    if ":" in text or len(words) > 4 or _analyst_label(text):
        # An analyst's sentence may mention a useful international term. Do
        # not send the sentence itself or attempt a word-by-word translation.
        words = [] if brand else [word for word in words if _ACRONYM.fullmatch(word)]
    terms = [
        word for word in words
        if len(word) > 1 and not word.isdigit() and word.casefold() not in _GENERIC
    ]
    vocabulary = {word.casefold() for word in terms}
    if not brand and vocabulary & _DISCOVERY_METHODS and vocabulary <= _DISCOVERY_WORDS:
        return []
    return terms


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


def default_topic_language(product, icp) -> str:
    """Choose the product's existing language, or infer a script when unspecified."""
    declared = str(_field(product, "language") or "").strip().lower()
    if re.match(r"^(?:ru\b|russian\b|рус)", declared):
        return "ru"
    if re.match(r"^(?:en\b|english\b|англ)", declared):
        return "en"
    for field in (_field(product, "name"), _field(icp, "title"), _field(product, "known_audience")):
        if re.search("[А-Яа-яЁё]", str(field or "")):
            return "ru"
    return "en"


def usable_hint(hint: object) -> bool:
    """Only a short topical phrase may enter the queue of related searches."""
    return (
        isinstance(hint, str) and len(hint) <= 38 and ":" not in hint
        and len(hint.replace("-", " ").split()) <= 4
        and not _analyst_label(hint) and bool(_words(hint))
    )


def _shared_topic_terms(product, icp, language):
    """Retain a short subject when an analyst label contains no actual topic."""
    def terms(raw):
        if not isinstance(raw, str) or len(raw) > 128:
            return []
        clean = raw.strip().removesuffix(".")
        if (
            not re.fullmatch(r"[a-zA-Zа-яА-ЯёЁ -]+", clean)
            or _UNSAFE.search(clean) or _ADDRESS.search(clean) or _analyst_label(clean)
            or re.search(r"\b(?:private|confidential|internal|личн\w*|приватн\w*)\b", clean, re.I)
        ):
            return []
        return [
            word for word in clean.replace("-", " ").casefold().split()
            if 4 <= len(word) <= 22 and _WORD[language].fullmatch(word)
            and word not in _GENERIC and word not in _DISCOVERY_WORDS
        ]

    audience = set(terms(_field(icp, "pain")))
    shared = dict.fromkeys(word for word in terms(_field(product, "problem_or_desire")) if word in audience)
    return list(shared)[:2]


def localized_topics(product, icp, language: str, hint: str | None = None) -> tuple[str, ...]:
    """Return group, channel and adjacent topics or no plan without a usable anchor.

    A Latin brand can be searched in Russian. English searches require an
    English-script brand or topic. Hints cannot supply the anchor by themselves.
    """
    if language not in (search_languages(product) or (default_topic_language(product, icp),)):
        return ()
    name = _words(_field(product, "name"), brand=True)
    if language == "en":
        name = [word for word in name if _WORD["en"].fullmatch(word)]
    segment = [
        word for word in _words(_field(icp, "title"))
        if _WORD[language].fullmatch(word) or _ACRONYM.fullmatch(word)
    ]
    # A single compound name can identify a Russian-language topic even
    # when the product has a generic name. Never copy foreign prose.
    if language == "ru" and not (name or segment):
        title = _field(icp, "title")
        if isinstance(title, str) and _COMPOUND_NAME.fullmatch(title.strip()):
            segment = _words(title)
    if name and not segment:
        segment = _shared_topic_terms(product, icp, language)
    anchor = _distinct(name + segment, 55)
    if not anchor:
        return ()
    adjacent = anchor
    if hint and usable_hint(hint):
        parts = _words(hint)
        if (
            any(word.casefold() not in anchor.casefold().split() for word in parts)
            and all(_WORD[language].fullmatch(word) for word in hint.replace("-", " ").split())
        ):
            base = _distinct(name or segment, 40)
            # Preserve the actual phrase in the diagnostic trail. Do not label
            # a truncated, duplicate or translated phrase as an attempted search.
            if not ({word.casefold() for word in hint.split()} & set(base.casefold().split())):
                adjacent = f"{base} {hint}"
    group, channel, community = _SURFACES[language]
    return f"{anchor} {group}", f"{anchor} {channel}", f"{adjacent} {community}"
