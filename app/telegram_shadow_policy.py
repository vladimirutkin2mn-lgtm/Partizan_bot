"""One hypothetical search decision on a single, already authorised planning snapshot.

No store, clock, reservation or execution. Each row represents one distinct usable
community, even if it permits several modes. Tasks share a deadline and slot cap.
"""

_MODES = {"COMMENT", "REPLY", "STANDALONE_POST"}


def _match(
    tasks: tuple[str, ...], opportunities: tuple[tuple[str, ...], ...], slots: int,
    *, without: int | None = None,
) -> dict[int, int]:
    """Maximum matching of community index to task index, preserving earlier task priority."""
    assigned: dict[int, int] = {}

    def place(task: int, seen: set[int]) -> bool:
        for index, modes in enumerate(opportunities):
            if index == without or index in seen or not modes:
                continue
            if tasks[task] != "ANY" and tasks[task] not in modes:
                continue
            seen.add(index)
            # Move an existing assignment only when it can keep its own place elsewhere.
            if index not in assigned or place(assigned[index], seen):
                assigned[index] = task
                return True
        return False

    for task in range(len(tasks)):
        if len(assigned) >= slots:
            break
        place(task, set())
    return assigned


def _backup_target(
    tasks: tuple[str, ...], opportunities: tuple[tuple[str, ...], ...], assigned: dict[int, int],
) -> str | None:
    # Only losing a matched community can affect coverage. Protect the same tasks,
    # even if a different, lower-priority ANY task could fill the released slot.
    protected = tuple(tasks[i] for i in sorted(assigned.values()))
    for index, task in sorted(assigned.items(), key=lambda item: item[1]):
        remaining = _match(protected, opportunities, len(protected), without=index)
        if len(remaining) < len(protected):
            return tasks[task]
    return None


def decide(
    *, tasks: tuple[str, ...], opportunities: tuple[tuple[str, ...], ...], slots: int,
    reserve: int, pending: int, collect: str, verify: str, minutes_left: int,
    lead_minutes: int, backup: bool,
) -> dict:
    """Recommend one step, never crediting unverified addresses as available.

    The caller supplies gates evaluated for a hypothetical shortfall. No status
    except QUEUED permits that step. A backup can replace a lost opportunity
    within the slot cap, but it never increases the reported coverage.
    """
    if len(tasks) > 10 or any(mode not in _MODES and mode != "ANY" for mode in tasks):
        raise ValueError("Invalid shadow tasks")
    if any(mode not in _MODES for row in opportunities for mode in row):
        raise ValueError("Invalid shadow opportunity")
    if any(type(n) is not int or n < 0 for n in (slots, reserve, pending, lead_minutes)):
        raise ValueError("Invalid shadow limits")
    if type(minutes_left) is not int or type(backup) is not bool:
        raise ValueError("Invalid shadow timing or backup flag")

    ordered = tuple(sorted(tasks, key=lambda mode: mode == "ANY"))
    assigned = _match(ordered, opportunities, slots)
    covered = len(assigned)
    target = None

    def result(action: str, reason: str) -> dict:
        return {"action": action, "reason": reason, "covered": covered, "target": target}

    if not tasks:
        return result("WAIT", "NO_TASKS")
    if not slots:
        return result("WAIT", "SLOT_LIMIT")

    # With a spare slot an ideal match for the first unassigned task always
    # improves the maximum by exactly one. At the cap it cannot improve it.
    needed = min(len(tasks), slots) - covered
    if needed:
        target = next(mode for i, mode in enumerate(ordered) if i not in assigned.values())
        reason = "GAP"
    else:
        if backup:
            target = _backup_target(ordered, opportunities, assigned)
        if target is None:
            return result("WAIT", "COVERED" if covered == len(tasks) else "SLOT_LIMIT")
        needed, reason = 1, "BACKUP"

    if minutes_left <= 0 or minutes_left < lead_minutes:
        return result("WAIT", "TOO_LATE")
    if pending >= needed:
        return result("WAIT", "PENDING")
    if reserve:
        return result("VERIFY", reason) if verify == "QUEUED" else result("WAIT", "VERIFY_BLOCKED")
    return result("COLLECT", reason) if collect == "QUEUED" else result("WAIT", "COLLECT_BLOCKED")


def expand(*, stage, reserve, pending, batch_size, collect, verify, minutes_left, lead_minutes, paused):
    """Seek new communities until the observation ends, independent of publication inventory."""
    if stage not in ("ADAPTIVE", "WEB") or type(paused) is not bool:
        raise ValueError("Invalid discovery stage")
    if (any(type(n) is not int or n < 0 for n in (reserve, pending, batch_size, lead_minutes))
            or not batch_size or not lead_minutes or type(minutes_left) is not int):
        raise ValueError("Invalid discovery limits")
    if paused:
        return "WAIT", "FLOOD_WAIT"
    if minutes_left < lead_minutes:
        return "WAIT", "TOO_LATE"
    if stage == "ADAPTIVE":
        # Intent only. The actual round also needs a fresh topic and transport permission.
        return "ADAPT", "EXPAND"
    if pending >= batch_size:
        return "WAIT", "PENDING"
    if reserve:
        return ("VERIFY", "EXPAND") if verify == "QUEUED" else ("WAIT", "VERIFY_BLOCKED")
    return ("COLLECT", "EXPAND") if collect == "QUEUED" else ("WAIT", "COLLECT_BLOCKED")
