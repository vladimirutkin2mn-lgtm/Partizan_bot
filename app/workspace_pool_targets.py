"""Sender-specific, local to one project, evidence for draft allocation.

Never import a project's research into the reusable catalog. A registry row
identifies a post, not the sender allowed to comment. The optional network
step reads only the exact current post and discussion as each selected user.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from json import dumps
from typing import TYPE_CHECKING, Literal
from uuid import UUID, uuid5

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from telethon import errors, types

from app.account_pool_store import PoolStore
from app.account_pool_telegram import _identity, _new_client
from app.community_catalog_legacy_audit import (
    _classify,
    _handle_conflicts,
    _latest_post,
    _native,
    _product_id,
    _valid_id,
)
from app.community_evidence_revision import evidence_guard
from app.community_targets import (
    ACCESS_NAMESPACE,
    RESTRICTION_NAMESPACE,
    AccountIdentity,
    CommunityTargets,
    TargetCandidate,
    TargetKey,
)
from app.config import Settings
from app.product_revisions import product_revision
from app.project_profile_assignments import CLAIMS
from app.provider_secret_store import TELEGRAM_SESSION_SECRET_PREFIX, ProviderSecretStore
from app.runtime_store import MemoryRuntimeStateStore, RuntimeStateStore, SnapshotChange
from app.telegram_audience_decisions import audience_revision
from app.telegram_client_publishing_impl import TelethonClientPublishTransport
from app.telegram_comment_access import preflight_comment_access
from app.telegram_community_promotion_rules import explicitly_prohibits_promotion
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
    TelegramCommunityRegistry,
)
from app.telegram_community_restrictions import (
    TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE,
    TELEGRAM_PUBLISHER_ACCESS_NAMESPACE,
)
from app.telegram_message_cadence import (
    CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
    TELEGRAM_ACCOUNT_MESSAGE_INTERVAL,
    TELEGRAM_CHANNEL_COMMENT_INTERVAL,
    telegram_message_history,
)
from app.telegram_processed_targets import processed_telegram_target_keys, telegram_target_keys
from app.telegram_saved_target_bridge import _MAX_NATIVE_CHECK_AGE, _utc
from app.telegram_target_selection import selection_row
from app.workspace_telegram_pool_grant import granted_application

if TYPE_CHECKING:
    from app.workspace_pool_candidates import SenderCandidate


SENDER_WAIT = "workspace_pool_sender_wait_v1"
_MAX_CHECKS = 5
_ACCESS_TTL = timedelta(minutes=15)


class PoolAccess(BaseModel):
    """Private short-lived evidence. Never construct from request data."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    publisher_id: int = Field(strict=True, gt=0)
    key: str
    snapshot_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    checked_at: AwareDatetime
    valid_until: AwareDatetime
    status: Literal[
        "READY", "NO_WRITE_ACCESS", "JOIN_REQUIRED", "NO_DISCUSSION", "PRECHECK_FAILED",
        "TARGET_CHANGED", "FLOOD_WAIT", "ACCOUNT_CHANGED",
    ]


@dataclass(frozen=True, slots=True)
class PoolTarget:
    candidate: TargetCandidate
    target: TargetKey
    url: str
    linked_discussion_id: int
    valid_until: datetime
    eligible_ids: tuple[int, ...]
    check_ids: tuple[int, ...]
    registry_id: str
    snapshot_id: str
    excerpt: str = field(repr=False)
    source_until: datetime
    sender_deadlines: tuple[tuple[int, datetime], ...]
    previous_post_id: int | None = None
    mode: str = "CHANNEL_COMMENT"
    access_reasons: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return self.target.key

    @property
    def peer_id(self) -> int:
        return self.candidate.community.peer_id

    @property
    def message_id(self) -> int:
        return self.candidate.post_id

    def can_schedule(self, publisher_id: int, at: datetime) -> bool:
        """A second sender's shorter observation must never shrink the baseline."""
        return publisher_id in self.eligible_ids and any(
            sender == publisher_id and at < expiry for sender, expiry in self.sender_deadlines
        )


@dataclass(frozen=True, slots=True)
class PoolTargets:
    targets: tuple[PoolTarget, ...]
    reasons: dict[str, int]
    observed: int
    fingerprint: str
    guards: tuple[SnapshotChange, ...] = field(repr=False)


