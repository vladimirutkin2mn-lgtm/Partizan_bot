"""Customer wording for operational decisions; internal audits retain exact errors."""

import re


def public_growth_reasons(reasons: list[str]) -> list[str]:
    result = []
    for reason in reasons:
        if reason.startswith("Maximum concurrent RUNNING"):
            message = "The limit for simultaneous executions has been reached."
        elif reason.startswith("Growth Manager evaluation failed"):
            message = "A previous experiment could not be evaluated. A technical check is needed."
        elif reason.startswith(("Paid control sync failed", "Provider pause failed")):
            message = "The provider operation could not be confirmed. Further execution needs a check."
        elif reason.startswith(("Outreach learning failed", "Outreach auto-send failed")):
            message = "A technical check failed before the next automatic action."
        else:
            message = re.sub(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
                             "[reference]", reason)[:500]
        if message not in result:
            result.append(message)
    return result
