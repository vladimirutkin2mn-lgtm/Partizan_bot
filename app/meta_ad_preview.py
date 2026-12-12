"""Project-scoped, immutable Meta creative drafts. Preparation has no provider side effects."""

import hashlib
import ipaddress
import json
import re
from typing import Literal
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field

from app.config import get_settings
from app.creative_blob_store import CreativeBlobStore
from app.meta_ad_preview_image import render_meta_preview_image
from app.product_revisions import require_current_result
from app.product_source import ProductSourceReadError, normalize_product_link
from app.product_source_quality import is_campaign_asset_brief
from app.runtime_store import RuntimeStateStore, get_runtime_store

_RENDERER = "meta-card-v1"
_TELEGRAM_HOSTS = {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}
_LEGACY_ASSET_TITLE = re.compile(r"promoted asset:[ \t]*([^\r\n]+)", re.IGNORECASE)
_LEGACY_ASSET_HEADER = re.compile(
    r"promoted asset:[^\r\n]+\r?\nasset type:[^\r\n]+\r?\n", re.IGNORECASE,
)
_LEGACY_CAMPAIGN_FIELDS = re.compile(
    r"^[ \t]*(?:market|goal|business goal|(?:test|advertising|acquisition|campaign) budget"
    r"|product link|reference url|website url)[ \t]*:",
    re.IGNORECASE | re.MULTILINE,
)


class MetaAdPreview(BaseModel):
    model_config = ConfigDict(frozen=True)

    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    project_id: UUID
    product_id: UUID
    headline: str
    primary_text: str
    destination_url: str
    image_blob_id: UUID
    cta_type: Literal["LEARN_MORE"] = "LEARN_MORE"
    audience: str | None = None

    @computed_field
    @property
    def image_url(self) -> str:
        base = (get_settings().partizan_public_base_url or "").rstrip("/")
        return f"{base}/v1/public/creative-blobs/{self.image_blob_id}"


def _namespace(project_id: UUID) -> str:
    return f"meta_ad_preview:{project_id}"


def get_meta_ad_preview(project_id: UUID, version: str) -> MetaAdPreview | None:
    row = get_runtime_store().get(_namespace(project_id), version)
    return MetaAdPreview.model_validate(row) if row else None


def has_meta_ad_preview(project_id: UUID) -> bool:
    return bool(get_runtime_store().list_namespace(_namespace(project_id)))


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str) or is_campaign_asset_brief(value) or "PRODUCT_SOURCE_CONTENT" in value:
        return ""
    return " ".join(value.split())[:limit].strip()


def _legacy_description(value: object) -> str:
    if not isinstance(value, str) or "PRODUCT_SOURCE_CONTENT" in value:
        return ""
    raw = value.lstrip()
    header = _LEGACY_ASSET_HEADER.match(raw)
    if not header:
        return ""
    body = raw[header.end():].lstrip()
    description = _LEGACY_CAMPAIGN_FIELDS.split(body, maxsplit=1)[0]
    return _text(re.sub(r"\ADescription:[ \t]*", "", description, flags=re.IGNORECASE), 1100)


def _product_copy(project: dict, product: dict) -> tuple[str, str]:
    stored_name = product.get("name")
    name = _text(stored_name, 120) or _text(project.get("project_name"), 120)
    if not name and isinstance(stored_name, str):
        label = _LEGACY_ASSET_TITLE.fullmatch(stored_name.strip())
        name = _text(label[1], 120) if label else ""

    proposition = product.get("value_proposition")
    description = product.get("description")
    founder_brief = project.get("customer_brief")
    value = (
        _text(proposition, 1100)
        or _text(description, 1100)
        or _text(founder_brief, 1100)
        or _legacy_description(founder_brief)
        or _legacy_description(project.get("brief"))
        or _legacy_description(description)
        or _legacy_description(proposition)
    )
    return name, value


