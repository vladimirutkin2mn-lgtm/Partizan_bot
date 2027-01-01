from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.customer_live_opportunities import CustomerLiveOpportunityService, CustomerLiveOpportunityUpsert
from app.customer_telegram_communities import CustomerTelegramCommunityService
from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, TelegramCommunityRegistry


class ReadOnlyStore(MemoryRuntimeStateStore):
    locked = False

    def put(self, *args, **kwargs):
        assert not self.locked, 'customer reads must not write or seed state'
        return super().put(*args, **kwargs)


def fixture():
    store = ReadOnlyStore()
    project, product = uuid4(), uuid4()
    store.put('customer_acquisition_projects', str(project), {'product_id': str(product)})
    return store, project, product


def seed(store, product, handle='example', decision='CONFIRMED', checked=None, target=None):
    return TelegramCommunityRegistry(store).upsert(
        product_id=product, canonical_key=f'telegram:{handle}:community',
        title=f'Community {handle}', url=f'https://t.me/{handle}', kind='CHANNEL',
        metadata={
            'handle': handle, 'audience_decision': decision,
            'community_fit_pass': decision == 'CONFIRMED',
            'community_fit_reason': 'USER_REJECTED' if decision == 'REJECTED' else 'VERIFIED_MATCH',
            'native_research_status': 'VERIFIED', 'source_checked_at': checked,
            'action_target_url': target or f'https://t.me/{handle}/99',
            'telegram_session': 'PRIVATE_SESSION', 'provider_error': 'PRIVATE_PROVIDER',
        },
    )


def test_registry_is_authoritative_read_only_and_audience_is_separate_from_snapshot_age():
    store, project, product = fixture()
    now = datetime(2026, 11, 27, 10, tzinfo=UTC)
    seed(store, product, checked=now.isoformat())
    seed(store, product, handle='olderpeer', checked=(now - timedelta(days=3)).isoformat())
    seed(store, product, handle='rejectpeer', decision='REJECTED', checked=now.isoformat())
    seed(store, product, handle='unknownpeer', decision='UNKNOWN', checked=now.isoformat())
    seed(store, uuid4(), handle='foreignpeer', checked=now.isoformat())
    store.locked = True
    rows = CustomerTelegramCommunityService(store).for_project(project, now=now)
    by_handle = {r.handle: r for r in rows}
    assert set(by_handle) == {'example', 'olderpeer', 'rejectpeer', 'unknownpeer'}
    assert by_handle['example'].snapshot_state == 'CHECKED'
    assert by_handle['olderpeer'].snapshot_state == 'OLDER'
    assert by_handle['olderpeer'].audience_decision == 'CONFIRMED'
    assert by_handle['rejectpeer'].last_post_url is None
    assert by_handle['rejectpeer'].decision_detail == 'Rejected by you'
    assert by_handle['unknownpeer'].last_post_url is None
    output = str([r.model_dump() for r in rows])
    assert 'PRIVATE_' not in output and str(product) not in output


def test_reviewed_web_source_survives_native_identity_without_exposing_batch():
    store, project, product = fixture()
    registry = TelegramCommunityRegistry(store)
    batch = "b" * 64
    assert registry.stage_public_handle_if_new(
        product_id=product, handle="batch_group", title="Candidate", kind="UNKNOWN",
        metadata={"discovery_source": "TAVILY", "discovery_batch": batch, "source_type": "TAVILY"},
    )
    registry.upsert(
        product_id=product, canonical_key="telegram:123:community",
        title="Verified", url="https://t.me/batch_group", kind="GROUP",
        metadata={"handle": "batch_group", "telegram_entity_id": 123,
                  "native_research_status": "VERIFIED", "source_type": "GROUP"},
    )
    seed(store, product, handle="regular_group")
    store.locked = True
    rows = {row.handle: row for row in CustomerTelegramCommunityService(store).for_project(project)}
    assert rows["batch_group"].discovery_source == "TAVILY"
    assert rows["batch_group"].audience_decision == "UNKNOWN"  # no inferred suitability
    assert rows["regular_group"].discovery_source is None
    assert "discovery_source" not in rows["regular_group"].model_dump()
    assert batch not in rows["batch_group"].model_dump_json()
    assert "discovery_batch" not in rows["batch_group"].model_dump_json()


