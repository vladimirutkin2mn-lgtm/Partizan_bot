"""Permission-gated neutral community facts and tenant-scoped product fit.

This repository is internal: callers must authenticate and authorize project IDs
before passing them here. It accepts verified native identities and already
vetted, independently permitted categorical facts only. No Telegram content,
network client, live LLM, aliases, or product data enters the neutral catalog.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from app.community_evidence_revision import mutate_evidence
from app.runtime_store import RuntimeStateStore

# Deliberate allowlists: additions require review, not free-form classification.
LANGUAGES = frozenset("""
ar bg bn ca cs da de el en es et fa fi fr he hi hr hu id it ja kk ko lt lv
ms nl no pl pt ro ru sk sl sr sv ta th tr uk ur uz vi zh
""".split())
TOPICS = frozenset("""
general technology business marketing education travel jobs real_estate finance
retail local_events entrepreneurship software professional_services sports
arts food entertainment science logistics construction hospitality
""".split())
MARKETS = frozenset("""
GLOBAL AE AR AT AU BE BG BH BR CA CH CL CN CO CY CZ DE DK EG ES FI FR GB GR HK
HR HU ID IE IL IN IS IT JP KR KW KZ LT LU LV MA MX MY NG NL NO NZ OM PE PH PK
PL PT QA RO RS RU SA SE SG SI SK TH TR TW UA US UZ VN ZA
""".split())
AUDIENCES = frozenset("""
general business_owners professionals students consumers developers creators
job_seekers travelers local_community
""".split())
FIT_REASONS = frozenset({
    "matching_segment", "nonmatching_segment", "insufficient_data",
    "manual_review", "language_match", "language_mismatch", "topic_match",
    "topic_mismatch", "market_match", "market_mismatch", "audience_match",
    "audience_mismatch",
})
PURPOSES = frozenset({"STORE", "REUSE", "LLM"})
SOURCE_KINDS = frozenset({"SYNTHETIC", "INDEPENDENT_LICENSED"})

_PERMISSION = "community_catalog_permissions_v1"
_PERMISSION_HISTORY = "community_catalog_permission_history_v1"
_FACT_HEAD = "community_catalog_fact_heads_v1"
_FACT_COUNTER = "community_catalog_fact_counters_v1"
_FACT_HISTORY = "community_catalog_fact_history_v1"
_FIT_HEAD = "community_catalog_fit_heads_v1"
_FIT_HISTORY = "community_catalog_fit_history_v1"
_EVALUATION = "community_catalog_evaluating_v1"
_MAX_TTL = timedelta(days=366)


class CatalogError(ValueError):
    """Stable reason code; never includes rejected input."""


class CatalogConflict(CatalogError):
    """Concurrent update or stale expected revision."""


def _token(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise CatalogError("invalid_identifier")
    return value


def _revision(value: object, *, allow_zero: bool = False) -> int:
    if type(value) is not int or not (int(not allow_zero) <= value < 2**63):
        raise CatalogError("invalid_revision")
    return value


def _time(value: datetime | None = None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise CatalogError("invalid_time")
    return value.astimezone(UTC)


def _parse_time(value: str) -> datetime:
    return _time(datetime.fromisoformat(value))


def _key(*components: object) -> str:
    return hashlib.sha256(json.dumps(components, separators=(",", ":")).encode()).hexdigest()


def _codes(values: Iterable[str], allowed: frozenset[str]) -> tuple[str, ...]:
    if not isinstance(values, (tuple, list, frozenset, set)):
        raise CatalogError("invalid_categories")
    if any(type(item) is not str or item not in allowed for item in values):
        raise CatalogError("invalid_categories")
    return tuple(sorted(set(values)))


@dataclass(frozen=True)
class CommunityIdentity:
    peer_id: int
    kind: Literal["GROUP", "CHANNEL"]
    peer_type: Literal["CHAT", "CHANNEL"]
    platform: Literal["TELEGRAM"] = "TELEGRAM"

    def __post_init__(self) -> None:
        if (
            type(self.peer_id) is not int or not 0 < self.peer_id < 2**63
            or self.platform != "TELEGRAM"
            or self.kind not in ("GROUP", "CHANNEL")
            or self.peer_type not in ("CHAT", "CHANNEL")
            or (self.peer_type == "CHAT" and self.kind != "GROUP")
        ):
            raise CatalogError("unverified_identity")

    @property
    def key(self) -> str:
        # CHAT and CHANNEL ID namespaces can collide. Surface type is not identity.
        return f"TELEGRAM:{self.peer_type}:{self.peer_id}"


@dataclass(frozen=True)
class FactAttributes:
    languages: tuple[str, ...] = ()
    topics: tuple[str, ...] = ()
    markets: tuple[str, ...] = ()
    audiences: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field, allowed in (
            ("languages", LANGUAGES), ("topics", TOPICS),
            ("markets", MARKETS), ("audiences", AUDIENCES),
        ):
            object.__setattr__(self, field, _codes(getattr(self, field), allowed))


@dataclass(frozen=True)
class SourcePermission:
    source_id: str
    source_revision: str
    revision: int
    source_kind: str
    scope: str
    project_id: str | None
    purposes: tuple[str, ...]
    basis_id: str
    expires_at: datetime
    updated_at: datetime
    revoked: bool


@dataclass(frozen=True)
class CommunityFacts:
    identity: CommunityIdentity
    revision: int
    attributes: FactAttributes
    source_id: str
    source_revision: str
    permission_revision: int
    method: str
    verified_at: datetime
    expires_at: datetime

    @property
    def languages(self) -> tuple[str, ...]:
        return self.attributes.languages

    @property
    def topics(self) -> tuple[str, ...]:
        return self.attributes.topics

    @property
    def markets(self) -> tuple[str, ...]:
        return self.attributes.markets

    @property
    def audiences(self) -> tuple[str, ...]:
        return self.attributes.audiences


@dataclass(frozen=True)
class FitContext:
    project_id: str
    product_id: str
    product_revision: str
    segment_id: str
    segment_revision: str
    identity: CommunityIdentity
    fact_revision: int

    def __post_init__(self) -> None:
        for token in (
            self.project_id, self.product_id, self.product_revision, self.segment_id, self.segment_revision,
        ):
            _token(token)
        _revision(self.fact_revision)
        if type(self.identity) is not CommunityIdentity:
            raise CatalogError("unverified_identity")

    @property
    def key(self) -> str:
        return _key(
            self.project_id, self.product_id, self.product_revision, self.segment_id,
            self.segment_revision, self.identity.key, self.fact_revision,
        )


@dataclass(frozen=True)
class FitAssessment:
    decision: Literal["UNKNOWN", "CONFIRMED", "REJECTED"]
    reason: str

    def __post_init__(self) -> None:
        if (
            self.decision not in ("UNKNOWN", "CONFIRMED", "REJECTED")
            or not isinstance(self.reason, str) or self.reason not in FIT_REASONS
        ):
            raise CatalogError("invalid_assessment")


@dataclass(frozen=True)
class ProductFit:
    context: FitContext
    method: str
    revision: int
    decision: str
    reason: str
    manual: bool
    assessed_at: datetime
    expires_at: datetime


def _permission_from(row: dict) -> SourcePermission:
    return SourcePermission(
        source_id=_token(row["source_id"]), source_revision=_token(row["source_revision"]),
        revision=_revision(row["revision"]), source_kind=row["source_kind"],
        scope=row["scope"], project_id=row["project_id"],
        purposes=_codes(row["purposes"], PURPOSES), basis_id=_token(row["basis_id"]),
        expires_at=_parse_time(row["expires_at"]), updated_at=_parse_time(row["updated_at"]),
        revoked=row["revoked"],
    )


def _facts_from(row: dict) -> CommunityFacts:
    return CommunityFacts(
        identity=CommunityIdentity(**row["identity"]), revision=_revision(row["revision"]),
        attributes=FactAttributes(**row["attributes"]), source_id=_token(row["source_id"]),
        source_revision=_token(row["source_revision"]),
        permission_revision=_revision(row["permission_revision"]), method=_token(row["method"]),
        verified_at=_parse_time(row["verified_at"]), expires_at=_parse_time(row["expires_at"]),
    )


def _fit_from(row: dict) -> ProductFit:
    context_row = row["context"]
    context = FitContext(**{**context_row, "identity": CommunityIdentity(**context_row["identity"])})
    assessment = FitAssessment(row["decision"], row["reason"])
    if type(row["manual"]) is not bool:
        raise CatalogError("invalid_assessment")
    return ProductFit(
        context=context, method=_token(row["method"]), revision=_revision(row["revision"]),
        decision=assessment.decision, reason=assessment.reason, manual=row["manual"],
        assessed_at=_parse_time(row["assessed_at"]), expires_at=_parse_time(row["expires_at"]),
    )


def _json_row(value: object) -> dict:
    # Converts only explicitly typed DTOs; fresh nested containers and JSON-compatible
    # timestamps ensure memory and PostgreSQL adapters share CAS equality semantics.
    return json.loads(json.dumps(asdict(value), default=lambda item: _time(item).isoformat()))


def _fact_head_key(identity: CommunityIdentity, scope: str, project_id: str | None) -> str:
    return _key(identity.key, scope, project_id if scope == "PROJECT" else None)


class CommunityCatalog:
    def __init__(self, store: RuntimeStateStore):
        self.store = store

    def set_permission(
        self, source_id: str, *, source_revision: str, source_kind: str,
        scope: str, project_id: str | None = None, purposes: Iterable[str],
        basis_id: str, expires_at: datetime, expected_revision: int,
        now: datetime | None = None,
    ) -> SourcePermission:
        source_id = _token(source_id)
        source_revision = _token(source_revision)
        basis_id = _token(basis_id)
        expected_revision = _revision(expected_revision, allow_zero=True)
        now, expires_at = _time(now), _time(expires_at)
        purposes = _codes(purposes, PURPOSES)
        if source_kind not in SOURCE_KINDS:
            # P4 has no Telegram-derived content licensing/AI integration policy.
            raise CatalogError("source_not_supported")
        if scope not in ("GLOBAL", "PROJECT") or (scope == "GLOBAL") != (project_id is None):
            raise CatalogError("invalid_scope")
        if project_id is not None:
            _token(project_id)
        if "STORE" not in purposes or ("LLM" in purposes and "REUSE" not in purposes):
            raise CatalogError("permission_required")
        if expires_at <= now:
            raise CatalogError("permission_expired")
        old = self.store.get(_PERMISSION, source_id)
        if (old["revision"] if old else 0) != expected_revision:
            raise CatalogConflict("permission_revision_conflict")
        if old and old["source_kind"] != source_kind:
            raise CatalogError("source_kind_immutable")
        permission = SourcePermission(
            source_id, source_revision, expected_revision + 1, source_kind, scope,
            project_id, purposes, basis_id, expires_at, now, False,
        )
        row = _json_row(permission)
        if not mutate_evidence(self.store, [
            (_PERMISSION, source_id, old, row),
            (_PERMISSION_HISTORY, _key(source_id, permission.revision), None, row),
        ]):
            raise CatalogConflict("permission_revision_conflict")
        return permission

    def revoke_permission(
        self, source_id: str, *, expected_revision: int, now: datetime | None = None,
    ) -> SourcePermission:
        _token(source_id)
        _revision(expected_revision)
        old = self.store.get(_PERMISSION, source_id)
        if old is None or old["revision"] != expected_revision:
            raise CatalogConflict("permission_revision_conflict")
        row = {**old, "revision": expected_revision + 1, "revoked": True,
               "updated_at": _time(now).isoformat()}
        if not mutate_evidence(self.store, [
            (_PERMISSION, source_id, old, row),
            (_PERMISSION_HISTORY, _key(source_id, row["revision"]), None, row),
        ]):
            raise CatalogConflict("permission_revision_conflict")
        return _permission_from(row)

    @staticmethod
    def _permitted(row: dict | None, project_id: str, purpose: str, now: datetime) -> bool:
        if purpose not in PURPOSES or row is None:
            return False
        needed = {"STORE"}
        if purpose in ("REUSE", "LLM"):
            needed.add("REUSE")
        if purpose == "LLM":
            needed.add("LLM")
        try:
            permission = _permission_from(row)
            return (
                permission.revoked is False and permission.source_kind in SOURCE_KINDS
                and permission.updated_at <= now < permission.expires_at
                and needed.issubset(permission.purposes)
                and (
                    (permission.scope == "GLOBAL" and permission.project_id is None)
                    or (permission.scope == "PROJECT" and permission.project_id == project_id)
                )
            )
        except (KeyError, TypeError, ValueError):
            return False

    def get_permission(
        self, source_id: str, *, project_id: str, purpose: str = "REUSE",
        now: datetime | None = None,
    ) -> SourcePermission | None:
        _token(source_id)
        _token(project_id)
        row = self.store.get(_PERMISSION, source_id)
        if not self._permitted(row, project_id, purpose, _time(now)):
            return None
        return _permission_from(row)

    def put_facts(
        self, identity: CommunityIdentity, *, project_id: str, source_id: str,
        source_revision: str, attributes: FactAttributes, method: str,
        verified_at: datetime, expires_at: datetime, expected_revision: int,
        now: datetime | None = None,
    ) -> CommunityFacts:
        _token(project_id)
        _token(source_id)
        _token(source_revision)
        _token(method)
        _revision(expected_revision, allow_zero=True)
        if type(identity) is not CommunityIdentity or type(attributes) is not FactAttributes:
            raise CatalogError("invalid_facts")
        now, verified_at, expires_at = _time(now), _time(verified_at), _time(expires_at)
        if not verified_at <= now < expires_at or expires_at - verified_at > _MAX_TTL:
            raise CatalogError("invalid_fact_ttl")
        grant_row = self.store.get(_PERMISSION, source_id)
        if not self._permitted(grant_row, project_id, "STORE", now):
            raise CatalogError("permission_required")
        grant = _permission_from(grant_row)
        if grant.source_revision != source_revision:
            raise CatalogConflict("source_revision_conflict")
        # Shared storage itself must have sharing permission, independent from LLM.
        if grant.scope == "GLOBAL" and "REUSE" not in grant.purposes:
            raise CatalogError("permission_required")
        if expires_at > grant.expires_at:
            raise CatalogError("invalid_fact_ttl")
        head_key = _fact_head_key(identity, grant.scope, grant.project_id)
        old_head = self.store.get(_FACT_HEAD, head_key)
        if (old_head["revision"] if old_head else 0) != expected_revision:
            raise CatalogConflict("fact_revision_conflict")
        counter = self.store.get(_FACT_COUNTER, identity.key)
        revision = (counter["revision"] if counter else 0) + 1
        facts = CommunityFacts(
            identity, revision, attributes, source_id, source_revision,
            grant.revision, method, verified_at, expires_at,
        )
        row = {**_json_row(facts), "scope": grant.scope, "project_id": grant.project_id}
        if not mutate_evidence(self.store, [
            (_PERMISSION, source_id, grant_row, grant_row),
            (_FACT_HEAD, head_key, old_head, row),
            (_FACT_COUNTER, identity.key, counter, {"revision": revision}),
            (_FACT_HISTORY, _key(identity.key, revision), None, row),
        ]):
            raise CatalogConflict("fact_revision_conflict")
        return facts

    def _authorized_fact(
        self, row: dict | None, project_id: str, purpose: str, now: datetime,
    ) -> tuple[CommunityFacts, dict] | None:
        if row is None:
            return None
        try:
            facts = _facts_from(row)
            if not facts.verified_at <= now < facts.expires_at:
                return None
            grant = self.store.get(_PERMISSION, facts.source_id)
            if not self._permitted(grant, project_id, purpose, now):
                return None
            if (
                grant["revision"] != facts.permission_revision
                or grant["source_revision"] != facts.source_revision
                or grant["scope"] != row["scope"] or grant["project_id"] != row["project_id"]
            ):
                return None
            return facts, grant
        except (KeyError, TypeError, ValueError):
            return None

    def _current_fact(
        self, identity: CommunityIdentity, project_id: str, purpose: str, now: datetime,
    ) -> tuple[CommunityFacts, str, dict, dict] | None:
        _token(project_id)
        if type(identity) is not CommunityIdentity or purpose not in PURPOSES:
            raise CatalogError("invalid_facts")
        options = []
        observed_heads = {}
        # LLM can never fall back to an older LLM-enabled revision when the
        # current reuse-visible facts have stricter processing permissions.
        selection_purpose = "REUSE" if purpose == "LLM" else purpose
        for scope in ("GLOBAL", "PROJECT"):
            key = _fact_head_key(identity, scope, project_id)
            row = self.store.get(_FACT_HEAD, key)
            observed_heads[key] = row
            allowed = self._authorized_fact(row, project_id, selection_purpose, now)
            if allowed and allowed[0].identity.key == identity.key:
                options.append((allowed[0], key, row, allowed[1]))
        if not options:
            return None
        chosen = max(options, key=lambda option: option[0].revision)
        facts, key, row, grant = chosen
        if not self._permitted(grant, project_id, purpose, now):
            return None
        # Failed closed if either selected row changed during lookup.
        if (
            any(self.store.get(_FACT_HEAD, key) != row for key, row in observed_heads.items())
            or self.store.get(_PERMISSION, facts.source_id) != grant
        ):
            return None
        return chosen

    def get_facts(
        self, identity: CommunityIdentity, *, project_id: str,
        purpose: str = "REUSE", now: datetime | None = None,
    ) -> CommunityFacts | None:
        current = self._current_fact(identity, project_id, purpose, _time(now))
        return current[0] if current else None

    def list_facts(
        self, *, project_id: str, purpose: str = "REUSE", now: datetime | None = None,
    ) -> tuple[CommunityFacts, ...]:
        _token(project_id)
        now = _time(now)
        identities = {}
        # Only global head and the caller's project heads are inspected.
        rows = self.store.list_namespace(_FACT_HEAD, match={"scope": "GLOBAL"})
        rows += self.store.list_namespace(_FACT_HEAD, match={"scope": "PROJECT", "project_id": project_id})
        for row in rows:
            try:
                identity = CommunityIdentity(**row["identity"])
                identities[identity.key] = identity
            except (KeyError, TypeError, ValueError):
                continue
        return tuple(
            facts for key in sorted(identities)
            if (facts := self.get_facts(identities[key], project_id=project_id, purpose=purpose, now=now))
            is not None
        )

    def _context_facts(
        self, context: FitContext, purpose: str, now: datetime,
    ) -> tuple[CommunityFacts, str, dict, dict] | None:
        if type(context) is not FitContext:
            raise CatalogError("invalid_context")
        current = self._current_fact(context.identity, context.project_id, purpose, now)
        if not current or current[0].revision != context.fact_revision:
            return None
        return current

    def get_fit(
        self, context: FitContext, *, method: str, now: datetime | None = None,
    ) -> ProductFit | None:
        _token(method)
        now = _time(now)
        if not self._context_facts(context, "REUSE", now):
            return None
        head = self.store.get(_FIT_HEAD, context.key)
        if head is None:
            return None
        for slot, purpose in (("manual", "REUSE"), ("automatic", "LLM")):
            try:
                row = head["manual"] if slot == "manual" else head["automatic"].get(method)
                if row is None:
                    continue
                fit = _fit_from(row)
                if (
                    fit.context.key == context.key and fit.manual == (slot == "manual")
                    and (fit.manual or fit.method == method)
                    and fit.assessed_at <= now < fit.expires_at
                    and self._context_facts(context, purpose, now)
                    and self.store.get(_FIT_HEAD, context.key) == head
                ):
                    return fit
            except (KeyError, TypeError, ValueError):
                return None
        return None

    def record_fit(
        self, context: FitContext, *, method: str, assessment: FitAssessment,
        manual: bool, ttl: timedelta, expected_revision: int,
        now: datetime | None = None,
    ) -> ProductFit:
        _token(method)
        _revision(expected_revision, allow_zero=True)
        if type(assessment) is not FitAssessment or type(manual) is not bool:
            raise CatalogError("invalid_assessment")
        if not isinstance(ttl, timedelta) or not timedelta(0) < ttl <= _MAX_TTL:
            raise CatalogError("invalid_fit_ttl")
        now = _time(now)
        if type(context) is not FitContext:
            raise CatalogError("invalid_context")
        counter = self.store.get(_FACT_COUNTER, context.identity.key)
        current = self._context_facts(context, "REUSE" if manual else "LLM", now)
        if current is None or counter is None:
            raise CatalogError("permission_or_fact_revision_required")
        facts, head_key, facts_row, grant_row = current
        old = self.store.get(_FIT_HEAD, context.key)
        head = old or {"revision": 0, "manual": None, "automatic": {}}
        previous = head["manual"] if manual else head["automatic"].get(method)
        if (previous["revision"] if previous else 0) != expected_revision:
            raise CatalogConflict("fit_revision_conflict")
        if not manual and head["manual"]:
            manual_fit = _fit_from(head["manual"])
            if manual_fit.assessed_at <= now < manual_fit.expires_at:
                raise CatalogConflict("manual_fit_precedence")
        fit = ProductFit(
            context, method, head["revision"] + 1, assessment.decision,
            assessment.reason, manual, now, min(now + ttl, facts.expires_at),
        )
        row = _json_row(fit)
        updated = {**head, "revision": fit.revision}
        if manual:
            updated["manual"] = row
            # Do not resurrect an earlier automated decision after human review expires.
            updated["automatic"] = {}
        else:
            updated["automatic"] = {**head["automatic"], method: row}
        if not mutate_evidence(self.store, [
            (_PERMISSION, facts.source_id, grant_row, grant_row),
            (_FACT_HEAD, head_key, facts_row, facts_row),
            (_FACT_COUNTER, context.identity.key, counter, counter),
            (_FIT_HEAD, context.key, old, updated),
            (_FIT_HISTORY, _key(context.key, fit.revision), None, row),
        ]):
            raise CatalogConflict("fit_revision_conflict")
        # Do not return an evaluation that became superseded during write.
        if not self._context_facts(context, "REUSE" if manual else "LLM", now):
            raise CatalogConflict("fact_revision_conflict")
        return fit

    def get_or_evaluate(
        self, context: FitContext, *, method: str, evaluator: Callable[[FactAttributes], FitAssessment],
        ttl: timedelta, now: datetime | None = None,
    ) -> ProductFit | None:
        _token(method)
        if not isinstance(ttl, timedelta) or not timedelta(0) < ttl <= _MAX_TTL:
            raise CatalogError("invalid_fit_ttl")
        clock = now
        at = _time(clock)
        existing = self.get_fit(context, method=method, now=at)
        if existing is not None:
            return existing
        current = self._context_facts(context, "LLM", at)
        if current is None:
            return None
        key = _key(context.key, method)
        claim = {"token": uuid4().hex, "started_at": at.isoformat(),
                 "expires_at": (at + timedelta(minutes=5)).isoformat()}
        old_claim = self.store.get(_EVALUATION, key)
        if old_claim and _parse_time(old_claim["expires_at"]) > at:
            return None
        facts, head_key, facts_row, grant_row = current
        if not mutate_evidence(self.store, [
            (_EVALUATION, key, old_claim, claim),
            (_PERMISSION, facts.source_id, grant_row, grant_row),
            (_FACT_HEAD, head_key, facts_row, facts_row),
        ]):
            return None
        try:
            at = _time(clock)
            existing = self.get_fit(context, method=method, now=at)
            if existing is not None:
                return existing
            current = self._context_facts(context, "LLM", at)
            if current is None:
                return None
            head = self.store.get(_FIT_HEAD, context.key)
            previous = head["automatic"].get(method) if head else None
            try:
                assessment = evaluator(current[0].attributes)
            except Exception:
                # Do not expose callback/provider exception contents.
                raise CatalogError("evaluation_failed") from None
            at = _time(clock)
            if not self._context_facts(context, "LLM", at):
                return None
            if self.store.get(_EVALUATION, key) != claim:
                return None
            try:
                return self.record_fit(
                    context, method=method, assessment=assessment, manual=False, ttl=ttl,
                    expected_revision=previous["revision"] if previous else 0, now=at,
                )
            except CatalogConflict:
                return self.get_fit(context, method=method, now=at)
        finally:
            mutate_evidence(self.store, [(_EVALUATION, key, claim, None)])
