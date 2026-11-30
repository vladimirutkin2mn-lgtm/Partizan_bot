"""Customer wording derived only from retained preparation evidence."""

import re


def placement_explanation(basis: dict) -> str:
    evidence = basis.get("placement_evidence") or {}
    evidence = evidence if isinstance(evidence, dict) else {}
    decision = evidence.get("audience_decision")
    if decision == "CONFIRMED":
        return ("Audience fit was confirmed in the saved preparation evidence. "
                "The original discussion is linked above.")
    if decision == "REJECTED":
        return ("The saved preparation evidence records a rejected audience fit. "
                "Review this placement before reusing it.")
    reason = str(basis.get("placement_reason") or "").strip()
    if not reason or re.search(
        r"observed audience evidence|confidence=|fit=|evidence_count=|intent_hits=",
        reason,
        re.I,
    ):
        return (
            "A readable audience-fit explanation was not retained at preparation. "
            "The saved context and approach remain available; "
            "this publication alone does not confirm audience fit."
        )
    return reason