def test_latest_native_snapshot_wins_over_old_operational_cards_without_mutating_them():
    store, project, product = fixture()
    now = datetime.now(UTC)
    seed(store, product, checked=now.isoformat(), target='https://t.me/example/100')
    seed(store, product, handle='rejectpeer', decision='REJECTED', checked=now.isoformat())
    cache = CustomerLiveOpportunityService(store)
    for url in ['https://t.me/example/99', 'https://t.me/rejectpeer/50',
                'https://t.me/example/100', 'https://jobs.example/role']:
        cache.upsert(project, CustomerLiveOpportunityUpsert(
            platform='TELEGRAM' if 't.me' in url else 'WEBSITE', title='Old card', url=url,
            rationale='Saved operational discovery', recommended_action='Review',
            discovered_at=now, publishability='READY',
        ))
    original = cache.list_for_project(project)
    store.locked = True
    result = CustomerTelegramCommunityService(store).live_for_project(project, original)
    by_url = {str(r.url): r for r in result}
    assert 'https://t.me/rejectpeer/50' not in by_url
    assert by_url['https://t.me/example/99'].status == 'STALE'
    assert by_url['https://t.me/example/100'].status == 'ACTIVE'
    assert by_url['https://jobs.example/role'].status == 'ACTIVE'
    assert all(item.status == 'ACTIVE' for item in original)
    assert all(item.status == 'ACTIVE' for item in cache.list_for_project(project))
    research = [SimpleNamespace(community_url='https://t.me/rejectpeer'),
                SimpleNamespace(community_url='https://t.me/example')]
    assert CustomerTelegramCommunityService(store).research_for_project(project, research) == research[1:]


def test_unknown_dates_private_invites_and_changed_product_never_become_confirmed_targets():
    store, project, product = fixture()
    now = datetime.now(UTC)
    row = seed(store, product, checked=(now + timedelta(days=1)).isoformat())
    svc = CustomerTelegramCommunityService(store)
    assert svc.for_project(project, now=now)[0].snapshot_state == 'UNVERIFIED'
    assert svc.for_project(project, now=now)[0].last_checked_at is None
    store.put('product_intake', str(product), {'product': {'status': 'CONFIRMED', 'revision_id': 'new'}})
    assert svc.for_project(project, now=now)[0].audience_decision == 'UNKNOWN'
    store.put('product_intake', str(product), {'product': {'status': 'CONFIRMED'}})
    row['url'] = 'https://t.me/+PRIVATE_INVITE'
    row['native_snapshot']['action_target_url'] = 'https://evil.example/secret'
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row['id'], row)
    view = svc.for_project(project)[0]
    assert view.community_url is None and view.last_post_url is None
    assert 'PRIVATE_INVITE' not in view.model_dump_json()


def test_preflight_selection_reuses_decisions_without_presentation_ttl_or_state_writes():
    store, project, product = fixture()
    now = datetime.now(UTC)
    seed(store, product, checked=(now - timedelta(days=3)).isoformat(),
         target='https://t.me/example/100')
    seed(store, product, handle='rejectpeer', decision='REJECTED', checked=now.isoformat())
    targets = [SimpleNamespace(platform='TELEGRAM', url=url) for url in (
        'https://t.me/example/99', 'https://t.me/example/100',
        'https://t.me/rejectpeer/10', 'https://t.me/unknownpeer/4',
    )]
    store.locked = True
    selected = CustomerTelegramCommunityService(store).preflight_targets(project, targets)
    assert [str(item.url) for item in selected] == [
        'https://t.me/example/100', 'https://t.me/unknownpeer/4',
    ]


def test_account_write_restriction_does_not_reject_audience_or_expose_account_identity(monkeypatch):
    store, project, product = fixture()
    now = datetime.now(UTC)
    seed(store, product, checked=now.isoformat())
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'get', lambda *_: {
        'reason': 'WRITE_FORBIDDEN', 'last_observed_at': now.isoformat(),
        'publisher_account_key': 'PRIVATE_ACCOUNT_HASH',
    })
    store.locked = True
    row = service.for_project(project, now=now)[0]
    assert row.audience_decision == 'CONFIRMED'
    assert row.write_access_state == 'BLOCKED'
    assert row.write_access_checked_at == now
    assert 'PRIVATE_' not in row.model_dump_json()
    item = SimpleNamespace(platform='TELEGRAM', url='https://t.me/example/99')
    assert service.preflight_targets(project, [item]) == []


