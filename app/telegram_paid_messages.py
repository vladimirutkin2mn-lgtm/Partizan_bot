"""Read-only Telegram group prices. These checks never authorize paying Stars."""

import re
from typing import Any

from telethon.tl.functions.channels import GetFullChannelRequest

# Positive Telegram long values safe to pass to the browser as exact integers.
MAX_STARS = 2**53 - 1
PRICE_FAILURES = frozenset({"PAID_MESSAGE_REQUIRED", "MESSAGE_PRICE_UNKNOWN"})


def star_amount(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= MAX_STARS else None


async def group_message_price(client: Any, entity: Any) -> int | None:
    """Return 0 for free, the account's tariff for paid, None when unverified.

    Use a freshly resolved, non-minimal entity from the sending session.
    The public tariff is a hint. Only channelFull can confirm an exemption
    (https://core.telegram.org/constructor/channel#send-paid-messages-stars).
    """
    if (
        getattr(entity, "megagroup", None) is not True or getattr(entity, "min", False)
        or getattr(entity, "kicked", False) or getattr(entity, "broadcast", False)
        or type(entity).__name__ == "ChannelForbidden"
    ):
        return None
    tariff = getattr(entity, "send_paid_messages_stars", None)
    if tariff is None or (type(tariff) is int and tariff == 0):
        return 0
    peer = getattr(entity, "id", None)
    if not star_amount(tariff) or type(peer) is not int or peer <= 0:
        return None
    try:
        full = (await client(GetFullChannelRequest(entity))).full_chat
    except Exception:
        # Never retry, assume free, or expose a provider response on lookup failure.
        return None
    if type(getattr(full, "id", None)) is not int or full.id != peer:
        return None
    price = getattr(full, "send_paid_messages_stars", None)
    if type(price) is int and price == 0:
        return 0
    return star_amount(price)


def paid_message_error_price(exc: Exception) -> int | None:
    """Recognize only explicit RPC payment denials. Zero denotes an unquoted denial."""
    message = getattr(exc, "message", None)
    if isinstance(message, str):
        match = re.fullmatch(r"ALLOW_PAYMENT_REQUIRED(?:_([0-9]{1,19}))?", message)
        if match:
            return star_amount(int(match[1] or "0")) or 0
    if type(exc).__name__ == "AllowPaymentRequiredError":
        return star_amount(getattr(exc, "value", None)) or 0
    return None