def _destination(project: dict, product: dict, store: RuntimeStateStore) -> str:
    links = product.get("reference_links") or []
    value = str(
        project.get("reference_url")
        or project.get("product_link")
        or project.get("website_url")
        or next(iter(links), "")
    ).strip()
    if re.fullmatch(r"@[A-Za-z][\w]{1,28}bot", value, re.ASCII | re.IGNORECASE):
        value = "https://t.me/" + value[1:]
    try:
        url = normalize_product_link(value) if value else ""
    except ProductSourceReadError as exc:
        raise ValueError("Use a public product URL in the product card to prepare a Meta ad.") from exc
    parts = urlsplit(url)
    # Older Telegram projects can have only a private invite. An explicitly
    # configured bot on this project resolves that ambiguity without replacing
    # a website, channel, or existing product bot.
    is_invite = parts.hostname in _TELEGRAM_HOSTS and parts.path.startswith(("/+", "/joinchat/"))
    if not url or is_invite:
        config = store.get("customer_results_connection", str(product["id"])) or {}
        if config.get("asset_type") == "bot" and config.get("project_id") == str(project["id"]):
            from app.telegram_results_links import telegram_tracking_bot_username

            username = telegram_tracking_bot_username(config.get("bot_url") or "")
            return f"https://t.me/{username}"
        kind = str(product.get("product_type") or "").casefold()
        if is_invite and re.search(r"\b(?:bot|бот)\b", kind.replace("_", " ")):
            raise ValueError("Add the bot’s direct Telegram link to the product card to prepare a Meta ad.")
    if not url:
        raise ValueError("Add the product destination in the product card to prepare a Meta ad.")
    host = (parts.hostname or "").lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if (
        host == "localhost"
        or host.endswith((".localhost", ".local", ".internal"))
        or (ip and not ip.is_global)
    ):
        raise ValueError("Use a public product destination.")
    if (
        parts.username
        or parts.password
        or "\\" in url
        or any(
            key.casefold() in {"access_token", "api_key", "password", "client_secret", "customer_token"}
            for key, _ in parse_qsl(parts.query, keep_blank_values=True)
        )
    ):
        raise ValueError("Use a public product destination without credentials.")
    return url


def meta_ad_destination(project: dict) -> str | None:
    """Read the canonical product link without loading or preparing a creative."""
    if not project.get("id") or not project.get("product_id"):
        return None
    store = get_runtime_store()
    row = store.get("product_intake", str(project["product_id"])) or {}
    product = row.get("product") or {"id": project["product_id"]}
    try:
        return _destination(project, product, store)
    except ValueError:
        return None


def _reusable_image(
    store: RuntimeStateStore, product_id: UUID, name: str, hook: str, value: str
) -> tuple[UUID, str] | None:
    # Action assets can belong to other segments or offers. Only reuse an
    # immutable Partizan image made for this product with the same public copy.
    rows = store.list_namespace(
        "creative_asset",
        match={
            "product_id": str(product_id),
            "platform": "INSTAGRAM",
            "purpose": "PAID_AD",
            "media_type": "IMAGE",
            "status": "READY",
            "mime_type": "image/png",
        },
    )
    for row in sorted(rows, key=lambda row: row.get("created_at", ""), reverse=True):
        brief = store.get("creative_brief", str(row.get("brief_id"))) or {}
        if brief.get("product_id") != str(product_id):
            continue
        content = brief.get("content") or {}
        asset_copy = (
            content.get("product_name"),
            content.get("message_hook") or "",
            content.get("value_proposition"),
        )
        if asset_copy != (name, hook, value):
            continue
        provenance = row.get("provenance") or {}
        try:
            blob_id = UUID(str(provenance.get("blob_id")))
        except ValueError:
            continue
        digest = str(provenance.get("sha256") or "")
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            return blob_id, digest
    return None