@pytest.mark.parametrize(('reason', 'code'), [
    ('ChannelPrivateError', 'COMMUNITY_UNAVAILABLE'),
    ('TimeoutError PRIVATE_PROVIDER_DATA', None),
])
def test_saved_transient_access_failure_is_not_presented_as_a_permanent_ban(monkeypatch, reason, code):
    store, project, product = fixture()
    now = datetime.now(UTC)
    seed(store, product, checked=now.isoformat())
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'get', lambda *_: None)
    monkeypatch.setattr(service._restrictions, 'latest_access', lambda *_: {
        'status': 'PRECHECK_FAILED', 'reason': reason, 'checked_at': now.isoformat(),
        'publisher_account_key': 'PRIVATE_ACCOUNT_HASH',
    })
    store.locked = True
    row = service.for_project(project, now=now)[0]
    assert row.audience_decision == 'CONFIRMED'
    assert row.write_access_state == 'RECHECK_REQUIRED'
    assert row.write_access_failure == code
    assert 'not a confirmed permanent ban' in row.write_access_detail
    assert reason not in row.model_dump_json()
    assert 'PRIVATE_' not in row.model_dump_json()


def test_legacy_restriction_requires_review_instead_of_claiming_current_account_ban(monkeypatch):
    store, project, product = fixture()
    now = datetime.now(UTC)
    seed(store, product, checked=now.isoformat())
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'get', lambda *_: {
        'reason': 'ACCOUNT_BANNED_IN_COMMUNITY', 'account_scope_unverified': True,
    })
    row = service.for_project(project, now=now)[0]
    assert row.write_access_state == 'RECHECK_REQUIRED'
    assert 'needs review for the connected account' in row.write_access_detail
    assert row.audience_decision == 'CONFIRMED'


def test_blocked_registry_target_cannot_remain_active_when_its_post_snapshot_is_fresh(monkeypatch):
    store, project, product = fixture()
    now = datetime.now(UTC)
    seed(store, product, checked=now.isoformat())
    cache = CustomerLiveOpportunityService(store)
    cache.upsert(project, CustomerLiveOpportunityUpsert(
        platform='TELEGRAM', title='Saved target', url='https://t.me/example/99',
        rationale='Saved', recommended_action='Review', discovered_at=now, publishability='READY',
    ))
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'get', lambda *_: {'reason': 'WRITE_FORBIDDEN'})
    store.locked = True
    original = cache.list_for_project(project)
    row = service.live_for_project(project, original)[0]
    assert row.status == 'STALE'
    assert 'excluded from publishing' in row.publishability_detail
    assert original[0].status == 'ACTIVE'


def seed_group_target(store, product, checked, *, kind='GROUP', **overrides):
    url = 'https://t.me/example_group'
    TelegramCommunityRegistry(store).upsert(
        product_id=product, canonical_key='telegram:123:community', title='Example group',
        url=url, kind=kind, metadata={
            'handle': 'example_group', 'telegram_entity_id': 123,
            'audience_decision': 'CONFIRMED', 'community_fit_pass': True,
            'native_research_status': 'VERIFIED', 'source_checked_at': checked.isoformat(),
            'surface_kind': kind, 'group_evidence_version': 1, 'member_count': 57,
            'recent_context': [
                {'message_id': 34, 'published_at': checked.isoformat(),
                 'text': 'Can we read this book in English?'},
            ],
            'action_target_mode': 'STANDALONE_POST', 'action_target_url': url,
            'action_target_specific': False, 'surface_capabilities': {'standalone_post': 'AVAILABLE'},
            **overrides,
        },
    )
    return url