def _digest(data) -> str:
    return sha256(dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _latest(rows, aliases, project, revisions, product_id, now, reasons):
    registry = TelegramCommunityRegistry(revisions)
    product = (revisions.get("product_intake", product_id) or {}).get("product") or {}
    revision = product_revision(product) if product.get("status") == "CONFIRMED" else None
    audience = audience_revision(revisions, product_id)
    peers = [_classify(row)[1] for row in rows]
    _, _, conflicts = _handle_conflicts(rows, aliases, peers)
    frequency = Counter(raw for row in rows if _valid_id(raw := _native(row).get("telegram_entity_id")))
    for row, peer in zip(rows, peers, strict=True):
        native = _native(row)
        if not peer or not row.get("id"):
            reasons["TARGET_UNVERIFIED"] += 1
        elif peer.key in conflicts or frequency[peer.peer_id] != 1:
            reasons["TARGET_CONFLICT"] += 1
        elif (not revision or not audience
              or registry.hydrate_metadata(row)["audience_decision"] != "CONFIRMED"):
            reasons["AUDIENCE_UNCONFIRMED"] += 1
        elif peer.kind != "CHANNEL" or native.get("action_target_mode") != "CHANNEL_COMMENT":
            reasons["FORMAT_UNAVAILABLE"] += 1
        elif explicitly_prohibits_promotion(native.get("about")):
            reasons["RESTRICTED"] += 1
        elif not (checked := _utc(native.get("source_checked_at"))) or not (
            checked <= now < checked + _MAX_NATIVE_CHECK_AGE
        ):
            reasons["TARGET_STALE"] += 1
        elif not _valid_id(native.get("linked_discussion_id")) or not (
            post := _latest_post(row, peer, revision, audience, now)
        ) or post[1] <= now:
            reasons["TARGET_UNVERIFIED"] += 1
        else:
            handle = selection_row("CHANNEL_COMMENT", native["action_target_url"], None).handle
            if not handle:
                reasons["TARGET_UNVERIFIED"] += 1
                continue
            # The digest binds cache entries to a single atomic registry observation,
            # including account-independent product and audience revisions.
            yield post[0], row, handle, post[1], _digest([project, product_id, revision, audience, row])


def _sender_access(store, item, now, snapshot_id, evidence, previous, checked):
    """A handle-only legacy READY never proves access to a specific post."""
    sender = item.account.native_account_id
    saved = [r for r in evidence if (
        r.publisher_id == sender and r.key == item.target.key and r.snapshot_id == snapshot_id
        and checked <= r.checked_at <= now < r.valid_until <= r.checked_at + _ACCESS_TTL
    )]
    if saved:
        latest = max(saved, key=lambda r: (r.checked_at, r.status != "READY"))
        return latest.status, latest.valid_until
    # A previous comment requires counting actual posts/album boundaries on Telethon.
    if item.allowed and previous is None:
        key = CommunityTargets._access_key(item.account, item.candidate)
        row = store.get(ACCESS_NAMESPACE, key) or {}
        if (row.get("account_key") == item.account.key and row.get("candidate_key") == item.candidate.key
                and row.get("read_state") == row.get("write_state") == "ALLOWED"
                and (at := _utc(row.get("checked_at"))) and checked <= at <= now
                and (expiry := _utc(row.get("expires_at"))) and now < expiry):
            return "READY", expiry
    return "ACCESS_UNVERIFIED", None


def _waiting(store, account, now):
    row = store.get(SENDER_WAIT, account)
    return bool(row and (not (until := _utc(row.get("until"))) or until > now))


def _barred_peers(store, project, rows, senders, now):
    """Consider aliases and the linked group, even when it has no current post."""
    handles = {
        str(r.get("community_handle") or "").casefold()
        for ns in (TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE, TELEGRAM_PUBLISHER_ACCESS_NAMESPACE)
        for r in store.list_namespace(ns, match={"project_id": project})
        if ns == TELEGRAM_COMMUNITY_RESTRICTION_NAMESPACE or r.get("status") == "NO_WRITE_ACCESS"
    }
    peers = set()
    for scope in ({"project_id": project}, {"scope": "PLATFORM"}, {"scope": "UNKNOWN"},
                  *({"account_key": sender.key} for sender in senders)):
        for restriction in store.list_namespace(RESTRICTION_NAMESPACE, match=scope):
            if restriction.get("candidate") is not None:
                continue  # P4 checks restrictions on a specific post separately.
            if restriction.get("status") == "CLEARED" and (
                at := _utc(restriction.get("reviewed_at"))
            ) and at <= now:
                continue
            peers.add(restriction.get("community_key"))
    for row in rows:
        peer = _classify(row)[1]
        if not peer:
            continue
        names = {str(_native(row).get("handle") or "").casefold()}
        names.update(a[7:].casefold() for a in row.get("aliases", []) if str(a).startswith("handle:"))
        if names & handles:
            peers.add(peer.key)
        if peer.key in peers and _valid_id(linked := _native(row).get("linked_discussion_id")):
            peers.add(f"TELEGRAM:CHANNEL:{linked}")
    return peers


def collect_pool_targets(
    store: RuntimeStateStore, *, project_id: UUID, publisher_ids: tuple[int, ...], now: datetime,
    evidence: Iterable[PoolAccess] = (), formats: dict[int, frozenset[str] | None] | None = None,
) -> PoolTargets:
    """Read-only. The caller has already verified the owner and selected the senders."""
    project = str(project_id)
    product = _product_id(store, project_id)
    evidence = tuple(evidence)
    senders = tuple(AccountIdentity(uid) for uid in dict.fromkeys(publisher_ids))
    revisions = MemoryRuntimeStateStore()
    guards = [evidence_guard(store)]
    for ns in ("product_intake", "icp_generation"):
        data = store.get(ns, product)
        if data:
            revisions.put(ns, product, data)
            guards.append((ns, product, data, data))
    rows = store.list_namespace(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, match={"product_id": product})
    aliases = store.list_namespace(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, match={"product_id": product})
    reasons = Counter()
    posts = list(_latest(rows, aliases, project, revisions, product, now, reasons))
    captured = CommunityTargets(store).capture(
        project_id, ((a, p[0]) for a in senders for p in posts), as_of=now,
    )
    reserved = [r for r in store.list_namespace(CLAIMS, match={"project_id": project})
                if r.get("status") != "PROVEN_NO_EFFECT"]
    blocked = _barred_peers(store, project, rows, senders, now)
    waiting = {s.native_account_id for s in senders if _waiting(store, s.key, now)}
    handled = processed_telegram_target_keys(store, UUID(product))
    # Load each account's receipts once. Do not query all projects once per post.
    receipts = MemoryRuntimeStateStore()
    recent_groups = set()
    for sender in senders:
        match = None if store.ephemeral else {"metadata": {"telegram_user_id": sender.native_account_id}}
        for i, receipt in enumerate(store.list_namespace(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE,
                                                         match=match)):
            if (receipt.get("metadata") or {}).get("telegram_user_id") == sender.native_account_id:
                receipts.put(CUSTOMER_TELEGRAM_PUBLISH_RECEIPT_NAMESPACE, f"{sender.key}:{i}", receipt)
                sent = _utc(receipt.get("published_at") or receipt.get("created_at"))
                if (receipt.get("outcome") == "EXECUTED" and sent
                        and sent + TELEGRAM_CHANNEL_COMMENT_INTERVAL > now):
                    recent_groups.add(receipt["metadata"].get("remote_peer_id"))
    result = []
    for candidate, row, handle, until, snapshot_id in posts:
        peer, message = candidate.community, candidate.post_id
        native = row["native_snapshot"]
        url = f"https://t.me/{handle}/{message}"
        items = [x for x in captured.evaluations if x.candidate == candidate]
        if not items or not items[0].target:
            reasons["TARGET_UNVERIFIED"] += 1
            continue
        target = items[0].target
        communities = {peer.key, f"TELEGRAM:CHANNEL:{native['linked_discussion_id']}"}
        if communities & blocked or any(set(x.reasons) - {"read_unknown", "write_unknown"} for x in items):
            # Never work around a restriction by changing author.
            reasons["RESTRICTED"] += 1
            continue
        if handled & telegram_target_keys("CHANNEL_COMMENT", url, peer.peer_id) or any(
            claim["target_key"] == target.key or (
                communities & {claim.get(key) for key in (
                    "community_key", "actual_community_key", "surface_community_key",
                )} and (claim.get("status") in {"UNKNOWN", "RESERVED"}
                        or (_utc(claim.get("slot_at")) or now) + TELEGRAM_CHANNEL_COMMENT_INTERVAL > now)
            ) for claim in reserved
        ):
            reasons["ALREADY_HANDLED"] += 1
            continue
        history = {
            uid: telegram_message_history(
                receipts, uid, comment_channel=handle, source_community_id=peer.peer_id,
            )
            for uid in publisher_ids
        }
        previous = max((p for _, _, p in history.values() if p), default=None)
        if (native["linked_discussion_id"] in recent_groups
                or any(at and at + TELEGRAM_CHANNEL_COMMENT_INTERVAL > now for _, at, _ in history.values())
                or previous and message <= previous + 2):
            reasons["CADENCE"] += 1
            continue
        deadlines, missing, access_reasons = [], [], []
        valid_until = until
        veto = False
        for item in items:
            uid = item.account.native_account_id
            if uid in waiting:
                access_reasons.append("FLOOD_WAIT")
                continue
            allowed = (formats or {}).get(uid)
            if allowed is not None and "COMMENT" not in allowed:
                access_reasons.append("FORMAT_UNAVAILABLE")
                continue
            last = history[uid][0]
            if last and last + TELEGRAM_ACCOUNT_MESSAGE_INTERVAL >= until:
                access_reasons.append("CADENCE")
                continue
            status, expiry = _sender_access(
                store, item, now, snapshot_id, evidence, previous, _utc(native["source_checked_at"]),
            )
            if expiry:
                valid_until = min(valid_until, expiry)
            if status == "READY":
                deadlines.append((uid, min(until, expiry)))
            else:
                access_reasons.append(status)
                if status in {"NO_WRITE_ACCESS", "NO_DISCUSSION", "TARGET_CHANGED"}:
                    veto = True
                if status == "ACCESS_UNVERIFIED":
                    missing.append(uid)
        if veto:
            reasons.update(s for s in access_reasons if s != "ACCESS_UNVERIFIED")
            continue
        reasons.update(access_reasons)
        latest = max(native["recent_context"], key=lambda msg: msg["message_id"])
        result.append(PoolTarget(
            candidate, target, url, native["linked_discussion_id"], valid_until,
            tuple(uid for uid, _ in deadlines), tuple(missing), row["id"], snapshot_id, latest["text"],
            until, tuple(deadlines), previous, access_reasons=tuple(access_reasons),
        ))
        guards.append((TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], row, row))
    result.sort(key=lambda t: t.key)
    fingerprint = _digest([project, product, publisher_ids, reasons, [
        [t.key, t.snapshot_id, [(uid, at.isoformat()) for uid, at in t.sender_deadlines],
         t.check_ids, t.valid_until.isoformat()] for t in result
    ]])
    return PoolTargets(tuple(result), dict(reasons), len(rows), fingerprint, tuple(guards))


