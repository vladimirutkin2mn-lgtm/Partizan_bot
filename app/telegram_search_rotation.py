"""Language selection for discovery only. No publishing or audience decisions here."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import zip_longest

from app.distribution_types import DistributionPlatform, OpportunityKind
from app.platform_discovery import PlatformDiscoveryRequest
from app.search import DiscoveryQuery, SourceClass
from app.telegram_search_languages import default_topic_language, localized_topics, search_languages


@dataclass(frozen=True, slots=True)
class LanguageRequest(PlatformDiscoveryRequest):
    query_language: str = ""


_LANGUAGE_NAMES = {"en": "English", "ru": "русский"}
_KINDS = (OpportunityKind.GROUP, OpportunityKind.CHANNEL, OpportunityKind.CHANNEL)
# A conservative signal from observed writing, independent of the language of
# the query, account, username or title. Latin script alone is not English.
_COMMON_WORDS = {
    "en": frozenset(
        "a an the this that for and to or of your our in at on we you is are have with "
        "will here can be from about how what which when who if do not all please".split()
    ),
    "ru": frozenset(
        "и не но или это на у в от о по во для мы наши я вы как что когда где кто чтобы "
        "с к из об будет есть при да если можно вам всех все уже до без еще ещё только".split()
    ),
}


def text_language(text: str) -> str | None:
    """Abstain on short, mixed or unsupported text. Never infer posting rights."""
    cleaned = re.sub(r"(?:https?://|www\.|t\.me/|@|#)\S+", " ", text[:4000], flags=re.I)
    tokens = re.findall(r"[^\W\d_]+", cleaned.casefold())
    if len(tokens) < 6:
        return None
    words = set(tokens)
    for code, pattern in (("en", "[a-z]+"), ("ru", "[а-яё]+")):
        if len(words & _COMMON_WORDS[code]) >= 2 and (
            sum(bool(re.fullmatch(pattern, token)) for token in tokens) * 5 >= 4 * len(tokens)
        ):
            return code
    return None


def _fresh(value, now, window):
    try:
        stamp = datetime.fromisoformat(str(value))
        return stamp.tzinfo is not None and timedelta(0) <= now - stamp <= window
    except (TypeError, ValueError, OverflowError):
        return False


def saved_language_coverage(languages, registered, *, now=None):
    """Count distinct, recently observed peers in the existing qualified set."""
    now = now or datetime.now(UTC)
    peers = {}
    for candidate in registered:
        meta = candidate.metadata
        peer = meta.get("telegram_entity_id")
        if (
            type(peer) is not int or peer <= 0
            or not _fresh(meta.get("source_checked_at"), now, timedelta(minutes=30))
        ):
            continue
        messages = [
            item for item in meta.get("recent_context") or ()
            if isinstance(item, dict) and type(item.get("message_id")) is int
        ]
        newest = max(messages, key=lambda item: item["message_id"], default={})
        if not _fresh(newest.get("published_at"), now, timedelta(days=14)):
            continue
        language = text_language(str(newest.get("text") or ""))
        if language in languages:
            peers.setdefault(peer, set()).add(language)
    return {lang: sum(found == {lang} for found in peers.values()) for lang in languages}


def assert_language_selection(store, product):
    """A settings-only edit leaves the semantic product revision intact."""
    current = store.get("product_intake", str(product.id))
    languages = search_languages(product)
    if current and search_languages(current.get("product")) != languages:
        raise ValueError("PRODUCT_CHANGED_DURING_ANALYSIS")
    return languages


def _web_query(topic, language, kind):
    # Bias discovery toward addressable public communities. Search providers
    # may ignore exclusions, so the invite and access checks are still required.
    anchor, surface = topic.rsplit(" ", 1)
    channel = "Telegram " if kind == 1 else ""
    return (
        f'site:t.me "{anchor}" {channel}{surface} {_LANGUAGE_NAMES[language]} '
        '-inurl:joinchat -inurl:%2B'
    )


def localized_requests(product, icp, language, *, hints=()):
    language = language or default_topic_language(product, icp)
    topics = localized_topics(product, icp, language)
    if not topics:
        return []
    pairs = [(i, topic, None) for i, topic in enumerate(topics)] if not hints else []
    for hint in hints:
        variant = localized_topics(product, icp, language, hint)
        if variant and variant != topics:
            pairs.append((2, variant[2], hint))
    return [
        (LanguageRequest(
            platform=DistributionPlatform.TELEGRAM,
            kind=_KINDS[i],
            topic=topic,
            query_language=language,
            discovery_query=DiscoveryQuery(
                SourceClass.COMMUNITY, _web_query(topic, language, i)
            ),
        ), hint)
        for i, topic, hint in pairs
    ]


def native_requests(pairs):
    """Let Telegram match titles without a literal chat/channel suffix.

    Derive the short form only from the existing localized base plan, after
    language and topic validation. Hints must retain their exact attribution.
    The adapter still chooses a single query, sharing its history across languages.
    """
    if tuple(request.kind for request, _ in pairs) != _KINDS or any(hint for _, hint in pairs):
        return pairs
    first = pairs[0][0]
    anchor = (first.topic or "").rpartition(" ")[0]
    if len(anchor) < 3:
        return pairs
    short = replace(first, topic=anchor, discovery_query=DiscoveryQuery(SourceClass.COMMUNITY, anchor))
    return [pairs[0], (short, None), *pairs[1:]]


def web_requests(product, icp, languages, budget):
    batches = [localized_requests(product, icp, code) for code in (languages or (None,))]
    return [
        pair[0] for row in zip_longest(*batches) for pair in row if pair is not None
    ][:budget]


def language_order(languages, coverage, last, minimum):
    """First explore the smallest segment, then rotate across unmet languages."""
    due = [code for code in languages if coverage is None or coverage.get(code, 0) < minimum]
    if last in due:
        pivot = due.index(last) + 1
        return due[pivot:] + due[:pivot]
    return sorted(due, key=lambda code: (coverage or {}).get(code, 0))
