import re
from enum import StrEnum
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel

from app.telegram_results_links import telegram_tracking_bot_username

META_PLACEMENT_KEY = "meta_placement"
META_CAMPAIGN_OBJECTIVE = "OUTCOME_TRAFFIC"
META_AD_SET_OPTIMIZATION = "LINK_CLICKS"
META_MEASUREMENT_EVENT = "SIGNUP"


class MetaPlacement(StrEnum):
    FACEBOOK = "FACEBOOK"
    INSTAGRAM = "INSTAGRAM"
    BOTH = "BOTH"

    @property
    def publisher_platforms(self) -> tuple[str, ...]:
        if self == MetaPlacement.BOTH:
            return ("facebook", "instagram")
        return (self.value.lower(),)

    @property
    def requires_instagram(self) -> bool:
        return "instagram" in self.publisher_platforms


class MetaCampaignDelivery(BaseModel):
    placement: MetaPlacement
    objective: Literal["OUTCOME_TRAFFIC"] = META_CAMPAIGN_OBJECTIVE
    optimization_goal: Literal["LINK_CLICKS"] = META_AD_SET_OPTIMIZATION
    measurement_event: Literal["SIGNUP", "BOT_START"] = META_MEASUREMENT_EVENT


class MetaAdDestinationSummary(BaseModel):
    kind: Literal["website", "bot", "telegram", "invite"]
    address: str | None = None


def meta_ad_destination_summary(destination_url: str) -> MetaAdDestinationSummary | None:
    """Describe the saved destination without exposing invite tokens or URL parameters."""
    try:
        parts = urlsplit(destination_url)
        host = parts.hostname
        if not host or parts.scheme not in {"http", "https"} or parts.username or parts.password:
            return None
    except ValueError:
        return None
    if host not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
        return MetaAdDestinationSummary(kind="website", address=host)
    if parts.path.lower().startswith(("/+", "/joinchat/")):
        return MetaAdDestinationSummary(kind="invite")
    try:
        username = telegram_tracking_bot_username(parts._replace(query="", fragment="").geturl())
    except ValueError:
        match = re.fullmatch(r"/([A-Za-z][A-Za-z0-9_]{3,31})/?", parts.path)
        return MetaAdDestinationSummary(
            kind="telegram", address=f"t.me/{match[1]}" if match else "t.me"
        )
    return MetaAdDestinationSummary(kind="bot", address=f"t.me/{username}")


def read_meta_placement(project: dict) -> MetaPlacement | None:
    try:
        return MetaPlacement(project.get(META_PLACEMENT_KEY))
    except ValueError:
        return None


def meta_measurement_event(destination_url: str) -> Literal["SIGNUP", "BOT_START"]:
    try:
        url = urlsplit(destination_url)
        telegram_tracking_bot_username(url._replace(query="", fragment="").geturl())
    except ValueError:
        return "SIGNUP"
    return "BOT_START"
