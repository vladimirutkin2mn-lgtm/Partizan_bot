"""Plan the first public-web preview only. These leads grant no Telegram permissions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.runtime_store import RuntimeStateStore
from app.schemas import ICPView, ProductProfileView
from app.search import DiscoveryQuery, SearchHit, SourceClass
from app.telegram_public_post_links import is_community_candidate
from app.telegram_publication_language import text_matches_languages
from app.telegram_search_languages import default_topic_language
from app.telegram_search_rotation import assert_language_selection, localized_requests

_RU = r"(?:ru|russian|russian-speaking|русск(?:ие|ий|ом|оязычные|оговорящие))"
_EN = r"(?:en|english|english-speaking|английск(?:ий|ом)|англоязычные|англоговорящие)"
_BOTH = re.compile(rf"({_RU}|{_EN})\s*(?:и|and|[,/+&])\s*({_EN}|{_RU})", re.I)
_HOSTS = {"t.me", "telegram.me"}
_TELEGRAM_KIND = re.compile(
    r"^(?:telegram|телеграмм?)\b|"
    r"\b(?:bot|channel|community|group|chat|бот|канал|сообщество|чат|группа)"
    r"[- ]+(?:(?:in|on|в) )?(?:telegram|телеграмм?е?)\b"
)
_BOILERPLATE = re.compile(
    r"^(?:if you have telegram,? you can|you are invited to (?:a |join)|"
    r"join (?:group|channel|group chat)|view in telegram|telegram[: ]+contact|"
    r"присоединиться к (?:чату|группе|каналу)|открыть в telegram|вас приглашают в)\b",
    re.I,
)
_INVITE = re.compile(r"(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|%2b|joinchat/)", re.I)
_PUBLIC = re.compile(r"/(?:s/)?([a-z][a-z0-9_]{4,31})(?:/[1-9][0-9]{0,14})?/?")
_LINK = re.compile(r"(?:https?://|www\.|t\.me/|telegram\.me/|@)\S+", re.I)


def _bilingual_market(market: str | None) -> tuple[str, ...]:
    # The creation form has a free-text market, not a language picker. Never
    # infer languages from geography, sender identity or an ambiguous sentence.
    match = _BOTH.fullmatch((market or "").strip())
    if not match:
        return ()
    languages = tuple("ru" if re.fullmatch(_RU, label, re.I) else "en" for label in match.groups())
    return languages if languages[0] != languages[1] else ()


def _topic_name(product: ProductProfileView) -> str:
    # A copied workspace can have a numeric suffix. Use only a simple subject that
    # the description independently names, then apply the usual safe topic filter.
    name = product.name.strip()
    copy = re.fullmatch(r"([a-zA-Zа-яА-ЯёЁ]{3,24})_[0-9]{1,3}", name)
    if copy and re.search(rf"(?<![\w@./]){copy[1]}(?![\w/@]|\.\w)", product.description, re.I):
        return copy[1]
    return name


def _telegram_path(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in {"https", "http"} or parts.netloc.casefold() not in _HOSTS:
        return ""
    return parts.path.casefold()


@dataclass(frozen=True)
class TelegramPreview:
    product: ProductProfileView
    languages: tuple[str, ...]
    excluded: set[str]

    def queries(self, icps: list[ICPView]) -> list[tuple[ICPView, DiscoveryQuery]]:
        # Give each segment a turn before trying another surface for the same segment.
        # Rotate channels and chats within each language even for brand-only topics.
        icps = sorted(icps, key=lambda item: item.rank)
        plans = []
        for icp in icps:
            # In fallback segments the pain is just a copy of the brief. It cannot
            # corroborate additional topic words such as "people who like".
            source = icp
            if icp.rationale == ["Deterministic local fallback for contract testing."]:
                source = icp.model_copy(update={"title": "", "pain": ""})
            plans.append([localized_requests(self.product, source, lang) for lang in self.languages])
        queries = []
        width = len(self.languages)
        for surface in range(3):
            for offset in range(width):
                for index, variants in enumerate(plans):
                    requests = variants[(index + offset) % width]
                    if requests:
                        request, _ = requests[(index // width + surface) % len(requests)]
                        queries.append((icps[index], request.discovery_query))
        return queries

    def accepts(self, hit: SearchHit) -> bool:
        if (
            hit.source_class != SourceClass.COMMUNITY or not (hit.title or "").strip()
            or not (hit.query or "").strip() or not hit.url or len(hit.url) > 2000
            or not hit.url.lower().startswith("https://") or re.search(r"[\s?#]", hit.url)
            or (hit.metadata or {}).get("evidence_binding") == "TITLE_ONLY"
            or _INVITE.search(hit.title) or _INVITE.search(hit.snippet or "")
        ):
            return False
        match = _PUBLIC.fullmatch(_telegram_path(hit.url))
        if not match or not is_community_candidate(match[1]) or match[1] in self.excluded:
            return False
        snippet = " ".join(_LINK.sub("", (hit.snippet or "")[:1200]).split())
        if not snippet or snippet.casefold() == hit.title.strip().casefold():
            return False
        if _BOILERPLATE.search(snippet):
            return False
        return text_matches_languages(snippet, self.languages)


def telegram_preview(
    store: RuntimeStateStore, product: ProductProfileView, first: ICPView,
) -> TelegramPreview | None:
    projects = store.list_namespace("customer_acquisition_projects", match={"product_id": str(product.id)})
    project = projects[0] if len(projects) == 1 else {}
    addresses = [
        product.telegram_bot_url, *product.reference_links,
        project.get("reference_url"), project.get("product_link"), project.get("website_url"),
    ]
    paths = {path for address in addresses if address and (path := _telegram_path(address))}
    kind = (product.product_type or "").strip().casefold().replace("_", " ")
    if not (
        product.telegram_bot_url or project.get("project_type") == "TELEGRAM_COMMUNITY"
        or _TELEGRAM_KIND.search(kind)
        or (paths and not kind and not project.get("project_type"))
    ):
        return None
    languages = (
        assert_language_selection(store, product)
        or _bilingual_market(project.get("market")) or _bilingual_market(product.market)
        or (default_topic_language(product, first),)
    )
    # Only the local planner sees this inferred selection. No setting is saved.
    localized = product.model_copy(update={
        "telegram_search_languages": list(languages), "name": _topic_name(product),
    })
    excluded = {path.removeprefix("/s/").strip("/").split("/")[0] for path in paths}
    return TelegramPreview(localized, languages, excluded)
