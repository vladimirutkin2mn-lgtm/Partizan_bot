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
