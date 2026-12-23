"""Plan the first public-web preview only. These leads grant no Telegram permissions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.runtime_store import RuntimeStateStore
from app.schemas import ICPView, ProductProfileView
from app.search import SearchHit
from app.telegram_preview_evidence import evaluate_hit
from app.telegram_preview_topics import TelegramPreviewQuery, preview_topics
from app.telegram_search_languages import default_topic_language
from app.telegram_search_rotation import assert_language_selection

_RU = r"(?:ru|russian|russian-speaking|русск(?:ие|ий|ом|оязычные|оговорящие))"
_EN = r"(?:en|english|english-speaking|английск(?:ий|ом)|англоязычные|англоговорящие)"
_BOTH = re.compile(rf"({_RU}|{_EN})\s*(?:и|and|[,/+&])\s*({_EN}|{_RU})", re.I)
_HOSTS = {"t.me", "telegram.me"}
_TELEGRAM_KIND = re.compile(
    r"^(?:telegram|телеграмм?)\b|"
    r"\b(?:bot|channel|community|group|chat|бот|канал|сообщество|чат|группа)"
    r"[- ]+(?:(?:in|on|в) )?(?:telegram|телеграмм?е?)\b"
)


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

    def queries(self, icps: list[ICPView]) -> list[tuple[ICPView, TelegramPreviewQuery]]:
        # Give each segment a turn before trying another surface for the same segment.
        # Rotate channels and chats within each language even for brand-only topics.
        icps = sorted(icps, key=lambda item: item.rank)
        used = {lang: set() for lang in self.languages}
        width = len(self.languages)
        # Choose terms in search order. An unused translation must not reserve
        # a phrase before the highest ranked segment searching in that language.
        plans = []
        for offset in range(width):
            for index, icp in enumerate(icps):
                language = self.languages[(index + offset) % width]
                requests = preview_topics(self.product, icp, language, used[language])
                if requests:
                    plans.append((icp, index // width, requests))
        queries = []
        for surface in range(3):
            for icp, first, requests in plans:
                queries.append((icp, requests[(first + surface) % len(requests)]))
        return queries

    def accepts(self, hit: SearchHit) -> bool:
        return evaluate_hit(hit, self.excluded, self.languages)[0] is not None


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
