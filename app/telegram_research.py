from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal, Protocol

from app import telegram_search_ab as ab
from app.config import Settings, get_settings
from app.telegram_public_post_links import hub_public_handles, is_community_candidate, message_references

ACTION_TARGET_FRESHNESS_SECONDS = 14 * 24 * 60 * 60
# Older group observations could count membership events as recent activity.
GROUP_EVIDENCE_VERSION = 1
# Preserve full Telegram message body, up to the native plain-text limit.
SAVED_TELEGRAM_POST_MAX_CHARS = 4096
# Telegram albums contain up to ten media messages. Only inspect siblings
# when the single newest native message declares a grouped_id.
MAX_LATEST_ALBUM_SIBLINGS = 9
# The ordinary check reads one entry. Only a service or outgoing entry
# warrants a second request, within the usual four-entry group sample.
MAX_GROUP_EVENT_LOOKBACK = 3
MAX_RECOMMENDATION_PEERS = 100
MAX_HUB_HISTORY = 50
MAX_HUB_HANDLES = 120
HUB_POST_MAX_AGE = timedelta(days=90)
MIN_HUB_HANDLES = 3


async def latest_group_entry(client, peer, entity_id: int, newest, *, expected_id: int | None = None):
    """Read through service events. A publisher's own post still vetoes an exact target."""
    def skip(entry):
        return (getattr(entry, "action", None) is not None
                or (expected_id is None and getattr(entry, "out", False)))

    source = getattr(newest, "peer_id", None)
    if source is not None and getattr(source, "channel_id", None) != entity_id:
        raise ValueError("Unexpected Telegram group")
    if newest is None or not skip(newest):
        return newest

    def checked_id(entry):
        mid = getattr(entry, "id", None)
        if (type(mid) is not int or mid <= 0
                or getattr(getattr(entry, "peer_id", None), "channel_id", None) != entity_id):
            raise ValueError("Unverified Telegram group history")
        return mid

    cursor = checked_id(newest)
    if expected_id is not None and cursor <= expected_id:
        return None
    ab.check_transport("inspect")
    older = await client.get_messages(peer, limit=MAX_GROUP_EVENT_LOOKBACK, offset_id=cursor)
    for entry in (older or [])[:MAX_GROUP_EVENT_LOOKBACK]:
        mid = checked_id(entry)
        if mid >= cursor:
            raise ValueError("Unordered Telegram group history")
        cursor = mid
        if not skip(entry):
            return entry
    return None


class TelegramResearchError(RuntimeError):
    pass


class TelegramResearchUnavailableError(TelegramResearchError):
    # A failed username resolution must not be counted as a recommendations RPC.
    recommendation_requested = False


class TelegramFloodWaitError(TelegramResearchUnavailableError):
    """Preserve Telegram's complete wait duration; never sleep in a worker."""

    def __init__(self, seconds: int):
        super().__init__("TELEGRAM_FLOOD_WAIT")
        self.seconds = max(1, int(seconds))


class TelegramSurfaceKind(StrEnum):
    CHANNEL = "CHANNEL"
    GROUP = "GROUP"


class SurfaceAvailability(StrEnum):
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class TelegramRecentContext:
    message_id: int
    text: str
    published_at: datetime | None
    url: str | None
    matched_terms: tuple[str, ...] = ()
    source_text_chars: int | None = None
    text_truncated: bool = False
    linked_post_urls: tuple[str, ...] = ()
    media_present: bool = False
    media_kind: str | None = None
    album_group_id: int | None = None
    album_caption_source_id: int | None = None
    album_members_inspected: int = 1
    linked_community_urls: tuple[str, ...] = ()
    linked_url_exclusions: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class TelegramCommunitySnapshot:
    entity_id: int
    username: str
    title: str
    kind: TelegramSurfaceKind
    url: str
    about: str = ""
    member_count: int | None = None
    source_checked_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_activity_at: datetime | None = None
    comment_surface: SurfaceAvailability = SurfaceAvailability.UNKNOWN
    reply_surface: SurfaceAvailability = SurfaceAvailability.UNKNOWN
    standalone_post_surface: SurfaceAvailability = SurfaceAvailability.UNKNOWN
    linked_discussion_id: int | None = None
    action_target_url: str | None = None
    recent_context: tuple[TelegramRecentContext, ...] = ()
    telegram_peer_type: Literal["CHANNEL"] | None = None
    # Only used to retain a recent language observation. Never a reply target.
    group_event_only_id: int | None = None
    # A group may expose its public parent in the same GetFullChannel response.
    linked_broadcast_handle: str | None = None


@dataclass(frozen=True, slots=True)
class TelegramKnownCommunityInspection:
    handle: str
    status: str
    snapshot: TelegramCommunitySnapshot | None = None


@dataclass(frozen=True, slots=True)
class TelegramHubPost:
    post_id: int
    handles: tuple[str, ...]


class PartialTelegramSnapshots(list[TelegramCommunitySnapshot]):
    """Usable snapshots from a search in which other eligible peers failed inspection."""