@pytest.mark.parametrize(('size', 'expected'), [(5, 'TOO_SMALL'), (120, 'LANGUAGE_MISMATCH')])
def test_group_evidence_survives_join_requirement_and_uses_product_languages(monkeypatch, size, expected):
    store, project, product = fixture()
    now = datetime.now(UTC)
    store.put('product_intake', str(product), {'product': {'telegram_search_languages': ['ru', 'en']}})
    activity = now - timedelta(hours=3)
    seed_group_target(store, product, now, member_count=size, recent_context=[
        {'message_id': 35, 'published_at': activity.isoformat(),
         'text': 'Чи можна приєднатися до нашої наступної зустрічі?'},
        {'message_id': 36, 'published_at': now.isoformat(), 'text': ''},
    ], last_activity_at=now.isoformat())
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'latest_access', lambda *_: {
        'status': 'JOIN_REQUIRED', 'checked_at': now.isoformat(),
    })
    store.locked = True
    row, = service.for_project(project, now=now)
    assert row.group_suitability == expected and row.member_count == size
    assert row.group_min_members == (20 if size == 5 else None)
    assert row.group_language == 'uk' and row.group_language_matches is False
    assert row.last_message_language is None
    assert row.last_activity_at == activity and row.last_checked_at == now
    assert row.write_access_state == 'JOIN_REQUIRED' and row.audience_decision == 'CONFIRMED'
    assert row.standalone_target_url is None and row.snapshot_state == 'UNVERIFIED'
    assert 'зустрічі' not in row.model_dump_json()


def test_legacy_group_evidence_is_informational_and_cannot_refresh_a_live_target(monkeypatch):
    store, project, product = fixture()
    now = datetime.now(UTC)
    url = seed_group_target(store, product, now, group_evidence_version=None)
    item = CustomerLiveOpportunityService(store).upsert(project, CustomerLiveOpportunityUpsert(
        platform='TELEGRAM', kind='STANDALONE_POST', title='Group', url=url,
        rationale='Saved', recommended_action='Review', discovered_at=now, publishability='READY',
    ))
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'latest_access', lambda *_: {
        'status': 'READY', 'checked_at': now.isoformat(),
    })
    store.locked = True
    row, = service.for_project(project, now=now)
    assert row.group_suitability == 'RECHECK_REQUIRED' and row.write_access_state == 'READY'
    assert row.last_activity_at == now and row.member_count == 57 and row.group_language == 'en'
    assert row.standalone_target_url is None
    assert service.preflight_targets(project, [item]) == []
    assert service.live_for_project(project, [item])[0].status == 'STALE'


def test_blocked_group_retains_old_activity_date_even_if_the_source_was_checked_today(monkeypatch):
    store, project, product = fixture()
    now, active = datetime.now(UTC), datetime(2023, 2, 14, tzinfo=UTC)
    seed_group_target(store, product, now, group_evidence_version=None,
                      recent_context=[], last_activity_at=active.isoformat())
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'get', lambda *_: {'reason': 'WRITE_FORBIDDEN'})
    store.locked = True
    row, = service.for_project(project, now=now)
    assert row.write_access_state == 'BLOCKED' and row.group_suitability == 'INACTIVE'
    assert row.last_activity_at == active and row.group_activity_days == 14
    assert row.member_count == 57 and row.last_checked_at == now
    assert row.standalone_target_url is None and row.last_post_url is None


@pytest.mark.parametrize(('overrides', 'expected'), [
    ({'member_count': True}, 'SIZE_UNKNOWN'),
    ({'member_count': -1}, 'SIZE_UNKNOWN'),
    ({'member_count': None}, 'SIZE_UNKNOWN'),
    ({'member_count': 2**31}, 'SIZE_UNKNOWN'),
    ({'handle': 'another_peer'}, 'RECHECK_REQUIRED'),
    ({'telegram_entity_id': None}, 'RECHECK_REQUIRED'),
    ({'native_research_status': 'NOT_CHECKED'}, 'RECHECK_REQUIRED'),
    ({'kind': 'CHANNEL'}, None),
])
def test_unverified_or_missing_group_evidence_is_not_inferred(overrides, expected):
    store, project, product = fixture()
    now = datetime.now(UTC)
    seed_group_target(store, product, now, recent_context=[],
                      last_activity_at=(now + timedelta(hours=1)).isoformat(), **overrides)
    store.locked = True
    row, = CustomerTelegramCommunityService(store).for_project(project, now=now)
    assert row.group_suitability == expected
    assert row.member_count is None and row.last_activity_at is None
    assert row.group_language is None and row.group_language_matches is None
    assert row.standalone_target_url is None