def _inputs(project: dict) -> tuple[dict, str, tuple[UUID, str] | None]:
    if not project.get("product_id"):
        raise ValueError("Complete the product card to prepare a Meta ad.")
    store = get_runtime_store()
    project_id, product_id = UUID(str(project["id"])), UUID(str(project["product_id"]))
    source = store.get("product_intake", str(product_id)) or {}
    product = source.get("product") or {}
    if str(product.get("id")) != str(product_id):
        raise ValueError("Complete the product card to prepare a Meta ad.")
    name, value = _product_copy(project, product)
    if not name or not value:
        raise ValueError("Add a product name and description in the product card to prepare a Meta ad.")

    segments = store.get("icp_generation", str(product_id)) or {}
    try:
        require_current_result(store, product_id, segments.get("product_revision_id"))
    except KeyError:
        segments = {}
    icps = [
        icp
        for icp in segments.get("icps", [])
        if str(icp.get("product_id")) == str(product_id) and not icp.get("duplicate_of")
    ]
    first = min(icps, key=lambda item: item.get("rank", 999), default={})
    original_hook = first.get("message_hook") or ""
    # The offline ICP fallback stores this literal scaffold in historic rows.
    # There is no provider field on those rows. It is not customer-facing copy.
    fallback_hook = original_hook.startswith("Get ") and original_hook.endswith(
        " when the need becomes relevant."
    )
    audience = "" if fallback_hook else _text(first.get("title"), 240)
    if not audience:
        known = product.get("known_audience")
        audience = _text(known[0] if isinstance(known, list) and known else known, 240)
    hook = "" if fallback_hook else _text(original_hook, 380)
    if not hook or hook.casefold() in value.casefold():
        message = value
    elif value.casefold() in hook.casefold():
        message = hook
    else:
        message = f"{hook}\n\n{value}"
    inputs = {
        "project_id": str(project_id),
        "product_id": str(product_id),
        "headline": name,
        "primary_text": message,
        "cta_type": "LEARN_MORE",
        "destination_url": _destination(project, product, store),
        "audience": audience or None,
    }
    reusable = _reusable_image(store, product_id, name, hook, value)
    fingerprint = json.dumps(
        [inputs, _RENDERER, str(reusable[0]) if reusable else None, reusable[1] if reusable else None],
        sort_keys=True,
        ensure_ascii=False,
    )
    return inputs, hashlib.sha256(fingerprint.encode()).hexdigest(), reusable


def current_meta_ad_preview(project: dict) -> MetaAdPreview | None:
    """A read-only lookup. Edited product facts must never resolve to old creative."""
    try:
        inputs, version, _ = _inputs(project)
        preview = get_meta_ad_preview(UUID(inputs["project_id"]), version)
    except ValueError:
        return None
    return preview if preview and preview.destination_url == inputs["destination_url"] else None


def ensure_meta_ad_preview(project: dict) -> MetaAdPreview:
    inputs, version, reusable = _inputs(project)
    project_id = UUID(inputs["project_id"])
    existing = get_meta_ad_preview(project_id, version)
    if existing is not None:
        return existing
    store = get_runtime_store()
    rows = []
    blob_id = None
    blob_store = CreativeBlobStore(store)
    if reusable:
        try:
            blob, _ = blob_store.get(reusable[0])
        except (ValueError, KeyError):
            pass  # A missing or invalid asset can be replaced by the local renderer.
        else:
            if blob.mime_type == "image/png" and blob.sha256 == reusable[1]:
                blob_id = blob.id
    if blob_id is None:
        image = render_meta_preview_image(inputs["headline"], inputs["primary_text"])
        blob, row = blob_store.prepare_snapshot(data=image, mime_type="image/png")
        blob_id = blob.id
        rows.append(row)
    preview = MetaAdPreview(**inputs, version=version, image_blob_id=blob_id)
    rows.append((_namespace(project_id), version, preview.model_dump(mode="json", exclude={"image_url"})))
    if store.insert_snapshots(rows):
        return preview
    winner = get_meta_ad_preview(project_id, version)
    if winner is None:
        raise RuntimeError("Could not prepare Meta creative. Please try again.")
    return winner
