import re
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

_TELEGRAM_HOSTS = {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}
_CHAT_PATH = re.compile(r"/([a-z][a-z0-9_]{3,31})/?", re.ASCII | re.IGNORECASE)
_BOT_PATH = re.compile(r"/([a-z][a-z0-9_]{1,28}bot)/?", re.ASCII | re.IGNORECASE)
_OCCUPIED_LINK = (
    "У ссылки бота уже есть параметры или фрагмент. Чтобы Партизан мог связать "
    "запуск с публикацией, укажите обычную ссылку вида https://t.me/ExampleBot."
)


def _bot_username(parts: SplitResult) -> str | None:
    if parts.scheme not in {"https", "http"} or parts.netloc.lower() not in _TELEGRAM_HOSTS:
        return None
    match = _BOT_PATH.fullmatch(parts.path)
    return match.group(1).lower() if match else None


def telegram_tracking_bot_username(url: str) -> str:
    parts = urlsplit(url.strip())
    username = _bot_username(parts)
    if username is None:
        raise ValueError("Укажите ссылку на Telegram-бота вида https://t.me/ExampleBot.")
    if parts.query or parts.fragment:
        raise ValueError(_OCCUPIED_LINK)
    return username


def telegram_results_tracking_destination(
    url: str, product_id: UUID, referral_token: str | None, platform: str
) -> tuple[str, str | None]:
    """Keep the original Telegram action when a customer has a different deep link."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in _TELEGRAM_HOSTS:
        return url, None
    chat = _CHAT_PATH.fullmatch(parts.path)
    if chat and not parts.fragment and all(
        key.lower().startswith(("utm_", "ptz_")) for key, _ in parse_qsl(parts.query, keep_blank_values=True)
    ):
        from app.customer_results_connection import telegram_results_membership_invite

        source = {"TELEGRAM": "telegram", "INSTAGRAM": "meta"}.get(platform, "other")
        invite = telegram_results_membership_invite(product_id, chat.group(1).lower(), source)
        if invite:
            return urlunsplit(urlsplit(invite)._replace(query=parts.query)), None
    username = _bot_username(parts)
    if username is None:
        return url, None

    # Import after identifying a bot so ordinary destinations never load setup services.
    from app.customer_results_connection import telegram_results_bot_username

    configured_username = telegram_results_bot_username(product_id)
    if not configured_username or username != configured_username.lower():
        return url, None
    if not referral_token or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", referral_token):
        return url, "Метка публикации не подходит для параметра start в Telegram."

    query = parse_qsl(parts.query, keep_blank_values=True)
    telegram_parameters = [
        (key, value) for key, value in query if not key.lower().startswith(("utm_", "ptz_"))
    ]
    if not parts.fragment and telegram_parameters == [("start", referral_token)]:
        return url, None
    if parts.fragment or telegram_parameters:
        return url, _OCCUPIED_LINK
    query.append(("start", referral_token))
    return urlunsplit(parts._replace(query=urlencode(query))), None