def _session(store, settings, project, candidate, current, application):
    if candidate == current:
        connection = store.get("customer_telegram_connection", str(project)) or {}
        reference = connection.get("secret_reference", "")
        if (connection.get("telegram_user_id") != candidate.identity.native_account_id
                or connection.get("status") != "ACTIVE"
                or not reference.startswith(TELEGRAM_SESSION_SECRET_PREFIX)):
            return None
        return ProviderSecretStore(store=store, settings=settings).get(reference)
    pool = PoolStore(store, settings)
    account = pool.get_account(candidate.account_id)
    session = pool.get_session(account["session_ids"]["PUBLISH"])
    if (
        session["native_id"] != candidate.identity.native_account_id
        or session["account_id"] != candidate.account_id or account["revision"] != candidate.account_revision
        or session["revision"] != candidate.session_revision or session["status"] != "ACTIVE"
        or session["role"] != "PUBLISH" or session["application_id"] != application.name
        or session["application_revision"] != application.revision
    ):
        return None
    return pool.read_secret(session["secret_ref"])


class _DiscussionProbe:
    """Observe provider waits even when preflight_comment_access normalizes exceptions."""

    def __init__(self, client):
        self.client = client
        self.wait = None

    async def _read(self, call, arg):
        try:
            return await call(arg)
        except errors.FloodError as exc:
            self.wait = exc
            raise

    async def __call__(self, request):
        return await self._read(self.client, request)

    async def get_entity(self, key):
        return await self._read(self.client.get_entity, key)


