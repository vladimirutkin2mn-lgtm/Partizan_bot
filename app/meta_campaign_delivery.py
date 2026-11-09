from enum import StrEnum
from typing import Literal

from pydantic import BaseModel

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
    measurement_event: Literal["SIGNUP"] = META_MEASUREMENT_EVENT


def read_meta_placement(project: dict) -> MetaPlacement | None:
    try:
        return MetaPlacement(project.get(META_PLACEMENT_KEY))
    except ValueError:
        return None
