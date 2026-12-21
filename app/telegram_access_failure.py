"""Customer-safe explanations for an incomplete Telegram access check."""

from typing import Literal, get_args

AccessFailure = Literal[
    "SESSION_UNAVAILABLE", "SESSION_NOT_AUTHORIZED", "PUBLISHER_ACCOUNT_CHANGED",
    "INVALID_TARGET", "INVALID_GROUP_MESSAGE_CONTEXT", "TARGET_IS_NOT_GROUP", "TARGET_GROUP_CHANGED",
    "TARGET_IS_OWN_MESSAGE", "TARGET_MESSAGE_CHANGED", "TARGET_NOT_FOUND", "TARGET_NO_LONGER_LATEST",
    "COMMUNITY_UNAVAILABLE", "COMMUNITY_LOOKUP_FAILED", "MESSAGE_LOOKUP_FAILED",
    "DISCUSSION_ACCESS_FLAGS_UNKNOWN", "DISCUSSION_LOOKUP_FAILED", "MEMBERSHIP_LOOKUP_FAILED",
    "MEMBERSHIP_RESTRICTED", "PUBLIC_GROUP_UNVERIFIED",
    "TELEGRAM_WAIT", "TELEGRAM_TIMEOUT", "TELEGRAM_CONNECTION_FAILED", "PREFLIGHT_UNAVAILABLE",
]

# Only exact codes. Never pass provider text, peer identifiers or arbitrary exception names to the UI.
_FAILURES: dict[str, AccessFailure] = {
    **{code: code for code in get_args(AccessFailure)},
    "INVALID_TARGET_URL": "INVALID_TARGET",
    "INVALID_COMMUNITY_HANDLE": "INVALID_TARGET",
    "UNSUPPORTED_ACTION_TARGET_MODE": "INVALID_TARGET",
    "MODE_AWARE_PREFLIGHT_UNAVAILABLE": "PREFLIGHT_UNAVAILABLE",
    "CustomerTelegramClientPublishError": "SESSION_UNAVAILABLE",
    "AuthKeyUnregisteredError": "SESSION_NOT_AUTHORIZED",
    "SessionRevokedError": "SESSION_NOT_AUTHORIZED",
    "SessionExpiredError": "SESSION_NOT_AUTHORIZED",
    "ChannelPrivateError": "COMMUNITY_UNAVAILABLE",
    "ChannelInvalidError": "COMMUNITY_LOOKUP_FAILED",
    "UsernameInvalidError": "COMMUNITY_LOOKUP_FAILED",
    "UsernameNotOccupiedError": "COMMUNITY_LOOKUP_FAILED",
    "MessageIdInvalidError": "TARGET_NOT_FOUND",
    "MsgIdInvalidError": "TARGET_NOT_FOUND",
    "FloodWaitError": "TELEGRAM_WAIT",
    "FloodPremiumWaitError": "TELEGRAM_WAIT",
    "TelegramFloodWaitError": "TELEGRAM_WAIT",
    "TimeoutError": "TELEGRAM_TIMEOUT",
    "TimedOutError": "TELEGRAM_TIMEOUT",
    "ConnectionError": "TELEGRAM_CONNECTION_FAILED",
    "ConnectionResetError": "TELEGRAM_CONNECTION_FAILED",
    "ConnectionRefusedError": "TELEGRAM_CONNECTION_FAILED",
}


def access_failure_code(reason: object) -> AccessFailure | None:
    return _FAILURES.get(reason) if isinstance(reason, str) else None
