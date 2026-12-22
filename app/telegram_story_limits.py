"""Account-wide conservative local pacing. Telegram has the final say, even on a first use."""

from datetime import UTC, datetime, timedelta

from app.customer_telegram_communities import timestamp

LIMITS = "telegram_visual_story_limits"
DAY = timedelta(days=1)
PACE = 3 * DAY
GENERATION_TTL = timedelta(minutes=5)
SEND_TTL = timedelta(minutes=3)


def recent(entries, now, window):
    return sorted(value for item in entries if (value := timestamp(item)) and value + window > now)


def window(limits: dict, now: datetime, *, generating: bool):
    sent = recent(limits.get("sent", []), now, 30 * DAY)
    windows = []
    if sent:
        windows.append((sent[-1] + PACE, "STORY_CADENCE"))
    if len(sent) >= 3:
        windows.append((sent[-3] + 7 * DAY, "STORY_WEEKLY_LIMIT"))
    if len(sent) >= 10:
        windows.append((sent[-10] + 30 * DAY, "STORY_MONTHLY_LIMIT"))
    if generating:
        attempts = recent(limits.get("attempts", []), now, DAY)
        if len(attempts) >= 3:
            windows.append((attempts[-3] + DAY, "STORY_GENERATION_LIMIT"))
    if until := timestamp(limits.get("until")):
        windows.append((until, limits["reason"]))
    return max((w for w in windows if w[0] > now), default=(None, None))


def append_time(limits, field, now):
    period = DAY if field == "attempts" else DAY * 30
    return [t.isoformat() for t in recent(limits.get(field, []), now, period)] + [now.isoformat()]


def with_wait(limits, error, now):
    # Without a precise reset from Telegram, schedule a capability recheck only.
    defaults = {
        "STORY_ACTIVE_LIMIT": 3600,
        "STORY_PREMIUM_REQUIRED": 86400,
        "STORY_FLOOD_WAIT": 3600,
        "STORY_LIMIT": 3600,
        "STORY_WEEKLY_LIMIT": 86400,
        "STORY_MONTHLY_LIMIT": 86400,
    }
    if error.code not in defaults:
        return limits
    seconds = error.retry_after or defaults[error.code]
    until = now + timedelta(seconds=max(1, seconds))
    if (timestamp(limits.get("until")) or datetime.min.replace(tzinfo=UTC)) >= until:
        return limits
    return {**limits, "until": until.isoformat(), "reason": error.code}
