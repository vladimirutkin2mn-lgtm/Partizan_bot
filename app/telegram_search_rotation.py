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
# The Cyrillic alphabet and a few short words are shared across languages.
# A feature of one language must not turn an ambiguous message into a match.
_UK_MARKERS = frozenset(
    "що щоб коли як хто ми ви можна де якщо чи але або й ще дуже цей це ця якому буде будемо "
    "який яка таке таку вже мене кожен дякую".split()
)
_RU_MARKERS = _COMMON_WORDS["ru"] - frozenset("я у в о по на до для при без не вам да".split())


def _language_tokens(text: str) -> list[str]:
    cleaned = re.sub(r"(?:https?://|www\.|t\.me/|@|#)\S+", " ", text[:4000], flags=re.I)
    return re.findall(r"[^\W\d_]+", cleaned.casefold())


def _dominant(tokens, pattern):
    return sum(bool(re.fullmatch(pattern, token)) for token in tokens) * 5 >= 4 * len(tokens)


def _cyrillic_language(words: set[str]) -> str | None:
    ukrainian = {word for word in words if re.search("[іїєґ]", word)} | (words & _UK_MARKERS)
    russian = {word for word in words if re.search("[эёъы]", word)} | (words & _RU_MARKERS)
    if ukrainian:
        if not russian and len(ukrainian) >= 2:
            return "uk"
        return None
    if russian and len(words & _COMMON_WORDS["ru"]) >= 2:
        return "ru"
    return None


def has_ukrainian_signal(text: str) -> bool:
    """Two distinct markers can invalidate a previous language even in a short reply."""
    tokens = _language_tokens(text)
    return (
        len(tokens) >= 2 and _dominant(tokens, "[а-яёіїєґ]+")
        and _cyrillic_language(set(tokens)) == "uk"
    )


def text_language(text: str) -> str | None:
    """Abstain on short, mixed or unsupported text. Never infer posting rights."""
    tokens = _language_tokens(text)
    if len(tokens) < 6:
        return None
    words = set(tokens)
    if len(words & _COMMON_WORDS["en"]) >= 2 and _dominant(tokens, "[a-z]+"):
        return "en"
    if _dominant(tokens, "[а-яёіїєґ]+"):
        return _cyrillic_language(words)
    return None


def _fresh_timestamp(value, now, window) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
        if stamp.tzinfo is not None and timedelta(0) <= now - stamp <= window:
            return stamp
    except (TypeError, ValueError, OverflowError):
        return None
    return None


def saved_message_language(
    metadata: dict, *, now: datetime, checked_window: timedelta = timedelta(days=14),
) -> str | None:
    """Estimate only the newest saved message. Never fall back to a title or an older post."""
    checked = _fresh_timestamp(metadata.get("source_checked_at"), now, checked_window)
    context = metadata.get("recent_context")
    if not checked or not isinstance(context, (list, tuple)):
        return None
    newest = max(
        (item for item in context if isinstance(item, dict) and type(item.get("message_id")) is int),
        key=lambda item: item["message_id"], default={},
    )
    text = newest.get("text")
    published = _fresh_timestamp(newest.get("published_at"), now, timedelta(days=14))
    if (
        newest.get("message_id", 0) <= 0 or not isinstance(text, str)
        or not published or published > checked
    ):
        return None
    return text_language(text)


def saved_language_coverage(languages, registered, *, now=None):
    """Count distinct, recently observed peers in the existing qualified set."""
    from app.telegram_group_suitability import group_language, group_suitability

    now = now or datetime.now(UTC)
    check_window = timedelta(minutes=30)
    peers = {}
    for candidate in registered:
        meta = candidate.metadata
        peer = meta.get("telegram_entity_id")
        if (type(peer) is not int or peer <= 0
                or meta.get("native_research_status") != "VERIFIED"
                or meta.get("community_fit_pass") is not True
                or meta.get("access_state") == "JOIN_REQUIRED"
                or meta.get("publisher_target_eligible") is False
                or not _fresh_timestamp(meta.get("source_checked_at"), now, check_window)):
            continue
        if meta.get("surface_kind") == "GROUP" or getattr(candidate, "kind", None) == OpportunityKind.GROUP:
            if group_suitability(meta, languages, now=now) != "ELIGIBLE":
                continue
            language = group_language(meta, now=now)
        else:
            language = saved_message_language(meta, now=now, checked_window=check_window)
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


def localized_requests(product, icp, language, *, hints=(), preferred_surface=None):
    language = language or default_topic_language(product, icp)
    topics = localized_topics(product, icp, language)
    if not topics:
        return []
    pairs = [(i, topic, None) for i, topic in enumerate(topics)] if not hints else []
    for hint in hints:
        variant = localized_topics(product, icp, language, hint)
        if variant and variant != topics:
            # Retain the vetted hint and its attribution. Only the surface suffix changes.
            index = {"CHANNEL": 1, "GROUP": 0}.get(preferred_surface, 2)
            anchor = variant[2].rsplit(" ", 1)[0]
            pairs.append((index, f"{anchor} {topics[index].rsplit(' ', 1)[1]}", hint))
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


def surface_rank(request, surface):
    """Prefer the missing format, then neutral phrases, then terms for the other format."""
    suffix = request.topic.rsplit(" ", 1)[-1].casefold()
    if suffix in {"channel", "канал"}:
        return 0 if surface == "CHANNEL" else 2
    if suffix in {"chat", "чат", "discussion"}:
        return 0 if surface == "GROUP" else 2
    return 1


def native_requests(pairs, *, english_variants=False, icp=None):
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
    # Chat, brand names and acronyms often occur verbatim in other languages.
    # Try an explicit English title and a discussion term before the bare
    # subject. Never add unrelated terms from a post, account or location.
    titles = [anchor]
    if english_variants and first.query_language == "en":
        titles[:0] = [
            f"{anchor} {word}" for word in ("English", "discussion")
            if word.casefold() not in anchor.casefold().split()
        ]

    def native_title(title):
        return replace(first, topic=title, discovery_query=DiscoveryQuery(SourceClass.COMMUNITY, title))

    plan = [pairs[0], *((native_title(title), None) for title in titles), *pairs[1:]]
    # A community may use the audience's topic without mentioning the product.
    # Rebuild from the title alone. Only reuse a complete phrase already present
    # in this language's approved query, never a fragment of a truncated title.
    language = first.query_language
    standalone = localized_topics({"telegram_search_languages": [language]}, icp, language)
    if standalone:
        subject = standalone[0].rsplit(" ", 1)[0]
        extra = native_title(subject)
        if len(subject) >= 3 and anchor.endswith(f" {subject}") and surface_rank(extra, "CHANNEL") == 1:
            plan.append((extra, None))
    return plan


def web_requests(product, icp, languages, budget):
    batches = [localized_requests(product, icp, code) for code in (languages or (None,))]
    return [
        pair[0] for row in zip_longest(*batches) for pair in row if pair is not None
    ][:budget]


def language_order(languages, coverage, last, minimum, *, previous=None):
    """Prefer the largest gap. Rotate on ties and after two turns in a row."""
    due = [code for code in languages if coverage is None or coverage.get(code, 0) < minimum]
    if last in due:
        pivot = due.index(last) + 1
        due = due[pivot:] + due[:pivot]
        if previous == last:
            return due
    return sorted(due, key=lambda code: (coverage or {}).get(code, 0))
