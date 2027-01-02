"""Hub addresses stay unverified until the existing discovery queue processes them."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import (
    TELEGRAM_COMMUNITY_ALIAS_NAMESPACE,
    TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE,
    TelegramCommunityRegistry,
)
from app.telegram_hub_reserve import (
    HUB_RESERVE_LIMIT,
    count_pending,
    release_hubs,
    reserve_hubs,
    select_hub_seed,
    usable_hub_reserve_count,
)
from app.telegram_similar_channels import select_seed

PRODUCT = "hub-test"
STATE = "telegram_native_replenishment"
EN = "This is a useful post for your channel and you can read it here."
RU = "Это интересная публикация, которую мы с вами можем читать и обсуждать."


@pytest.fixture
def env():
    store = MemoryRuntimeStateStore()
    registry = TelegramCommunityRegistry(store)
    return store, registry, datetime.now(UTC) + timedelta(seconds=2)


def _channel(registry, now, *, handle="seed_channel", peer=101, product=PRODUCT, **metadata):
    kind = metadata.get("surface_kind", "CHANNEL")
    return registry.upsert(
        product_id=product, canonical_key=f"telegram:entity:{peer}", title=handle,
        url=f"https://t.me/{handle}", kind=kind,
        metadata={
            "handle": handle, "telegram_entity_id": peer, "surface_kind": kind,
            "native_research_status": "VERIFIED", "audience_decision": "CONFIRMED",
            "source_checked_at": (now - timedelta(minutes=1)).isoformat(),
            "recent_context": [{
                "message_id": 25, "text": EN, "published_at": (now - timedelta(hours=1)).isoformat(),
            }],
            **metadata,
        },
    )


def _post(post_id, *handles):
    return SimpleNamespace(post_id=post_id, handles=handles, private_text="must not persist")


def _options(now, *, restricted=(), languages=("en",)):
    return {"now": now, "languages": languages, "restricted": restricted}


def _seed(registry, now, **options):
    return select_hub_seed(
        registry, PRODUCT, recent={}, previous=None, **_options(now, **options),
    )


def _stage(registry, handle, *, product=PRODUCT):
    assert registry.stage_public_handle_if_new(
        product_id=product, handle=handle, title=handle, kind="UNKNOWN",
        metadata={"source_type": "TELEGRAM_LINK"},
    )


def _create_reserve(store, registry, now, names):
    _channel(registry, now)
    state = {"audience_scope": "current"}
    assert reserve_hubs(
        registry, PRODUCT, _seed(registry, now), [_post(5, *names)], state=state, **_options(now),
    ) == len(names)
    store.put(STATE, PRODUCT, state)
    return state


def test_seed_uses_current_identity_language_restrictions_and_independent_rotation(env):
    _, registry, now = env
    first = _channel(registry, now)
    _channel(registry, now, handle="other_seed", peer=102)
    _channel(registry, now, handle="seed_group", peer=103, surface_kind="GROUP")
    _channel(registry, now, handle="seed_unknown", peer=104, audience_decision="UNKNOWN")
    _channel(registry, now, handle="other_project_seed", peer=105, product="other")
    _channel(registry, now, handle="russian_seed", peer=106, recent_context=[{
        "message_id": 3, "text": RU, "published_at": (now - timedelta(hours=1)).isoformat(),
    }])
    seed = _seed(registry, now)
    assert seed and seed.entity_id in (101, 102)
    other = select_hub_seed(
        registry, PRODUCT, recent={seed.digest: now.isoformat()}, previous=seed.digest, **_options(now),
    )
    assert other and other.entity_id != seed.entity_id and other.digest != seed.digest
    assert select_hub_seed(
        registry, PRODUCT, recent={seed.digest, other.digest}, previous=other.digest, **_options(now),
    ) is None
    similar = select_seed(
        registry, PRODUCT, recent={}, previous=None,
        **_options(now, restricted={"other_seed" if seed.entity_id == 101 else "seed_channel"}),
    )
    assert similar and similar.entity_id == seed.entity_id and similar.digest != seed.digest
    assert _seed(registry, now, restricted=("seed_channel", "other_seed")) is None
    assert _seed(registry, now, languages=("ru",)).entity_id == 106
    assert first["id"]


def test_reserve_retains_all_public_links_and_later_unique_hub_post_candidates(env):
    store, registry, now = env
    _channel(registry, now)
    _stage(registry, "known_channel")
    _stage(registry, "peer_031", product="other")
    # Include a historical alias even if its old row is hidden from list_for_product.
    alias = "handle:historical_alias"
    store.put(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, f"{PRODUCT}:{alias}", {
        "product_id": PRODUCT, "alias": alias, "registry_id": "old-row",
    })
    state = {"other_state": 9}
    names = tuple(f"peer_{number:03d}" for number in range(31))
    posts = [
        _post(7, *names, "PEER_000", "seed_channel", "known_channel", "historical_alias",
              "forbidden_channel", "test_bot", "https://t.me/+invite", "hoſtname"),
        _post(8, "peer_031"),  # A second qualifying post, globally deduped by transport.
        _post(True, "invalid_post"),
        _post(0, "another_invalid"),
    ]
    assert reserve_hubs(
        registry, PRODUCT, _seed(registry, now), posts, state=state,
        **_options(now, restricted=("FORBIDDEN_CHANNEL",)),
    ) == 32
    assert [item["handle"] for item in state["hub_reserve"]] == [*names, "peer_031"]
    assert state["hub_reserve"][-1]["post_id"] == 8
    assert {frozenset(item) for item in state["hub_reserve"]} == {
        frozenset({"origin", "handle", "post_id", "saved_at"})
    }
    assert state["other_state"] == 9
    assert len(registry.list_for_product(PRODUCT)) == 2  # No staging while merely collecting.
    assert store.get(STATE, PRODUCT) is None  # The caller owns the reservation's persistence.
    assert reserve_hubs(
        registry, PRODUCT, _seed(registry, now), posts, state=state,
        **_options(now, restricted=("FORBIDDEN_CHANNEL",)),
    ) == 0
    assert usable_hub_reserve_count(
        registry, PRODUCT, state, **_options(now, restricted=("FORBIDDEN_CHANNEL",)),
    ) == 32


def test_reserve_limit_retention_and_invalid_data_are_bounded_and_cleaned(env):
    store, registry, now = env
    _channel(registry, now)
    state = {}
    names = tuple(f"peer_{number:03d}" for number in range(HUB_RESERVE_LIMIT + 10))
    assert reserve_hubs(
        registry, PRODUCT, _seed(registry, now),
        [_post(345, *names)], state=state, **_options(now),
    ) == HUB_RESERVE_LIMIT
    valid = state["hub_reserve"][0]
    state["hub_reserve"] = [
        {**valid, "unexpected_text": "not retained"},
        {**valid, "handle": "old_channel", "saved_at": (now - timedelta(days=30)).isoformat()},
        {**valid, "handle": "future_channel", "saved_at": (now + timedelta(seconds=1)).isoformat()},
        {**valid, "handle": "bad_post", "post_id": -1},
        {**valid, "handle": "bad_origin", "origin": "private_url"},
        {**valid, "handle": "PEER_000"},
        {**valid, "handle": "+private"},
    ]
    store.put(STATE, PRODUCT, state)
    clean, added = release_hubs(store, STATE, registry, PRODUCT, state, room=0, **_options(now))
    assert added == 0 and clean["hub_reserve"] == [valid]
    assert clean == store.get(STATE, PRODUCT)


def test_release_batches_respect_shared_fresh_verification_queue_and_remain_research_only(env):
    store, registry, now = env
    names = tuple(f"new_peer_{number}" for number in range(30))
    state = _create_reserve(store, registry, now, names)
    for number in range(6):
        _stage(registry, f"pending_{number}")
    _stage(registry, "isolated_pending", product="other")
    assert count_pending(registry, PRODUCT, now=now) == 6
    assert release_hubs(store, STATE, registry, PRODUCT, state, room=99, **_options(now)) == (state, 0)
    # Old unresolved addresses don't block the fresh queue indefinitely.
    for row in registry.list_for_product(PRODUCT):
        if row["metadata"]["handle"] in ("pending_2", "pending_3", "pending_4", "pending_5"):
            store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], {
                **row, "first_seen_at": (now - timedelta(days=2)).isoformat(),
            })
    assert count_pending(registry, PRODUCT, now=now) == 2
    after, added = release_hubs(store, STATE, registry, PRODUCT, state, room=99, **_options(now))
    assert added == 3 and len(after["hub_reserve"]) == 27
    assert after["last_hub_release_at"] == now.isoformat()
    staged = [row for row in registry.list_for_product(PRODUCT)
              if row["metadata"].get("source_type") == "TELEGRAM_HUB_POST"]
    assert {row["metadata"]["handle"] for row in staged} == set(names[:3])
    for row in staged:
        assert row["kind"] == "UNKNOWN"
        meta = registry.hydrate_metadata(row)
        assert meta["audience_decision"] == "UNKNOWN"
        assert meta["native_research_status"] == "NOT_CHECKED"
        assert meta["actionability"] == "RESEARCH_ONLY"
        assert not meta["publisher_permission_verified"] and meta["action_target_url"] is None
        assert meta["hub_post_id"] == 5
    final, added = release_hubs(store, STATE, registry, PRODUCT, after, room=3, **_options(now))
    assert added == 1 and len(final["hub_reserve"]) == 26
    assert count_pending(registry, PRODUCT, now=now) == 6
    assert release_hubs(store, STATE, registry, PRODUCT, final, room=3, **_options(now)) == (final, 0)


@pytest.mark.parametrize("cause", ("rejected", "wrong_language", "restricted"))
def test_origin_change_invalidates_reserve_before_release(env, cause):
    store, registry, now = env
    state = _create_reserve(store, registry, now, ("next_one", "next_two", "next_three"))
    options = _options(now)
    if cause == "rejected":
        row = registry.list_for_product(PRODUCT)[0]
        store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], {
            **row, "audience_fit": {**row["audience_fit"], "status": "REJECTED", "confirmed": False},
        })
    elif cause == "wrong_language":
        options["languages"] = ("ru",)
    else:
        options["restricted"] = ("seed_channel",)
    assert usable_hub_reserve_count(registry, PRODUCT, state, **options) == 0
    clean, added = release_hubs(store, STATE, registry, PRODUCT, state, **options)
    assert added == 0 and not clean["hub_reserve"]
    assert len(registry.list_for_product(PRODUCT)) == 1


@pytest.mark.parametrize("conflict", ("row", "alias", "candidate", "state"))
def test_release_aborts_entire_batch_when_atomic_guard_changes(env, monkeypatch, conflict):
    store, registry, now = env
    state = _create_reserve(store, registry, now, ("next_one", "next_two", "next_three"))
    source = registry.list_for_product(PRODUCT)[0]
    replace = store.replace_snapshots

    def racing_replace(changes, **kwargs):
        if conflict == "row":
            store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, source["id"], {
                **source,
                "audience_fit": {**source["audience_fit"], "status": "REJECTED", "confirmed": False},
            })
        elif conflict == "alias":
            alias = "handle:seed_channel"
            store.put(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, f"{PRODUCT}:{alias}", {
                "product_id": PRODUCT, "alias": alias, "registry_id": "new-owner",
            })
        elif conflict == "candidate":
            alias = "handle:next_two"
            store.put(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, f"{PRODUCT}:{alias}", {
                "product_id": PRODUCT, "alias": alias, "registry_id": "competing-candidate",
            })
        else:
            store.put(STATE, PRODUCT, {**state, "changed": True})
        return replace(changes, **kwargs)

    monkeypatch.setattr(store, "replace_snapshots", racing_replace)
    assert release_hubs(store, STATE, registry, PRODUCT, state, **_options(now)) == (state, 0)
    assert store.get(STATE, PRODUCT)["hub_reserve"] == state["hub_reserve"]
    assert len(registry.list_for_product(PRODUCT)) == 1


def test_already_reassigned_source_alias_is_pruned_without_blocking_other_origins(env):
    store, registry, now = env
    state = _create_reserve(store, registry, now, ("next_one", "next_two", "next_three"))
    _channel(registry, now, handle="other_seed", peer=102)
    old = _channel(registry, now)
    old_seed = _seed(registry, now, restricted=("other_seed",))
    other = select_hub_seed(
        registry, PRODUCT, recent={old_seed.digest}, previous=old_seed.digest, **_options(now),
    )
    assert other and reserve_hubs(
        registry, PRODUCT, other, [_post(7, "new_one", "new_two", "new_three")],
        state=state, **_options(now),
    ) == 3
    store.put(STATE, PRODUCT, state)
    alias = "handle:seed_channel"
    store.put(TELEGRAM_COMMUNITY_ALIAS_NAMESPACE, f"{PRODUCT}:{alias}", {
        "product_id": PRODUCT, "alias": alias, "registry_id": "new-owner",
    })
    assert old["id"] != "new-owner"
    assert _seed(registry, now).handle == "other_seed"
    assert usable_hub_reserve_count(registry, PRODUCT, state, **_options(now)) == 3
    clean, added = release_hubs(store, STATE, registry, PRODUCT, state, **_options(now))
    assert added == 3 and not clean["hub_reserve"]
    assert not registry.knows_public_handle(PRODUCT, "next_one")
    assert registry.knows_public_handle(PRODUCT, "new_one")
