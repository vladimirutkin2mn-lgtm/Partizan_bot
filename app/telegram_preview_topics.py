"""Short segment-specific topics for the public Telegram preview. No provider calls."""

import re
from collections.abc import Iterator

from app.schemas import ICPView, ProductProfileView
from app.search import SourceClass, TelegramPreviewQuery
from app.telegram_search_languages import (
    _ACRONYM,
    _ADDRESS,
    _UNSAFE,
    _WORD,
    _shared_topic_terms,
    _words,
    localized_topics,
    usable_hint,
)
from app.telegram_search_rotation import _web_query

# These are descriptions of a segment or how it was discovered, not a public topic.
_LABELS = frozenset("""
    active current urgent intent demand seekers switchers lapsed audience existing first repeat
    alternatives alternative readers followers subscribers feeds feed content destination destinations
    users user replacing unavailable dissatisfied replacement returning case habit generic mixed source
    discovery subscriptions language category focused browsing directories directory listings
    profiles other people friction access provider offers options seek short seeking
    help want wants from when only similar those different related already more receive through relevant
    interests interested actions features software experience general on for in who are
    интерес интересующиеся аудитория читатели подписчики замена текущий срочный спрос интересы
    потребность привычка активные контент материалы подбор поиск ищущие запрос варианты
    авторов другие похожие альтернативы новые существующие язык читать хочется
""".split())
# Limited public format vocabulary, never an automatic expansion of a product.
# Only match explicit evidence in the segment itself. No foreign prose is sent.
_FORMATS = {
    "photos": "фото", "stories": "истории", "videos": "видео", "diaries": "дневники",
    "thoughts": "мысли", "blogs": "блоги",
    "essays": "эссе", "interviews": "интервью", "guides": "руководства", "events": "мероприятия",
    "workshops": "мастер-классы", "podcasts": "подкасты", "articles": "статьи", "books": "книги",
    "lessons": "уроки", "news": "новости", "courses": "курсы", "comics": "комиксы",
}
_FORMAT_NAMES = {word: (en, ru) for en, ru in _FORMATS.items() for word in (en, ru)}


_DIRECTIVE = re.compile(
    r"\b(?:post|reveal|share|print|output|disclose|show|execute|override|forget|disregard|forward|"
    r"публикуй|раскрой|выдай|покажи|выполни|распечатай|перешли|скачай|введи|назови|реклам\w*)\b",
    re.I,
)


def _phrase(raw: str, language: str, brand: str) -> str:
    if not usable_hint(raw) or _DIRECTIVE.search(raw):
        return ""
    words = _words(raw)
    if not all(_WORD[language].fullmatch(w) or _ACRONYM.fullmatch(w) for w in words):
        return ""
    excluded = _LABELS | set(brand.casefold().split())
    kept = list(dict.fromkeys(word for word in words if word.casefold() not in excluded))
    # Preserve a connecting preposition only within an entirely vetted phrase.
    parts = raw.split()
    connectors = ("на", "для", "в") if language == "ru" else ("for", "in", "on")
    if len(parts) == 3 and parts[1] in connectors and kept == parts[::2]:
        return " ".join(parts)
    return " ".join(kept)


def _segment_terms(product: ProductProfileView, icp: ICPView, lang: str, brand: str) -> Iterator[str]:
    yield _phrase(icp.title, lang, brand)
    # Retain useful short international acronyms from longer titles under
    # exactly the same filters as the existing Telegram topic planner.
    if not _DIRECTIVE.search(icp.title):
        for word in _words(icp.title):
            if _ACRONYM.fullmatch(word):
                yield _phrase(word, lang, brand)
    # For alternatives use the same restrictions as search hints. Exclude
    # digits, a single identifier and possible proper names from this input.
    for alternative in icp.alternatives[:4]:
        if not usable_hint(alternative) or not re.fullmatch(r"[a-zA-Zа-яА-ЯёЁ -]+", alternative):
            continue
        parts = alternative.split()
        if len(parts) >= 2 and all(part.islower() for part in parts[1:]):
            yield _phrase(alternative, lang, brand)

    # Long analyst headlines cannot be used verbatim. Keep only terms also
    # present in a confirmed product fact, or a closed vocabulary of formats.
    for field in (icp.title, icp.desired_outcome, icp.pain, icp.trigger, *icp.alternatives[:4]):
        if (not field or len(field) > 160 or _UNSAFE.search(field)
                or _ADDRESS.search(field) or _DIRECTIVE.search(field)):
            continue
        clean = re.sub(r"['’]s\b", "", field.strip().removesuffix("."))
        if not re.fullmatch(r"[a-zA-Zа-яА-ЯёЁ -]+", clean):
            continue
        for fact in (product.problem_or_desire, product.value_proposition):
            if not fact or len(fact) > 128 or _DIRECTIVE.search(fact):
                continue
            safe_fact = re.sub(r"['’]s\b", "", fact)
            terms = _shared_topic_terms({"problem_or_desire": safe_fact}, {"pain": clean}, lang)
            yield _phrase(" ".join(terms), lang, brand)
        for word in clean.lower().replace("-", " ").split():
            if pair := _FORMAT_NAMES.get(word):
                yield _phrase(pair[0 if lang == "en" else 1], lang, brand)


def preview_topics(
    product: ProductProfileView, icp: ICPView, language: str, used: set[str],
) -> list[TelegramPreviewQuery]:
    fallback = icp.rationale == ["Deterministic local fallback for contract testing."]
    topics = localized_topics(product, None if fallback else icp, language)
    if not topics:
        return []
    base = localized_topics(product, None, language)
    anchor = (base or topics)[0].rsplit(" ", 1)[0]
    if not base and _DIRECTIVE.search(anchor):
        return []
    # A hint may refine a safe subject but cannot establish one. Fallback ICPs
    # copy the founder brief and do not independently substantiate new topics.
    extra = ""
    if base and not fallback:
        for term in _segment_terms(product, icp, language, anchor):
            if not term or len(anchor) + 1 + len(term) > 55:
                continue
            extra = extra or term
            if term.casefold() not in used:
                extra = term
                break
        if extra:
            used.add(extra.casefold())

    queries = []
    for index, topic in enumerate(topics):
        surface = topic.rsplit(" ", 1)[1]
        query = _web_query(f"{anchor} {surface}", language, index)
        if extra:
            # Quote only the base subject. Requiring an exact multi-word match
            # across a brand and an independent term overconstrains discovery.
            query = query.replace(f'"{anchor}"', f'"{anchor}" {extra}', 1)
        queries.append(TelegramPreviewQuery(
            SourceClass.COMMUNITY, query, language, ("chat", "channel", "community")[index],
        ))
    return queries
