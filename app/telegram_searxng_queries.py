"""Select one bounded search phrase from approved product and audience names."""

from __future__ import annotations

from dataclasses import dataclass

from app.telegram_search_languages import localized_topics

# Interleave five channels, four groups, five post searches, four related
# audiences and two wider web searches. Each kind occurs on both parities.
_ROTATION = (
    "CHANNEL", "GROUP", "POSTS", "RELATED", "WEB",
    "CHANNEL", "GROUP", "POSTS", "RELATED", "CHANNEL",
    "POSTS", "GROUP", "CHANNEL", "POSTS", "RELATED",
    "WEB", "GROUP", "RELATED", "CHANNEL", "POSTS",
)
_FIXED = {"CHANNEL": "CHANNEL", "GROUP": "GROUP", "POSTS": "CHANNEL"}
_WORDS = {
    "ru": {
        "CHANNEL": ("канал", "блог"), "GROUP": ("чат", "группа"),
        "POSTS": ("", "обсуждение"), "RELATED": ("сообщество", "обсуждение"),
        "WEB": ("наш телеграм", "чат участников", "мероприятия", "чат"),
    },
    "en": {
        "CHANNEL": ("channel", "blog"), "GROUP": ("chat", "group"),
        "POSTS": ("", "discussion"), "RELATED": ("community", "discussion"),
        "WEB": ("telegram community", "telegram group", "events", "group"),
    },
}


@dataclass(frozen=True, slots=True)
class Plan:
    query: str
    language: str
    surface: str
    kind: str
    progress: dict


def _anchors(product, segments, language: str, kind: str) -> list[str]:
    # Use the native safety filters but never expose a brief, description,
    # search hint, URL, post or personal contact to a search engine.
    name = product.get("name") if isinstance(product, dict) else product.name
    base = {"telegram_search_languages": [language]}
    brand = {**base, "name": name}
    titles = [{"title": row.get("title")} for row in segments[:12] if isinstance(row, dict)]
    name_only = [(brand, {})]
    topics = [(base, title) for title in titles]
    pairs = [(brand, title) for title in titles]
    # Search an audience's interests independently of the brand, even when
    # that audience never mentions the promoted product by name.
    sources = topics + name_only if kind in ("RELATED", "POSTS") else name_only + topics
    anchors = {}
    for profile, segment in sources + pairs:
        localized = localized_topics(profile, segment, language)
        if localized:
            anchor = localized[0].rsplit(" ", 1)[0]
            if len(anchor) >= 3:
                anchors.setdefault(anchor.casefold(), anchor)
    return list(anchors.values())


def _phrase(kind, surface, language, anchors, index):
    variant, position = divmod(index, len(anchors))
    topic = anchors[position]
    words = _WORDS[language][kind]
    if kind in ("WEB", "RELATED"):
        slot = 1 if surface == "GROUP" else 0
        if kind == "RELATED":
            return f'site:t.me "{topic}" {words[slot]}'
        # Across four laps even alternation of format and language must allow both
        # the ordinary directory phrase and event/community pages for each topic.
        if (position + (variant + 1) // 2) % 2:
            return f'"{topic}" "t.me" "{words[slot + 2]}"'
        return f'"{topic}" "{words[slot]}"'
    site = "site:t.me/s/" if kind == "POSTS" else "site:t.me"
    return f'{site} "{topic}" {words[variant % len(words)]}'.rstrip()


def _counter(value) -> int:
    return value if type(value) is int and value >= 0 else 0


def permitted_phrases(product, segments, language, kind, surface) -> set[str]:
    """Validate the recorded phrase against approved inputs, never guess a missing query."""
    if (language not in _WORDS or kind not in _WORDS[language]
            or surface not in ("CHANNEL", "GROUP") or _FIXED.get(kind, surface) != surface):
        return set()
    anchors = _anchors(product, segments, language, kind)
    return {
        _phrase(kind, surface, language, anchors, index)
        for index in range(len(anchors) * len(_WORDS[language][kind]))
    }


def choose_query(product, segments, *, languages: tuple, gaps: tuple, state: dict) -> Plan | None:
    """Return a proposal. Persist only its counters when the caller claims an attempt."""
    surfaces = tuple(dict.fromkeys(s for s in gaps if s in ("CHANNEL", "GROUP")))
    selected = tuple(dict.fromkeys(lang for lang in languages if lang in _WORDS))
    if not surfaces or not selected:
        return None
    start = _counter(state.get("step")) % len(_ROTATION)
    for offset in range(len(_ROTATION)):
        slot = (start + offset) % len(_ROTATION)
        kind = _ROTATION[slot]
        if kind not in _FIXED or _FIXED[kind] in surfaces:
            break

    # Whitelist progress keys so only small, fixed sets of counters survive.
    counts = {
        key: _counter(state.get(key))
        for lang in _WORDS for template in _WORDS[lang]
        if (key := f"{lang}_{template}") in state
    }
    for offset in range(len(selected)):
        language = selected[(sum(counts.values()) + offset) % len(selected)]
        anchors = _anchors(product, segments, language, kind)
        if not anchors:
            continue
        key = f"{language}_{kind}"
        index = counts.get(key, 0)
        # On the second pass through the same topics, try the opposite
        # surface even if there is an even number of anchors.
        lap, position = divmod(index, len(anchors))
        surface = _FIXED.get(kind) or surfaces[(position + lap + selected.index(language)) % len(surfaces)]
        return Plan(
            _phrase(kind, surface, language, anchors, index), language, surface, kind,
            {**counts, "step": (slot + 1) % len(_ROTATION), key: index + 1},
        )
    return None