# Direct inspection deliberately does not use contacts.Search.
class TelegramResearchTransport(Protocol):
    async def inspect_known(
        self, handles: list[str], *, recent_message_limit: int
    ) -> list[TelegramKnownCommunityInspection]: ...

    async def discover_public(
        self,
        query: str,
        known_handles: list[str],
        *,
        result_limit: int,
        recent_message_limit: int,
    ) -> list[TelegramCommunitySnapshot]: ...


class UnavailableTelegramResearchTransport:
    def __init__(self, reason: str) -> None:
        self._reason = reason

    async def discover_public(
        self,
        query: str,
        known_handles: list[str],
        *,
        result_limit: int,
        recent_message_limit: int,
    ) -> list[TelegramCommunitySnapshot]:
        del query, known_handles, result_limit, recent_message_limit
        raise TelegramResearchUnavailableError(self._reason)


class TelegramResearchConnector:
    """Bounded, read-only Telegram research boundary.

    This type deliberately has no send/join/invite methods. A research session can
    discover and inspect public communities, but it cannot authorize publishing.
    """

    def __init__(
        self,
        transport: TelegramResearchTransport,
        *,
        result_limit: int = 5,
        known_handle_limit: int = 3,
        recent_message_limit: int = 4,
        query_length_limit: int = 96,
    ) -> None:
        self._transport = transport
        self._result_limit = max(1, min(result_limit, 10))
        self._known_handle_limit = max(0, min(known_handle_limit, 5))
        self._recent_message_limit = max(0, min(recent_message_limit, 8))
        self._query_length_limit = max(16, min(query_length_limit, 160))
        self._lock = asyncio.Lock()

    @property
    def known_handle_limit(self) -> int:
        return self._known_handle_limit

    @property
    def supports_channel_recommendations(self) -> bool:
        return (
            self.known_handle_limit > 0
            and getattr(self._transport, "supports_channel_recommendations", False) is True
            and callable(getattr(self._transport, "recommend_public_channels", None))
        )

    @property
    def supports_channel_hubs(self) -> bool:
        return (
            self.known_handle_limit > 0
            and getattr(self._transport, "supports_channel_hubs", False) is True
            and callable(getattr(self._transport, "find_public_channel_hubs", None))
        )

    async def find_public_channel_hubs(
        self, *, seed_entity_id: int, seed_handle: str,
    ) -> list[TelegramHubPost] | None:
        """Read a verified public source's bounded history, never in A/B dispatch."""
        if not self.supports_channel_hubs:
            raise TelegramResearchUnavailableError("Telegram public channel hubs are unavailable")
        if type(seed_entity_id) is not int or seed_entity_id <= 0 or not isinstance(seed_handle, str):
            return None
        handle = seed_handle.strip().removeprefix("@")
        if not handle.isascii() or not is_community_candidate(handle.lower()):
            return None
        async with self._lock:
            if ab.check_transport():
                raise TelegramResearchUnavailableError("Telegram hubs are not part of search assignments")
            return await self._transport.find_public_channel_hubs(
                seed_entity_id=seed_entity_id, seed_handle=handle.lower(),
            )

    async def recommend_public_channels(
        self, *, seed_entity_id: int, seed_handle: str,
    ) -> list[tuple[int, tuple[str, ...]]] | None:
        """None means the seed was not verified. An empty list means a completed lookup."""
        if not self.supports_channel_recommendations:
            raise TelegramResearchUnavailableError("Telegram channel recommendations are unavailable")
        if type(seed_entity_id) is not int or seed_entity_id <= 0 or not isinstance(seed_handle, str):
            return None
        handle = seed_handle.strip().removeprefix("@")
        if not handle.isascii() or not is_community_candidate(handle.lower()):
            return None
        async with self._lock:
            ab.check_transport("similar")
            return await self._transport.recommend_public_channels(
                seed_entity_id=seed_entity_id, seed_handle=handle.lower(),
            )

    async def inspect_known(self, handles: list[str]) -> list[TelegramKnownCommunityInspection]:
        """Initial/unknown-audience research keeps its normal short sample."""
        return await self._inspect_known(handles, recent_message_limit=self._recent_message_limit)

    async def inspect_latest_known(self, handles: list[str]) -> list[TelegramKnownCommunityInspection]:
        """For a qualified peer keep one post or one incoming group message."""
        return await self._inspect_known(handles, recent_message_limit=1)

    async def _inspect_known(
        self, handles: list[str], *, recent_message_limit: int
    ) -> list[TelegramKnownCommunityInspection]:
        if not self.known_handle_limit:
            return []
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in handles:
            handle = str(raw or "").strip().lstrip("@").lower()
            if not handle or handle in seen:
                continue
            seen.add(handle)
            normalized.append(handle)
            if len(normalized) >= self.known_handle_limit:
                break
        if not normalized:
            return []
        method = getattr(self._transport, "inspect_known", None)
        if not callable(method):
            raise TelegramResearchUnavailableError(
                "Telegram research transport does not support direct known-peer inspection"
            )
        async with self._lock:
            return await method(
                normalized,
                recent_message_limit=recent_message_limit,
            )

    async def discover(
        self,
        *,
        query: str,
        known_handles: list[str] | None = None,
        excluded_handles: set[str] | None = None,
        excluded_entity_ids: set[int] | None = None,
        search_surface: str | None = None,
    ) -> list[TelegramCommunitySnapshot]:
        normalized_query = " ".join(query.split()).strip()[: self._query_length_limit]
        if not normalized_query:
            return []
        excluded_handles = {h.lstrip("@").casefold() for h in excluded_handles or set()}
        excluded_entity_ids = excluded_entity_ids or set()
        normalized_handles: list[str] = []
        seen: set[str] = set()
        for raw in known_handles or []:
            if len(normalized_handles) >= self.known_handle_limit:
                break
            handle = raw.strip().lstrip("@").lower()
            if not handle or handle in seen or handle in excluded_handles:
                continue
            seen.add(handle)
            normalized_handles.append(handle)
        async with self._lock:
            exclusions = {}
            if getattr(self._transport, "supports_peer_exclusions", False):
                exclusions = {
                    "excluded_handles": excluded_handles,
                    "excluded_entity_ids": excluded_entity_ids,
                }
            if search_surface and getattr(self._transport, "supports_surface_priority", False):
                exclusions["search_surface"] = search_surface
            ab.check_transport("native")
            snapshots = await self._transport.discover_public(
                normalized_query,
                normalized_handles,
                result_limit=self._result_limit,
                recent_message_limit=self._recent_message_limit,
                **exclusions,
            )
        deduped: dict[int, TelegramCommunitySnapshot] = {}
        for snapshot in snapshots:
            if (
                snapshot.entity_id in excluded_entity_ids
                or str(snapshot.username or "").casefold() in excluded_handles
            ):
                continue
            existing = deduped.get(snapshot.entity_id)
            if existing is None or self._freshness_key(snapshot) > self._freshness_key(existing):
                deduped[snapshot.entity_id] = snapshot
        selected = sorted(
            deduped.values(),
            key=lambda item: (self._freshness_key(item), item.entity_id),
            reverse=True,
        )[: self._result_limit + self._known_handle_limit]
        if isinstance(snapshots, PartialTelegramSnapshots):
            return PartialTelegramSnapshots(selected)
        return selected

    def _freshness_key(self, snapshot: TelegramCommunitySnapshot) -> datetime:
        return snapshot.last_activity_at or datetime.min.replace(tzinfo=UTC)


