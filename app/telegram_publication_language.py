"""Language policy for organic Telegram messages, independent of the sender."""

from __future__ import annotations

import re
import unicodedata
from typing import Literal

from fast_langdetect import FastLangdetectError, detect

from app.action_preparation_basis import content_fingerprint
from app.telegram_group_suitability import group_language
from app.telegram_group_target_guard import verified_group_metadata
from app.telegram_public_post_links import canonical_public_post
from app.telegram_search_languages import search_languages
from app.telegram_search_rotation import has_ukrainian_signal, text_language

PUBLICATION_LANGUAGE_NOTICE = (
    "Use the language of the discussion and one of the project's selected Telegram languages."
)
LanguageBlocker = Literal["TELEGRAM_LANGUAGE_MISMATCH", "TELEGRAM_LANGUAGE_UNVERIFIED"]
_ORGANIC = {"STANDALONE_POST", "COMMENT", "REPLY"}
_LINK = re.compile(r"(?:https?://|www\.|t\.me/|@|#)\S+", re.I)
# Do not infer English just from Latin script, or Russian just from Cyrillic.
_UKRAINIAN = re.compile(r"[іїєґ]|\b(?:хто|що|якщо|мене|дуже|дякую|коли|хлопець|теж|згодна|згоден)\b", re.I)


class TelegramTargetLanguageError(ValueError):
    """The target was rejected before the writer could incur any cost."""


def project_languages(store, product_id) -> tuple[str, ...]:
    intake = store.get("product_intake", str(product_id)) or {}
    return search_languages(intake.get("product"))


def _language(text: str | None) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    cleaned = " ".join(_LINK.sub(" ", unicodedata.normalize("NFKC", text)).split())
    words = re.findall(r"[^\W\d_]+", cleaned)
    if len(words) < 2 or _UKRAINIAN.search(cleaned) or has_ukrainian_signal(cleaned):
        return None
    # The lite model is packaged with the dependency. Never download a model or
    # transmit a message for detection. A missing model cannot grant permission.
    try:
        results = detect(cleaned, model="lite", k=1)
    except (FastLangdetectError, OSError, RuntimeError, ValueError):
        return None
    if not results:
        return None
    lang = results[0]["lang"]
    if lang not in ("ru", "en") or not results[0]["score"] >= 0.50:
        return None
    signal = text_language(cleaned)
    if signal and signal != lang:
        return None
    script = r"[а-яё]+" if lang == "ru" else r"[a-z]+"
    # A short Russian question can include an English venue or product name.
    if lang == "ru":
        words = [word for word in words if not re.fullmatch("[A-Z][a-zA-Z]+", word)]
    count = sum(bool(re.fullmatch(script, word.casefold())) for word in words)
    if count < 2 or count * 5 < len(words) * 4:
        return None
    return lang


def language_for_target(action_type, context_text, metadata, languages) -> str | None:
    """Use the selected post/reply, or the verified conversation for a group opener."""
    if not languages:
        return None
    expected = group_language(metadata) if action_type == "STANDALONE_POST" else _language(context_text)
    if expected not in languages:
        raise TelegramTargetLanguageError("TELEGRAM_TARGET_LANGUAGE_MISMATCH")
    return expected


def text_matches_languages(text, languages, *, expected=None) -> bool:
    if not languages:
        return True
    observed = _language(text)
    return observed in languages and (expected is None or observed == expected)


def _messages(native, target):
    rows = native.get("recent_context")
    if not isinstance(rows, (list, tuple)):
        return []
    return [row for row in rows if isinstance(row, dict) and canonical_public_post(row.get("url")) == target]


def comment_language_evidence(native, target_url, peer):
    """Record only the observed language and binding, never an editable summary or post body."""
    target = canonical_public_post(target_url)
    if not target or not peer or native.get("native_research_status") != "VERIFIED":
        return None
    rows = _messages(native, target)
    if len(rows) == 1 and (lang := _language(rows[0].get("text"))):
        return {"url": target, "peer": peer, "language": lang}
    return None


def _post_language(store, action, meta):
    target = canonical_public_post(action.target_url)
    if not target:
        return None
    saved = store.get("audience_distribution_opportunity", str(action.opportunity_id)) or {}
    native = saved.get("metadata") or {}
    peer = meta.get("telegram_target_entity_id")
    if not isinstance(native, dict) or (peer is not None and native.get("telegram_entity_id") != peer):
        return None
    if native.get("native_research_status") == "VERIFIED":
        messages = _messages(native, target)
        if messages:
            return _language(messages[0].get("text")) if len(messages) == 1 else None
        # The most recent post can roll forward while a comment awaits review.
        # A newly observed edit to the same post always wins above.
        if action.action_type == "COMMENT" and peer:
            evidence = meta.get("telegram_comment_language")
            if isinstance(evidence, dict) and evidence.get("url") == target and evidence.get("peer") == peer:
                return evidence.get("language")
    if action.action_type == "REPLY":
        text = action.content_payload.get("context_text")
        if (
            isinstance(text, str)
            and content_fingerprint(text.strip()) == meta.get("telegram_reply_text_sha256")
        ):
            return _language(text)
    return None


def action_language_blocker(store, product_id, action, *, text=None) -> LanguageBlocker | None:
    """Re-evaluate persisted text and edits against the current product, even for old plans."""
    if action.platform != "TELEGRAM" or action.action_type not in _ORGANIC:
        return None
    languages = project_languages(store, product_id)
    if not languages:
        return None
    meta = action.operational_metadata or {}
    if action.action_type == "STANDALONE_POST":
        peer = meta.get("telegram_target_entity_id") or meta.get("telegram_draft_entity_id")
        handle = str(action.target_url or "").rstrip("/").casefold().removeprefix("https://t.me/")
        group = verified_group_metadata(store, product_id, handle, peer)
        expected = group_language(group) if group else None
    else:
        expected = _post_language(store, action, meta)
    if expected not in languages:
        return "TELEGRAM_LANGUAGE_UNVERIFIED"
    proposed = action.content_text if text is None else text
    if not text_matches_languages(proposed, languages, expected=expected):
        return "TELEGRAM_LANGUAGE_MISMATCH"
    return None


def action_language_allowed(store, product_id, action, *, text=None) -> bool:
    return action_language_blocker(store, product_id, action, text=text) is None