def test_pending_community_shows_language_of_saved_text_separate_from_newer_access_check(monkeypatch):
    store, project, product = fixture()
    now = datetime.now(UTC)
    source = now - timedelta(hours=18)
    seed_group_target(
        store, product, source, audience_decision='UNKNOWN', community_fit_pass=False,
        discovery_query='Книжный клуб', recent_context=[
            {'message_id': 15, 'text': 'Where can we find the schedule for this weekend?',
             'published_at': source.isoformat()},
            {'message_id': 12, 'text': 'Кто из вас уже читал эту книгу?',
             'published_at': (source - timedelta(hours=1)).isoformat()},
        ],
    )
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'latest_access', lambda *_: {
        'status': 'JOIN_REQUIRED', 'reason': 'TimeoutError', 'checked_at': now.isoformat(),
    })
    store.locked = True
    row, = service.for_project(project, now=now)
    assert row.last_message_language == 'en'
    assert row.last_checked_at == source and row.write_access_checked_at == now
    assert row.write_access_state == 'JOIN_REQUIRED' and row.write_access_failure is None
    assert row.audience_decision == 'UNKNOWN' and row.snapshot_state == 'UNVERIFIED'
    assert row.standalone_target_url is None and row.last_post_url is None
    assert 'weekend' not in row.model_dump_json() and 'Книжный' not in row.model_dump_json()


@pytest.mark.parametrize(('overrides', 'age', 'text', 'expected'), [
    ({}, 0, 'Кто из вас уже читал эту книгу?', 'ru'),
    ({}, 0, 'ok', None),
    ({}, 15, 'Кто из вас уже читал эту книгу?', None),
    ({}, -1, 'Кто из вас уже читал эту книгу?', None),
    ({'native_research_status': 'NOT_CHECKED'}, 0, 'Кто из вас уже читал эту книгу?', None),
    ({'handle': 'another_group'}, 0, 'Кто из вас уже читал эту книгу?', None),
    ({'recent_context': True}, 0, 'Кто из вас уже читал эту книгу?', None),
])
def test_message_language_needs_recent_verified_text_at_this_address(overrides, age, text, expected):
    store, project, product = fixture()
    now = datetime.now(UTC)
    params = {'recent_context': [
        {'message_id': 10, 'published_at': now.isoformat(), 'text': 'Can we read this book in English?'},
        {'message_id': 11, 'published_at': (now - timedelta(days=age)).isoformat(), 'text': text},
    ], **overrides}
    seed_group_target(store, product, now, **params)
    store.locked = True
    row, = CustomerTelegramCommunityService(store).for_project(project, now=now)
    assert row.last_message_language == expected
    assert row.audience_decision == 'CONFIRMED'


def test_current_standalone_group_target_does_not_require_a_post_id(monkeypatch):
    store, project, product = fixture()
    now = datetime.now(UTC)
    url = seed_group_target(store, product, now)
    cache = CustomerLiveOpportunityService(store)
    item = cache.upsert(project, CustomerLiveOpportunityUpsert(
        platform='TELEGRAM', kind='STANDALONE_POST', title='Group target', url=url,
        rationale='Saved', recommended_action='Review', discovered_at=now, publishability='READY',
    ))
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'latest_access', lambda *_: {
        'status': 'READY', 'checked_at': now.isoformat(),
    })
    store.locked = True

    row, = service.for_project(project)
    assert row.last_post_url is None
    assert row.standalone_target_url == url
    assert row.snapshot_state == 'CHECKED'
    assert service.live_for_project(project, [item]) == [item]
    published = item.model_copy(update={'status': 'PUBLISHED'})
    assert service.live_for_project(project, [published])[0].status == 'PUBLISHED'
    assert cache.list_for_project(project) == [item]