class TelethonTelegramResearchTransport:
    """Authorised user-session transport for public Telegram research only."""

    supports_peer_exclusions = True
    supports_surface_priority = True
    supports_channel_recommendations = True
    supports_channel_hubs = True

    def __init__(self, *, api_id: int, api_hash: str, session_string: str) -> None:
        if api_id <= 0 or not api_hash.strip() or not session_string.strip():
            raise ValueError("Telegram research credentials are incomplete")
        self._api_id = api_id
        self._api_hash = api_hash
        self._session_string = session_string

    @classmethod
    def _broadcast_names(cls, peer) -> tuple[str, ...]:
        from telethon.tl.types import Channel

        if (
            not isinstance(peer, Channel) or type(peer.id) is not int or peer.id <= 0
            or not peer.broadcast or peer.megagroup or peer.gigagroup or peer.forum or peer.monoforum
        ):
            return ()
        return tuple(name for name in cls._public_usernames(peer) if is_community_candidate(name))

    async def find_public_channel_hubs(
        self, *, seed_entity_id: int, seed_handle: str,
    ) -> list[TelegramHubPost] | None:
        """Resolve one public channel and read one small window; no joins or LLM."""
        from telethon import TelegramClient
        from telethon.errors import (
            FloodPremiumWaitError,
            FloodWaitError,
            UsernameInvalidError,
            UsernameNotOccupiedError,
        )
        from telethon.sessions import StringSession
        from telethon.tl.functions.contacts import ResolveUsernameRequest
        from telethon.tl.functions.messages import GetHistoryRequest
        from telethon.tl.types import InputPeerChannel, PeerChannel

        if (type(seed_entity_id) is not int or seed_entity_id <= 0 or not isinstance(seed_handle, str)
                or not seed_handle.isascii() or not is_community_candidate(seed_handle)):
            return None
        history_requested = False
        client = None
        try:
            if ab.check_transport():
                raise TelegramResearchUnavailableError("Telegram hubs are not part of search assignments")
            client = TelegramClient(
                StringSession(self._session_string), self._api_id, self._api_hash,
                request_retries=0, connection_retries=0, auto_reconnect=False,
                flood_sleep_threshold=0, receive_updates=False,
            )
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramResearchUnavailableError("Telegram research session is not authorized")
            try:
                if ab.check_transport():
                    raise TelegramResearchUnavailableError("Telegram hubs are not part of search assignments")
                resolved = await client(ResolveUsernameRequest(username=seed_handle))
            except (UsernameInvalidError, UsernameNotOccupiedError):
                return None
            if not isinstance(resolved.peer, PeerChannel) or resolved.peer.channel_id != seed_entity_id:
                return None
            seed = next((peer for peer in resolved.chats if peer.id == seed_entity_id), None)
            seed_names = self._broadcast_names(seed)
            expired = {item.username.casefold() for item in getattr(seed, "usernames", None) or ()
                       if getattr(item, "expired", False) and item.username}
            seed_names = tuple(name for name in seed_names if name not in expired)
            if (
                seed_handle not in seed_names or seed.min or seed.restricted or seed.scam or seed.fake
                or seed.noforwards or type(seed.access_hash) is not int or not seed.access_hash
            ):
                return None
            if ab.check_transport():
                raise TelegramResearchUnavailableError("Telegram hubs are not part of search assignments")
            # Telethon's get_messages iterator may paginate when the server
            # omits entries. A single raw GetHistoryRequest is a strict bound.
            # The exact resolved peer avoids another entity lookup.
            history_requested = True
            history = await client(GetHistoryRequest(
                peer=InputPeerChannel(seed.id, seed.access_hash), offset_id=0, offset_date=None,
                add_offset=0, limit=MAX_HUB_HISTORY, max_id=0, min_id=0, hash=0,
            ))
            messages = history.messages
            now = datetime.now(UTC)
            hubs = []
            seen = set()
            observed_posts = set()
            for message in (messages or [])[:MAX_HUB_HISTORY]:
                post_id = getattr(message, "id", None)
                source = getattr(message, "peer_id", None)
                if source is None:
                    continue
                if not isinstance(source, PeerChannel) or source.channel_id != seed_entity_id:
                    raise TelegramResearchUnavailableError("Unexpected Telegram hub history source")
                date = self._aware(getattr(message, "date", None))
                if (
                    type(post_id) is not int or post_id <= 0 or post_id in observed_posts
                    or not date or not timedelta(0) <= now - date <= HUB_POST_MAX_AGE
                    or getattr(message, "action", None) is not None or getattr(message, "noforwards", False)
                ):
                    continue
                observed_posts.add(post_id)
                handles = hub_public_handles(message, own_handles=seed_names)
                if len(handles) < MIN_HUB_HANDLES:
                    continue
                new = tuple(handle for handle in handles if handle not in seen)[:MAX_HUB_HANDLES - len(seen)]
                if new:
                    hubs.append(TelegramHubPost(post_id=post_id, handles=new))
                    seen.update(new)
                if len(seen) == MAX_HUB_HANDLES:
                    break
            return hubs
        except TelegramResearchUnavailableError as exc:
            exc.history_requested = history_requested
            raise
        except (FloodWaitError, FloodPremiumWaitError) as exc:
            error = TelegramFloodWaitError(exc.seconds)
            error.history_requested = history_requested
            raise error from None
        except Exception as exc:
            error = TelegramResearchUnavailableError(f"Telegram hub lookup failed: {type(exc).__name__}")
            error.history_requested = history_requested
            raise error from None
        finally:
            if client is not None:
                with suppress(Exception):
                    await client.disconnect()

    async def recommend_public_channels(
        self, *, seed_entity_id: int, seed_handle: str,
    ) -> list[tuple[int, tuple[str, ...]]] | None:
        """Resolve a single public seed and request recommendations without joining or reading posts."""
        from telethon import TelegramClient
        from telethon.errors import (
            FloodPremiumWaitError,
            FloodWaitError,
            UsernameInvalidError,
            UsernameNotOccupiedError,
        )
        from telethon.sessions import StringSession
        from telethon.tl.functions.channels import GetChannelRecommendationsRequest
        from telethon.tl.functions.contacts import ResolveUsernameRequest
        from telethon.tl.types import InputChannel, PeerChannel

        requested = False
        client = None
        try:
            client = TelegramClient(
                StringSession(self._session_string), self._api_id, self._api_hash,
                request_retries=0, connection_retries=0, auto_reconnect=False,
                flood_sleep_threshold=0, receive_updates=False,
            )
            await client.connect()
            if not await client.is_user_authorized():
                raise TelegramResearchUnavailableError("Telegram research session is not authorized")
            # StringSession has no persistent peer cache. Resolve explicitly and check both
            # identities before using a transient access hash. An omitted channel would
            # request account-wide suggestions, which are never appropriate here.
            try:
                ab.check_transport("similar")
                resolved = await client(ResolveUsernameRequest(username=seed_handle))
            except (UsernameInvalidError, UsernameNotOccupiedError):
                return None
            if not isinstance(resolved.peer, PeerChannel) or resolved.peer.channel_id != seed_entity_id:
                return None
            seed = next((peer for peer in resolved.chats if peer.id == seed_entity_id), None)
            seed_names = self._broadcast_names(seed)
            if (
                seed_handle not in seed_names or seed.min
                or type(seed.access_hash) is not int or not seed.access_hash
            ):
                return None
            channel = InputChannel(seed.id, seed.access_hash)
            ab.check_transport("similar")
            requested = True
            result = await client(GetChannelRecommendationsRequest(channel=channel))
            peers = {}
            linked = set()
            for peer in result.chats[:MAX_RECOMMENDATION_PEERS]:
                names = self._broadcast_names(peer)
                if not names or peer.id == seed_entity_id or set(names).intersection(seed_names):
                    continue
                peers.setdefault(peer.id, {}).update(dict.fromkeys(names))
                if self._preferred_peer(peer, "CHANNEL"):
                    linked.add(peer.id)
            # Preserve Telegram's order within each tier. A linked discussion
            # is only a reason to inspect earlier, never permission to comment.
            order = sorted(peers, key=lambda key: key not in linked)
            return [(key, tuple(peers[key])) for key in order]
        except TelegramResearchUnavailableError:
            raise
        except (FloodWaitError, FloodPremiumWaitError) as exc:
            error = TelegramFloodWaitError(exc.seconds)
            error.recommendation_requested = requested
            raise error from None
        except Exception as exc:
            error = TelegramResearchUnavailableError(f"Telegram channel lookup failed: {type(exc).__name__}")
            error.recommendation_requested = requested
            raise error from None
        finally:
            if client is not None:
                # A cleanup error must not hide Telegram's original wait duration.
                with suppress(Exception):
                    await client.disconnect()

    async def discover_public(
        self,
        query: str,
        known_handles: list[str],
        *,
        result_limit: int,
        recent_message_limit: int,
        excluded_handles: set[str] | None = None,
        excluded_entity_ids: set[int] | None = None,
        search_surface: str | None = None,
    ) -> list[TelegramCommunitySnapshot]:
        try:
            from telethon import TelegramClient
            from telethon.errors import (
                ChannelInvalidError,
                ChannelPrivateError,
                FloodWaitError,
                PeerIdInvalidError,
                UsernameInvalidError,
                UsernameNotOccupiedError,
            )
            from telethon.sessions import StringSession
            from telethon.tl.functions.channels import GetFullChannelRequest
            from telethon.tl.functions.contacts import SearchRequest
            from telethon.tl.types import Channel
        except ImportError as exc:  # pragma: no cover - dependency contract
            raise TelegramResearchUnavailableError("Telethon is not installed for Telegram research") from exc

        try:
            session = StringSession(self._session_string)
            options = (dict(request_retries=0, connection_retries=0, auto_reconnect=False,
                            flood_sleep_threshold=0, receive_updates=False)
                       if ab.check_transport("native") else {})
            client = TelegramClient(session, self._api_id, self._api_hash, **options)
        except Exception as exc:
            raise TelegramResearchUnavailableError(
                "Telegram research session could not be initialized"
            ) from exc

        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise TelegramResearchUnavailableError("Telegram research session is not authorized")

            excluded_handles = excluded_handles or set()
            excluded_entity_ids = excluded_entity_ids or set()
            peer_errors = (
                ValueError, TypeError, ChannelInvalidError, ChannelPrivateError,
                PeerIdInvalidError, UsernameInvalidError, UsernameNotOccupiedError,
            )
            entities: dict[int, tuple[object, str]] = {}
            inspection_failed = False
            # contacts.Search has no offset. Overfetch public identities in one
            # bounded request, without increasing the number of peer inspections.
            search_limit = min(100, result_limit + len(excluded_handles) + len(excluded_entity_ids))
            ab.check_transport("native")
            search_result = await client(SearchRequest(q=query, limit=search_limit))
            for entity in getattr(search_result, "chats", []) or []:
                names = self._public_usernames(entity) if isinstance(entity, Channel) else ()
                if not names or excluded_handles.intersection(names) or entity.id in excluded_entity_ids:
                    continue
                entities.setdefault(int(entity.id), (entity, names[0]))
            # The query may be a neutral title. Use the planner's actual shortage,
            # never infer permission or audience fit from a lightweight search hit.
            if len(entities) > result_limit:
                ordered = list(entities)
                if search_surface in {"CHANNEL", "GROUP"}:
                    ordered.sort(key=lambda key: not self._preferred_peer(entities[key][0], search_surface))
                entities = {key: entities[key] for key in ordered[:result_limit]}

            # Known public handles come from external evidence such as web search. Resolve
            # only a very small bounded set because Telegram username resolution is rate-limited.
            for handle in known_handles:
                if handle.casefold() in excluded_handles:
                    continue
                try:
                    ab.check_transport("inspect")
                    entity = await client.get_entity(f"@{handle}")
                except peer_errors:
                    inspection_failed = True
                    continue
                names = self._public_usernames(entity) if isinstance(entity, Channel) else ()
                if (
                    names
                    and not excluded_handles.intersection(names)
                    and entity.id not in excluded_entity_ids
                ):
                    public_name = handle.casefold() if handle.casefold() in names else names[0]
                    entities[int(entity.id)] = (entity, public_name)

            snapshots: list[TelegramCommunitySnapshot] = []
            for entity, public_name in list(entities.values())[: result_limit + len(known_handles)]:
                try:
                    ab.check_transport("inspect")
                    input_entity = await client.get_input_entity(entity)
                    ab.check_transport("inspect")
                    full = await client(GetFullChannelRequest(input_entity))
                    ab.check_transport("inspect")
                    messages = await client.get_messages(
                        input_entity,
                        limit=recent_message_limit,
                    )
                    snapshots.append(
                        self._snapshot(
                            entity,
                            full,
                            list(messages or []),
                            query=query,
                            public_name=public_name,
                        )
                    )
                except peer_errors:
                    inspection_failed = True
                    continue
            if inspection_failed:
                if not snapshots:
                    raise TelegramResearchUnavailableError("Telegram candidates could not be inspected")
                return PartialTelegramSnapshots(snapshots)
            return snapshots
        except TelegramResearchUnavailableError:
            raise
        except FloodWaitError as exc:
            raise TelegramFloodWaitError(exc.seconds) from None
        except Exception as exc:
            # Provider errors are surfaced to Audience Intelligence. Generic web evidence
            # may still be retained, but native Telegram evidence is never fabricated.
            raise TelegramResearchUnavailableError(
                f"Telegram native research failed: {type(exc).__name__}"
            ) from exc
        finally:
            await client.disconnect()

    async def inspect_known(
        self, handles: list[str], *, recent_message_limit: int
    ) -> list[TelegramKnownCommunityInspection]:
        """Resolve saved peers directly without a Telegram search query."""
        try:
            from telethon import TelegramClient
            from telethon.errors import FloodWaitError
            from telethon.sessions import StringSession
            from telethon.tl.functions.channels import GetFullChannelRequest
            from telethon.tl.types import Channel
        except ImportError as exc:
            raise TelegramResearchUnavailableError("Telethon is not installed for Telegram research") from exc

        options = (dict(request_retries=0, connection_retries=0, auto_reconnect=False,
                        flood_sleep_threshold=0, receive_updates=False)
                   if ab.check_transport("inspect") else {})
        client = TelegramClient(StringSession(self._session_string), self._api_id, self._api_hash, **options)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise TelegramResearchUnavailableError("Telegram research session is not authorized")
            inspections: list[TelegramKnownCommunityInspection] = []
            for handle in handles:
                try:
                    ab.check_transport("inspect")
                    entity = await client.get_entity(f"@{handle}")
                    names = self._public_usernames(entity) if isinstance(entity, Channel) else ()
                    if not names:
                        inspections.append(TelegramKnownCommunityInspection(handle, "NOT_FOUND"))
                        continue
                    peer = await client.get_input_entity(entity)
                    ab.check_transport("inspect")
                    full = await client(GetFullChannelRequest(peer))
                    ab.check_transport("inspect")
                    messages = list(await client.get_messages(peer, limit=recent_message_limit) or [])
                    inspect_album = recent_message_limit == 1
                    if entity.megagroup and recent_message_limit == 1 and messages:
                        latest = await latest_group_entry(client, peer, entity.id, messages[0])
                        if latest is not None:
                            messages = [latest]
                        else:
                            # Keep the event for language continuity only. Never read its media.
                            inspect_album = False
                    # One visible album may have several Telegram message IDs.
                    # Never read other posts for ordinary latest-only targets.
                    companions = await self._latest_album_companions(
                        client,
                        peer,
                        messages,
                        latest_only=inspect_album,
                    )
                    inspections.append(
                        TelegramKnownCommunityInspection(
                            handle,
                            "VERIFIED",
                            self._snapshot(
                                entity,
                                full,
                                messages,
                                query="",
                                album_companions=companions,
                                public_name=handle.casefold() if handle.casefold() in names else names[0],
                            ),
                        )
                    )
                except FloodWaitError as exc:
                    # Caller persists the exact wait for all products sharing
                    # this research session; never truncate or sleep here.
                    raise TelegramFloodWaitError(exc.seconds) from None
                except Exception:
                    # Failure to resolve a known peer is not evidence of deletion.
                    inspections.append(TelegramKnownCommunityInspection(handle, "RETRYABLE_FAILED"))
            return inspections
        except TelegramResearchUnavailableError:
            raise
        except Exception as exc:
            raise TelegramResearchUnavailableError(
                f"Telegram native peer inspection failed: {type(exc).__name__}"
            ) from exc
        finally:
            await client.disconnect()

    @staticmethod
    async def _latest_album_companions(
        client: object,
        peer: object,
        messages: list[object],
        *,
        latest_only: bool,
    ) -> list[object]:
        """Inspect the newest *logical* Telegram post, not only its last photo.

        A second bounded native request is made only for a grouped media
        message. Other historical posts are discarded and never passed to
        semantic fit, opportunity selection, or drafting.
        """
        if not latest_only or len(messages) != 1:
            return []
        newest = messages[0]
        group_id = getattr(newest, "grouped_id", None)
        newest_id = int(getattr(newest, "id", 0) or 0)
        if not group_id or newest_id <= 0 or str(getattr(newest, "message", "") or "").strip():
            return []
        ab.check_transport("inspect")
        older = await client.get_messages(
            peer,
            limit=MAX_LATEST_ALBUM_SIBLINGS,
            offset_id=newest_id,
        )
        related = []
        for msg in list(older or []):
            if getattr(msg, "grouped_id", None) != group_id:
                # Album elements form a contiguous group in the channel.
                break
            ident = int(getattr(msg, "id", 0) or 0)
            if 0 < ident < newest_id:
                related.append(msg)
        return related

    @staticmethod
    def _preferred_peer(peer: object, surface: str) -> bool:
        if getattr(peer, "monoforum", False):
            return False
        if surface == "GROUP":
            return bool(getattr(peer, "megagroup", False))
        return bool(getattr(peer, "broadcast", False) and getattr(peer, "has_link", False))

    def _linked_broadcast(self, entity, full) -> str | None:
        """Resolve only an explicit group-to-channel link already present in this response."""
        from telethon.tl.types import Channel

        group = getattr(full, "full_chat", None)
        linked = getattr(group, "linked_chat_id", None)
        if (
            not isinstance(entity, Channel) or not entity.megagroup or entity.broadcast
            or getattr(entity, "monoforum", False) or getattr(group, "id", None) != entity.id
            or type(linked) is not int or linked <= 0 or linked == entity.id
        ):
            return None
        for peer in getattr(full, "chats", None) or ():
            if not isinstance(peer, Channel) or peer.id != linked or not peer.broadcast or peer.megagroup:
                continue
            for name in self._public_usernames(peer):
                if is_community_candidate(name):
                    return name
        return None

    def _snapshot(
        self,
        entity: object,
        full: object,
        messages: list[object],
        *,
        query: str,
        album_companions: list[object] | None = None,
        public_name: str | None = None,
    ) -> TelegramCommunitySnapshot:
        from telethon.tl.types import Channel

        username = public_name or next(iter(self._public_usernames(entity)), None)
        if not username:
            raise ValueError("Telegram community has no public username")
        is_group = bool(getattr(entity, "megagroup", False))
        is_channel = bool(getattr(entity, "broadcast", False))
        if not (is_group or is_channel):
            raise ValueError("Telegram entity is not a supported public channel/group")

        full_chat = getattr(full, "full_chat", None)
        linked_discussion_id = getattr(full_chat, "linked_chat_id", None)
        kind = TelegramSurfaceKind.GROUP if is_group else TelegramSurfaceKind.CHANNEL
        canonical_url = f"https://t.me/{username}"
        checked_at = datetime.now(UTC)
        terms = self._tokens(query)
        recent: list[TelegramRecentContext] = []
        group_event_only_id = None
        if is_group:
            if getattr(full_chat, "id", entity.id) != entity.id:
                raise ValueError("Telegram group identity changed during inspection")
            # Use only the bounded history already read for this peer. A join,
            # a pinned-message event or our own text is not audience activity.
            if messages and all(
                (getattr(msg, "action", None) is not None or getattr(msg, "out", False))
                and getattr(getattr(msg, "peer_id", None), "channel_id", None) == entity.id
                and type(getattr(msg, "id", None)) is int and msg.id > 0
                for msg in messages
            ):
                group_event_only_id = messages[0].id
            messages = [msg for msg in messages if self._group_message(msg, entity.id)]
            album_companions = [
                msg for msg in album_companions or () if self._group_message(msg, entity.id)
            ]
        for message in messages:
            text = str(getattr(message, "message", "") or "").strip()
            message_id = int(getattr(message, "id", 0) or 0)
            if not message_id:
                continue
            published_at = self._aware(getattr(message, "date", None))
            if is_group and published_at and published_at > checked_at:
                published_at = None
            caption_source = message
            album_id = getattr(message, "grouped_id", None)
            album_members = [message]
            if album_id:
                # Only the same Telegram album and a matching publication
                # window may supply caption text. A prior unrelated post
                # must never be repurposed as this latest post's content.
                for sibling in [*messages, *(album_companions or [])]:
                    sibling_id = int(getattr(sibling, "id", 0) or 0)
                    sibling_date = self._aware(getattr(sibling, "date", None))
                    if (
                        sibling_id == message_id
                        or sibling_id <= 0
                        or getattr(sibling, "grouped_id", None) != album_id
                        or published_at is None
                        or sibling_date is None
                        or abs((published_at - sibling_date).total_seconds()) > 180
                    ):
                        continue
                    album_members.append(sibling)
                if not text:
                    captioned = [
                        sibling
                        for sibling in album_members
                        if str(getattr(sibling, "message", "") or "").strip()
                    ]
                    if captioned:
                        caption_source = min(captioned, key=lambda item: int(item.id))
                        text = str(caption_source.message).strip()
            message_url = f"{canonical_url}/{message_id}"
            matched = tuple(sorted(terms & self._tokens(text))[:12])
            posts, communities, exclusions = message_references(caption_source, own_handle=username)
            recent.append(
                TelegramRecentContext(
                    message_id=message_id,
                    text=text[:SAVED_TELEGRAM_POST_MAX_CHARS],
                    published_at=published_at,
                    url=message_url,
                    matched_terms=matched,
                    source_text_chars=len(text),
                    text_truncated=len(text) > SAVED_TELEGRAM_POST_MAX_CHARS,
                    linked_post_urls=posts,
                    linked_community_urls=communities,
                    linked_url_exclusions=tuple(exclusions.items()),
                    media_present=getattr(message, "media", None) is not None,
                    media_kind=(
                        type(message.media).__name__[:80]
                        if getattr(message, "media", None) is not None
                        else None
                    ),
                    album_group_id=int(album_id) if album_id else None,
                    album_caption_source_id=(
                        int(caption_source.id) if caption_source is not message else None
                    ),
                    album_members_inspected=len(album_members),
                )
            )

        relevant_context = next(
            (
                item
                for item in recent
                if item.matched_terms
                and item.published_at is not None
                and 0 <= (checked_at - item.published_at).total_seconds() <= ACTION_TARGET_FRESHNESS_SECONDS
            ),
            None,
        )
        action_target_url: str | None = None
        if relevant_context is not None:
            if is_group or linked_discussion_id is not None:
                action_target_url = relevant_context.url

        last_activity_at = max(
            (item.published_at for item in recent if item.published_at is not None),
            default=None,
        )
        return TelegramCommunitySnapshot(
            entity_id=int(entity.id),
            # Broadcast channels and megagroups share the same protocol type.
            # Surface flags or a numeric ID alone cannot establish it.
            telegram_peer_type="CHANNEL" if isinstance(entity, Channel) else None,
            username=username,
            title=str(getattr(entity, "title", username) or username)[:300],
            kind=kind,
            url=canonical_url,
            about=str(getattr(full_chat, "about", "") or "")[:2000],
            member_count=self._member_count(entity, full),
            source_checked_at=checked_at,
            last_activity_at=last_activity_at,
            comment_surface=(
                SurfaceAvailability.AVAILABLE
                if is_channel and linked_discussion_id is not None
                else SurfaceAvailability.UNAVAILABLE
                if is_channel
                else SurfaceAvailability.UNKNOWN
            ),
            reply_surface=(SurfaceAvailability.AVAILABLE if is_group else SurfaceAvailability.UNKNOWN),
            standalone_post_surface=(
                SurfaceAvailability.AVAILABLE if is_group else SurfaceAvailability.UNAVAILABLE
            ),
            linked_discussion_id=(int(linked_discussion_id) if linked_discussion_id is not None else None),
            action_target_url=action_target_url,
            recent_context=tuple(recent),
            group_event_only_id=group_event_only_id,
            linked_broadcast_handle=self._linked_broadcast(entity, full) if is_group else None,
        )

    @staticmethod
    def _group_message(message: object, entity_id: int) -> bool:
        message_id = getattr(message, "id", None)
        peer = getattr(message, "peer_id", None)
        return (
            type(message_id) is int and message_id > 0
            and (peer is None or getattr(peer, "channel_id", None) == entity_id)
            and getattr(message, "action", None) is None
            and not getattr(message, "out", False)
            and (bool(str(getattr(message, "message", "") or "").strip())
                 or getattr(message, "media", None) is not None)
        )

    @staticmethod
    def _member_count(entity: object, full: object) -> int | None:
        # GetFullChannel sometimes supplies the count on the refreshed peer
        # instead of full_chat. Its chats list can also contain a linked peer.
        count = getattr(getattr(full, "full_chat", None), "participants_count", None)
        if count is None:
            for peer in getattr(full, "chats", None) or ():
                if getattr(peer, "id", None) == entity.id:
                    count = getattr(peer, "participants_count", None)
                    break
        if count is None:
            count = getattr(entity, "participants_count", None)
        return count if type(count) is int and 0 <= count < 2**31 else None

    @staticmethod
    def _public_usernames(entity: object) -> tuple[str, ...]:
        names = [getattr(entity, "username", None)]
        names.extend(
            item.username for item in getattr(entity, "usernames", None) or ()
            if item.active and item.username
        )
        normalized = (str(name or "").strip().lstrip("@").casefold() for name in names)
        return tuple(dict.fromkeys(name for name in normalized if name))

    def _aware(self, value: object) -> datetime | None:
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def _tokens(self, text: str) -> set[str]:
        return {token for token in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", text.lower()) if len(token) > 2}


def get_telegram_research_connector(
    settings: Settings | None = None,
) -> TelegramResearchConnector | None:
    settings = settings or get_settings()
    if not settings.telegram_research_public_ready:
        return None
    if settings.telegram_research_provider == "unavailable":
        return TelegramResearchConnector(
            UnavailableTelegramResearchTransport(
                "TELEGRAM_RESEARCH_PROVIDER is unavailable while public readiness is enabled"
            )
        )
    if settings.telegram_research_provider != "telethon":
        return TelegramResearchConnector(
            UnavailableTelegramResearchTransport(
                f"Unsupported Telegram research provider: {settings.telegram_research_provider}"
            )
        )

    api_hash = settings.telegram_research_api_hash
    session = settings.telegram_research_session
    if settings.telegram_research_api_id is None or api_hash is None or session is None:
        return TelegramResearchConnector(
            UnavailableTelegramResearchTransport(
                "Telegram research is marked ready but API/session secrets are incomplete"
            )
        )
    try:
        transport: TelegramResearchTransport = TelethonTelegramResearchTransport(
            api_id=settings.telegram_research_api_id,
            api_hash=api_hash.get_secret_value(),
            session_string=session.get_secret_value(),
        )
    except ValueError as exc:
        transport = UnavailableTelegramResearchTransport(str(exc))
    return TelegramResearchConnector(
        transport,
        result_limit=settings.telegram_research_result_limit,
        known_handle_limit=settings.telegram_research_known_handle_limit,
        recent_message_limit=settings.telegram_research_recent_message_limit,
    )