async def _check_comment(client, post):
    handle = post.url.split("/")[-2]
    entity = await client.get_entity(f"@{handle}")
    if (not isinstance(entity, types.Channel) or entity.id != post.peer_id
            or not entity.broadcast or entity.megagroup):
        return "TARGET_CHANGED"
    # A gap in numeric message IDs alone does not prove there were two distinct posts.
    messages = await client.get_messages(entity, limit=4 if post.previous_post_id else 1)
    latest = messages[0] if messages else None
    if (not latest or latest.id != post.message_id
            or str(getattr(latest, "message", "") or "").strip() != post.excerpt.strip()):
        return "TARGET_CHANGED"
    if post.previous_post_id:
        TelethonClientPublishTransport._require_channel_post_gap(
            messages, latest, post.previous_post_id, latest.id,
        )
    replies = getattr(latest, "replies", None)
    if (getattr(replies, "comments", None) is not True
            or getattr(replies, "channel_id", None) not in {None, post.linked_discussion_id}):
        return "NO_DISCUSSION"
    probe = _DiscussionProbe(client)
    result = await preflight_comment_access(probe, entity)
    if probe.wait:
        raise probe.wait
    if result.status == "READY" and result.linked_chat_id != post.linked_discussion_id:
        return "TARGET_CHANGED"
    return result.status