@pytest.mark.parametrize(('overrides', 'age', 'access', 'item_changes'), [
    ({'kind': 'CHANNEL'}, 0, 'READY', {}),
    ({'action_target_mode': 'GROUP_REPLY'}, 0, 'READY', {}),
    ({'action_target_url': 'https://t.me/other_group'}, 0, 'READY', {}),
    ({'native_research_status': 'UNVERIFIED'}, 0, 'READY', {}),
    ({'audience_decision': 'UNKNOWN', 'community_fit_pass': False}, 0, 'READY', {}),
    ({}, 7, 'READY', {}),
    ({}, 0, 'JOIN_REQUIRED', {}),
    ({}, 0, 'BLOCKED', {}),
    ({}, 0, None, {}),
    ({}, 0, 'READY', {'publishability': 'PRECHECK_FAILED'}),
    ({}, 0, 'READY', {'kind': 'COMMENT'}),
])
def test_unverified_group_targets_do_not_become_active(monkeypatch, overrides, age, access, item_changes):
    store, project, product = fixture()
    now = datetime.now(UTC)
    url = seed_group_target(store, product, now - timedelta(hours=age), **overrides)
    item = CustomerLiveOpportunityService(store).upsert(project, CustomerLiveOpportunityUpsert(**{
        'platform': 'TELEGRAM', 'kind': 'STANDALONE_POST', 'title': 'Group target', 'url': url,
        'rationale': 'Saved', 'recommended_action': 'Review', 'discovered_at': now, 'publishability': 'READY',
        **item_changes,
    }))
    service = CustomerTelegramCommunityService(store)
    if access == 'BLOCKED':
        monkeypatch.setattr(service._restrictions, 'get', lambda *_: {'reason': 'WRITE_FORBIDDEN'})
    elif access:
        monkeypatch.setattr(service._restrictions, 'latest_access', lambda *_: {
            'status': access, 'checked_at': now.isoformat(),
        })
    store.locked = True

    result, = service.live_for_project(project, [item])
    assert result.status == 'STALE'
    assert result.publishability == 'NEEDS_REVIEW'
    assert item.status == 'ACTIVE'


@pytest.mark.parametrize(('age', 'expected'), [
    (timedelta(hours=2), 'READY'),
    (timedelta(hours=7), 'RECHECK_REQUIRED'),
    (timedelta(hours=-1), 'UNKNOWN'),
])
def test_saved_access_check_is_not_presented_as_current_when_old_or_in_the_future(monkeypatch, age, expected):
    store, project, product = fixture()
    now = datetime.now(UTC)
    seed(store, product, checked=now.isoformat())
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'get', lambda *_: None)
    monkeypatch.setattr(service._restrictions, 'latest_access', lambda *_: {
        'status': 'READY', 'checked_at': (now - age).isoformat(),
    })
    store.locked = True
    assert service.for_project(project, now=now)[0].write_access_state == expected


async def _preflight_check(project_id, target_url, mode):
    return SimpleNamespace(status='READY')


def test_worker_preflight_reads_the_same_registry_before_contacting_old_targets(monkeypatch):
    import asyncio

    import app.autonomous_opportunity_refresh as module

    store, project, product = fixture()
    now = datetime.now(UTC)
    seed(store, product, checked=now.isoformat(), target='https://t.me/example/100')
    seed(store, product, handle='rejectpeer', decision='REJECTED', checked=now.isoformat())
    targets = [SimpleNamespace(platform='TELEGRAM', url=url, status='ACTIVE',
                               freshness='FRESH', kind='COMMENT') for url in (
        'https://t.me/example/99', 'https://t.me/rejectpeer/10', 'https://t.me/example/100',
    )]
    monkeypatch.setattr(module.customer_live_opportunity_service, 'list_for_project', lambda _: targets)
    engine = module.AutonomousOpportunityRefreshService(store=store)
    called = []

    async def inspect(project_id, target_url, mode):
        called.append(target_url)
        return await _preflight_check(project_id, target_url, mode)

    monkeypatch.setattr(engine, '_preflight_target', inspect)
    monkeypatch.setattr(engine, '_persist_live_preflight', lambda *args, **kwargs: None)
    asyncio.run(engine._preflight_live_comment_targets(project))
    assert called == ['https://t.me/example/100']


