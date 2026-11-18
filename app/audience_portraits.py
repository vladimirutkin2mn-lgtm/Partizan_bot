"""Audience-only input for Telegram discovery and community-fit assessment."""

from types import SimpleNamespace


def audience_text(icp) -> str:
    return " ".join([
        str(getattr(icp, "title", "") or ""),
        str(getattr(icp, "description", "") or ""),
        *[str(term) for term in getattr(icp, "audience_terms", [])],
    ]).strip()


def telegram_audience(icp):
    """Preserve identity and audience facts while removing communication hypotheses.

    A projection also supports historical records and transport test doubles without
    mutating the stored portrait or exposing a pain/trigger via an inherited adapter.
    """
    return SimpleNamespace(
        id=getattr(icp, "id", None),
        title=str(getattr(icp, "title", "") or ""),
        description=str(getattr(icp, "description", "") or ""),
        audience_terms=list(getattr(icp, "audience_terms", [])),
        portrait_version=getattr(icp, "portrait_version", "legacy"),
        pain="", trigger="", desired_outcome="", willingness_to_pay="",
        alternatives=[], message_hook="", communication_hypotheses=[],
    )