def _record_wait(store, account, now, error):
    delay = getattr(error, "seconds", None)
    seconds = delay if type(delay) is int and delay > 0 else 3600
    until = now + timedelta(seconds=seconds)
    # A competing shorter wait must never shorten this account's cooldown.
    for _ in range(3):
        old = store.get(SENDER_WAIT, account)
        if old and (_utc(old["until"]) or until) >= until:
            return
        if store.replace_snapshots([(SENDER_WAIT, account, old, {"until": until.isoformat()})]):
            return


async def check_pool_sender(
    store: RuntimeStateStore, settings: Settings, owner: UUID, project: UUID, candidate: SenderCandidate,
    snapshot: PoolTargets, *, now: datetime, still_allowed: Callable[[], bool],
) -> tuple[PoolAccess, ...]:
    """Explicitly opted-in caller only. Never log in, join, post or edit a profile."""
    from app.workspace_pool_candidates import workspace_candidates

    uid = candidate.identity.native_account_id
    requested = {t.snapshot_id for t in snapshot.targets if uid in t.check_ids}
    if not requested or still_allowed() is not True:
        return ()
    senders = workspace_candidates(store, settings, owner, project, now=now)
    if (not senders.current or "COMMENT" not in senders.current.formats
            or candidate not in (senders.current, *senders.pool)):
        return ()
    # Rebuild from live project rows. Never execute a caller-supplied URL.
    formats = {s.identity.native_account_id: s.formats for s in (senders.current, *senders.pool)}
    fresh = collect_pool_targets(store, project_id=project, publisher_ids=tuple(formats),
                                 now=now, formats=formats)
    targets = tuple(
        t for t in fresh.targets if uid in t.check_ids and t.snapshot_id in requested
    )[:_MAX_CHECKS]
    if not targets or still_allowed() is not True:
        return ()

    def result(post, status):
        return PoolAccess(
            publisher_id=uid, key=post.key, snapshot_id=post.snapshot_id, checked_at=now,
            valid_until=min(post.source_until, now + _ACCESS_TTL), status=status,
        )

    account = candidate.identity.key
    if _waiting(store, account, now):
        return tuple(result(t, "FLOOD_WAIT") for t in targets)
    checked = []
    failure = "PRECHECK_FAILED"
    client = None
    try:
        application = granted_application(store, settings, owner, project)
        if not application or still_allowed() is not True:
            return ()
        session = _session(store, settings, project, candidate, senders.current, application)
        if not session or still_allowed() is not True:
            return ()
        client = _new_client(application, session)
        async with asyncio.timeout(20):
            await client.connect()
            actual = await _identity(client)
            if (actual.native_account_id != uid
                    or candidate.username and (actual.username or "").casefold()
                    != candidate.username.lstrip("@").casefold()):
                return tuple(result(t, "ACCOUNT_CHANGED") for t in targets)
            for post in targets:
                if still_allowed() is not True:
                    return ()
                try:
                    status = await _check_comment(client, post)
                except errors.FloodError:
                    raise
                except (errors.UserBannedInChannelError, errors.ChatWriteForbiddenError):
                    status = "NO_WRITE_ACCESS"
                except Exception:
                    status = "PRECHECK_FAILED"
                if status == "NO_WRITE_ACCESS":
                    # Explicit Telegram denials outlive our short cache. P4 applies the
                    # restriction to this sender and the originating project until review.
                    CommunityTargets(store).record_restriction(
                        restriction_id=uuid5(project, f"{account}:{post.snapshot_id}:{now.isoformat()}"),
                        scope="ACCOUNT", account=candidate.identity, project_id=project,
                        community=post.candidate.community, source="PROVIDER",
                        observed_at=now, reason_code="WRITE_FORBIDDEN",
                    )
                checked.append(result(post, status))
    except errors.FloodError as exc:
        _record_wait(store, account, now, exc)
        failure = "FLOOD_WAIT"
        checked.clear()
    except Exception:
        # No RPC exceptions, session details or messages cross this boundary.
        checked.clear()
    finally:
        if client is not None:
            with suppress(Exception):
                async with asyncio.timeout(3):
                    await client.disconnect()
    if still_allowed() is not True:
        return ()
    return (*checked, *(result(t, failure) for t in targets[len(checked):]))