@pytest.mark.parametrize(('status', 'reason', 'post_id', 'expected'), [
    ('NO_DISCUSSION', '', None, 'NO_DISCUSSION'),
    ('NO_DISCUSSION', 'TARGET_HAS_NO_DISCUSSION', 99, 'POST_NO_DISCUSSION'),
    ('NO_DISCUSSION', 'TARGET_DISCUSSION_CHANGED', 99, 'DISCUSSION_CHANGED'),
    ('NO_DISCUSSION', '', 98, 'CHECKED_OTHER_POST'),
    ('READY', '', 98, 'CHECKED_OTHER_POST'),
    ('READY', '', 99, None),
    ('NO_WRITE_ACCESS', 'ChatWriteForbiddenError', None, 'NO_WRITE_ACCESS'),
    ('NO_WRITE_ACCESS', 'UserBannedInChannelError', None, 'ACCOUNT_RESTRICTED'),
    ('PRECHECK_FAILED', 'ChannelPrivateError', None, 'COMMUNITY_UNAVAILABLE'),
    ('PRECHECK_FAILED', 'PRIVATE_ERROR', None, 'ACCESS_FAILED'),
    ('JOIN_REQUIRED', '', None, 'JOIN_REQUIRED'),
])
def test_saved_channel_reason_is_account_and_post_specific(status, reason, post_id, expected):
    from app.telegram_opportunity_preflight import TelegramOpportunityPreflightResult

    store, project, product = fixture()
    store.put('customer_telegram_connection', str(project), {'status': 'ACTIVE', 'telegram_user_id': 34567})
    seed(store, product, checked=datetime.now(UTC).isoformat())
    service = CustomerTelegramCommunityService(store)
    service._restrictions.observe_preflight(
        project, TelegramOpportunityPreflightResult(status, handle='example', post_id=post_id, reason=reason),
        account_key=service._restrictions.account_key(project),
    )
    store.locked = True
    row, = service.for_project(project)
    assert row.channel_reason == expected
    assert row.audience_decision == 'CONFIRMED'
    assert (row.write_access_state == 'READY') == (expected is None)
    assert 'PRIVATE_' not in row.model_dump_json() and 'telegram_user_id' not in row.model_dump_json()
    store.locked = False
    store.put('customer_telegram_connection', str(project), {'status': 'ACTIVE', 'telegram_user_id': 67890})
    store.locked = True
    switched, = service.for_project(project)
    assert switched.channel_reason == 'ACCESS_NOT_CHECKED'
    assert switched.write_access_failure is None and switched.write_access_checked_at is None


@pytest.mark.parametrize(('status', 'expected'), [
    ('READY', 'ACCESS_EXPIRED'), ('NO_DISCUSSION', 'NO_DISCUSSION'),
])
def test_old_access_and_missing_discussion_are_distinct(monkeypatch, status, expected):
    store, project, product = fixture()
    now = datetime.now(UTC)
    seed(store, product, checked=now.isoformat())
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'latest_access', lambda *_: {
        'status': status, 'checked_at': (now - timedelta(hours=7)).isoformat(),
    })
    row, = service.for_project(project, now=now)
    assert row.write_access_state == 'RECHECK_REQUIRED'
    assert row.channel_reason == expected


@pytest.mark.parametrize(('changes', 'expected'), [
    ({'action_target_url': None, 'community_only_reason': 'NO_RECENT_POST'}, 'NO_RECENT_POST'),
    ({'action_target_url': None, 'community_only_reason': 'NO_COMMENT_SURFACE'}, 'NO_COMMENT_SURFACE'),
    ({'action_target_url': None, 'community_only_reason': 'PRIVATE_ERROR'}, 'POST_UNVERIFIED'),
    ({'source_checked_at': None}, 'SOURCE_UNVERIFIED'),
    ({'source_checked_at': '2026-10-01T12:00:00Z'}, 'SOURCE_EXPIRED'),
    ({'target_published_at': '2026-10-01T12:00:00Z'}, 'POST_OUTDATED'),
])
def test_fresh_permission_does_not_establish_a_comment_target(monkeypatch, changes, expected):
    store, project, product = fixture()
    now = datetime(2026, 12, 22, 12, tzinfo=UTC)
    saved = seed(store, product, checked=now.isoformat())
    saved['native_snapshot'].update(changes)
    store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, saved['id'], saved)
    service = CustomerTelegramCommunityService(store)
    monkeypatch.setattr(service._restrictions, 'latest_access', lambda *_: {
        'status': 'READY', 'checked_at': now.isoformat(),
    })
    store.locked = True
    row, = service.for_project(project, now=now)
    assert row.write_access_state == 'READY'
    assert row.channel_reason == expected
    assert 'PRIVATE_' not in row.model_dump_json()
