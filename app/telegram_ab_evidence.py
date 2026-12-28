"""Private evidence from the final eligible plan of each scheduled switchback refresh."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal

from pydantic import AwareDatetime, Field

from app.runtime_store import RuntimeStateStore
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, TelegramCommunityRegistry
from app.telegram_search_experiment import Window, schedule
from app.telegram_search_requests import REFRESH_NAMESPACE
from app.telegram_searxng_reserve import CAPACITY, SEARXNG_RUN
from app.telegram_shadow_communities import _peer, _registrations
from app.telegram_shadow_ledger import Ledger, _Digest
from app.telegram_shadow_receipts import _time

NAMESPACE = "telegram_ab_evidence"
_FORMATS = {"CHANNEL": "channels", "GROUP": "groups"}
_Kind = Literal["channels", "groups"]


class _Evidence(Ledger):
    window: _Digest
    owner: _Digest
    formats: set[_Kind] = Field(min_length=1)
    sampled_at: AwareDatetime
    searches: dict[_Digest, _Digest] = Field(min_length=1, max_length=256)
    partial: set[_Kind] = Field(default_factory=set)
    backlog: dict[_Digest, AwareDatetime] = Field(default_factory=dict, max_length=8192)
    carried: set[_Digest] = Field(default_factory=set, max_length=8192)
    history: dict[_Digest, _Digest | None] = Field(default_factory=dict, max_length=8192)


def _digest(*parts):
    return sha256(json.dumps(parts, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def _read(row, window, key):
    # Missing fields must not silently turn into empty collections on read.
    if set(row) != set(_Evidence.model_fields):
        raise ValueError("Incomplete evidence")
    data = _Evidence.model_validate_json(json.dumps(row))
    if (data.window != key or not window.start <= data.sampled_at < window.end
            or any(at > data.sampled_at for at in data.backlog.values())
            or not data.partial <= data.formats or data.channels & data.groups
            or data.carried & (data.channels | data.groups)
            or not (data.channels | data.groups | data.carried) <= data.history.keys()
            or None in data.history.values() and data.partial != data.formats
            or data.channels and "channels" not in data.formats
            or data.groups and "groups" not in data.formats):
        raise ValueError("Inconsistent evidence")
    return data


class _Registry:
    """Share one product snapshot between identity checks and address history."""

    def __init__(self, store, product):
        self.rows = store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, match={"product_id": product})

    def list_namespace(self, namespace, *, match):
        # Normalize canonical numeric aliases before the same conflict checks as shadow mode.
        for row in self.rows:
            aliases = row.get("aliases") or ()
            if not isinstance(aliases, (list, tuple)):
                yield row
                continue
            keys = TelegramCommunityRegistry._storage_keys_for_aliases(match["product_id"], set(aliases))
            yield {**row, "aliases": [key.removeprefix(f'{match["product_id"]}:') for key in keys]}


def _remember_reserve(store, data, window, product, project):
    """A native duplicate can leave the web queue before its first eligible post."""
    from app.telegram_search_ab import tag

    if len(data.searches) == 1:
        # The latest observed window already carries the earliest dates for the whole trial.
        for previous in reversed(schedule(window.plan)):
            if previous.end > window.start:
                continue
            key = tag(previous)
            saved = store.get(NAMESPACE, key)
            if saved is not None:
                prior = _read(saved, previous, key)
                if prior.owner != data.owner:
                    raise ValueError("Foreign address history")
                data.backlog.update(prior.backlog)
                break
    state = store.get(SEARXNG_RUN, product) or {}
    reserve = state.get("reserve", [])
    if (state.get("project_id", project) != project or not isinstance(reserve, list)
            or len(reserve) > CAPACITY or state.get("reserve_size", len(reserve)) != len(reserve)):
        raise ValueError("Invalid address reserve")
    for entry in reserve:
        handle = entry["handle"].casefold()
        observed = _time(entry.get("observed_at"))
        if not handle or not observed or observed > data.sampled_at:
            raise ValueError("Invalid reserve observation")
        token = _digest(data.owner, "handle", handle)
        data.backlog[token] = min(observed, data.backlog.get(token, observed))


def _origins(store, product, data, wanted):
    if not wanted:
        return {}
    snapshot = _Registry(store, product)
    first = _registrations(snapshot, product, wanted, data.sampled_at)
    address = dict(first)
    for row in snapshot.rows:
        if row.get("product_id") != product:
            continue
        meta = row.get("metadata") or {}
        native = row.get("native_snapshot") or meta
        peer = native.get("telegram_entity_id") if isinstance(native, dict) else None
        if not _peer(peer) or peer not in address:
            continue
        aliases = TelegramCommunityRegistry._aliases(row)
        for key in TelegramCommunityRegistry._storage_keys_for_aliases(product, aliases):
            if key.startswith(f"{product}:handle:"):
                token = _digest(data.owner, "handle", key.removeprefix(f"{product}:handle:"))
                if token in data.backlog:
                    address[peer] = min(address[peer], data.backlog[token])
        times = []
        for source in (meta, native):
            if ("searxng_observed_at" in source or "searxng_released_at" in source
                    or source.get("source_type") == "SEARXNG"):
                times.append(source.get("searxng_observed_at", meta.get("searxng_observed_at")))
        for stamp in times:
            at = _time(stamp)
            if not at or at > data.sampled_at:
                del address[peer]
                break
            address[peer] = min(address[peer], at)
    return {peer: (at, first[peer]) for peer, at in address.items()}


def _collect(data, store, product, candidates, start):
    wanted = {p for values in candidates.values() if values is not None for p in values if _peer(p)}
    try:
        origins = _origins(store, product, data, wanted)
    except Exception:
        origins = {}
    # As in the offline comparison, the first eligible format wins, channels on ties.
    for kind, values in candidates.items():
        if values is None:
            data.partial.add(kind)
            continue
        for peer in values:
            if not _peer(peer) or peer not in origins:
                data.partial.add(kind)
                continue
            address, registered = origins[peer]
            token = _digest(data.owner, peer)
            origin = _digest(address.astimezone(UTC).isoformat(), registered.astimezone(UTC).isoformat())
            if data.history.setdefault(token, origin) != origin:
                # A changed origin could turn an old address into a new one. Withdraw its credit.
                data.history[token] = None
                data.partial.update(data.formats)
                data.channels.discard(token)
                data.groups.discard(token)
                data.carried.discard(token)
                continue
            if registered < start:
                continue
            if address < start:
                data.carried.add(token)
            elif token not in data.channels and token not in data.groups and token not in data.carried:
                getattr(data, kind).add(token)
    try:
        data.observe_waits(store, start, data.sampled_at)
    except Exception:
        data.waits_incomplete = True


def record_search(
    store: RuntimeStateStore, window: Window, *, product: str, project: str, record: dict,
    peers, allowed, completed: datetime,
) -> bool:
    """The caller checks the live assignment. Refuse stale, manual and crossing refreshes."""
    from app.telegram_search_ab import tag

    try:
        key = tag(window)
        started = _time(record.get("attempted_at"))
        if (window.plan.objective != "NEW_COMMUNITIES" or record.get("telegram_ab_window") != key
                or not product or not project or record.get("status") != "REFRESHED"
                or record.get("manual_search") or record.get("product_id") != product
                or record.get("telegram_preflight_project_id") != project
                or not started or not window.start <= started <= completed < window.end
                or _time(record.get("last_success_at")) != completed
                or store.get(REFRESH_NAMESPACE, product) != record):
            return False
        candidates = {
            kind: values if isinstance(values, set) else None
            for (action, kind), values in zip(_FORMATS.items(), peers or (None, None), strict=True)
            if action in allowed
        }
        owner = _digest(window.plan.model_dump(mode="json"), product, project)
        search = _digest(started.isoformat())
        fingerprint = _digest(record, {
            name: None if values is None else sorted(map(repr, values))
            for name, values in candidates.items()
        })
        prior = store.get(NAMESPACE, key)
        if prior is None:
            data = _Evidence(window=key, owner=owner, formats=set(candidates),
                             sampled_at=completed, searches={search: fingerprint})
        else:
            data = _read(prior, window, key)
            if owner != data.owner or data.formats != set(candidates):
                return False
            if search in data.searches:
                return data.searches[search] == fingerprint
            if started < data.sampled_at:
                return False
            data.sampled_at = completed
            data.searches[search] = fingerprint
        _remember_reserve(store, data, window, product, project)
        _collect(data, store, product, candidates, window.start)
        updated = data.model_dump(mode="json")
        _read(updated, window, key)
        return store.get(REFRESH_NAMESPACE, product) == record and store.replace_snapshots([
            (NAMESPACE, key, prior, updated),
        ])
    except Exception:
        # Optional telemetry must never cause a retry of a successful real search.
        return False


def summary(store: RuntimeStateStore, window: Window) -> dict:
    """Counts are lower bounds when incomplete. Coverage of all runs is checked by the caller."""
    from app.telegram_search_ab import tag

    try:
        key = tag(window)
        data = _read(store.get(NAMESPACE, key), window, key)
        counts = {}
        for kind in _FORMATS.values():
            size = len(getattr(data, kind))
            counts[kind] = size if size or kind in data.formats - data.partial else None
        total = len(data.channels) + len(data.groups)
        return {
            **counts, "searches": len(data.searches), "complete": not data.partial,
            "communities": total if total or not data.partial else None,
            "carried_addresses": len(data.carried) if data.carried or not data.partial else None,
            "shared_flood_wait": data.wait_totals(window.start, data.sampled_at),
        }
    except Exception:
        return {
            "searches": None, "channels": None, "groups": None, "communities": None,
            "carried_addresses": None, "complete": False, "shared_flood_wait": None,
        }


def consistent_histories(store: RuntimeStateStore, windows) -> bool:
    """The same eligible ID must have one origin and at most one credit in the whole trial."""
    from app.telegram_search_ab import tag

    try:
        windows = tuple(windows)
        if not windows or windows != schedule(windows[0].plan):
            return False
        history = {}
        backlog = {}
        binding = None
        for window in windows:
            key = tag(window)
            data = _read(store.get(NAMESPACE, key), window, key)
            if binding is None:
                binding = data.owner, data.formats
            if (data.partial or binding != (data.owner, data.formats)
                    or any(k not in data.backlog or data.backlog[k] > at for k, at in backlog.items())
                    or history.keys() & (data.channels | data.groups | data.carried)):
                return False
            backlog = data.backlog
            for token, origin in data.history.items():
                if history.setdefault(token, origin) != origin:
                    return False
        return True
    except Exception:
        return False
