import asyncio
from typing import Any

import asyncpg
import pytest

from app.auth import can_edit_plugin
from app.main import build_astrbot_plugin_source
from app.plugin_identity import PluginIdentityConflict, plugin_canonical_path
from app.store import GithubIdentityConflict, InMemoryMarketStore, PgRedisMarketStore
from tests.support.services import isolated_database

Record = dict[str, Any]


def _require_record(record: Record | None) -> Record:
    if record is None:
        raise AssertionError("Expected store record")
    return record


@pytest.mark.unit
def test_github_username_changes_keep_market_identity_and_reuse_cannot_take_ownership() -> None:
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "101", "login": "Alice"})
    plugin = store.register_plugin(alice, payload("organization"))
    with pytest.raises(GithubIdentityConflict):
        store.upsert_github_user({"id": "999", "login": "Alice"})
    renamed = store.upsert_github_user({"id": "101", "login": "RenamedAlice"})
    assert renamed["id"] == alice["id"]
    assert len(store.list_users()) == 1
    stored = _require_record(store.get_plugin(plugin["id"]))
    assert plugin_canonical_path(stored) == "/plugin/Alice/astrbot_plugin_same"
    assert can_edit_plugin(renamed, plugin)


def payload(owner: str, name: str = "astrbot_plugin_same") -> Record:
    return {
        "name": name,
        "display_name": "同名插件",
        "desc": "描述",
        "author": owner,
        "repo": f"https://github.com/{owner}/{name}",
        "tags": [],
    }


@pytest.mark.unit
def test_namespaces_use_oauth_username_and_preserve_interactions() -> None:
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "101", "login": "Alice"})
    bob = store.upsert_github_user({"id": "102", "login": "Bob"})
    first = store.register_plugin(alice, payload("organization"))
    comment = store.add_comment(first["id"], bob["id"], "hello")
    store.like_plugin(first["id"], bob["id"])
    second = store.register_plugin(bob, payload("Bob"))
    assert first["id"] != second["id"]
    assert first["name"] == second["name"]
    assert plugin_canonical_path(first) == "/plugin/Alice/astrbot_plugin_same"
    assert plugin_canonical_path(second) == "/plugin/Bob/astrbot_plugin_same"
    assert (
        plugin_canonical_path({"id": "astrbot_plugin_orphan", "name": "astrbot_plugin_orphan"})
        == ""
    )
    assert _require_record(store.get_plugin_by_author("alice", first["name"]))["id"] == first["id"]
    assert _require_record(store.get_comment(comment["id"]))["plugin_id"] == first["id"]
    assert _require_record(store.get_plugin(first["id"]))["likes"] == 1
    assert store.register_plugin(bob, payload("Bob"))["id"] == second["id"]
    feed = build_astrbot_plugin_source([first, second])
    assert list(feed) == ["$meta", "Bob/astrbot_plugin_same", "organization/astrbot_plugin_same"]
    assert all("market_plugin_id" not in feed[key] for key in feed if key != "$meta")
    carol = store.upsert_github_user({"id": "104", "login": "Carol"})
    with pytest.raises(PluginIdentityConflict):
        store.register_plugin(
            carol,
            {
                **payload("ORGANIZATION"),
                "repo": "https://github.com/carol/astrbot_plugin_same",
            },
        )
    assert not can_edit_plugin({"id": "103", "github_login": "Alice"}, first)
    assert not store.list_user_plugins("103", "Alice")
    with pytest.raises(PluginIdentityConflict):
        store.register_plugin(alice, payload("another-organization"))
    with pytest.raises(PluginIdentityConflict):
        store.merge_user_into_user(bob["id"], alice["id"])
    assert _require_record(store.get_plugin(second["id"]))["owner_user_id"] == bob["id"]
    third = store.register_plugin(alice, payload("organization", "astrbot_plugin_other"))
    with pytest.raises(PluginIdentityConflict):
        store.update_plugin_metadata(third["id"], {"name": first["name"]})
    assert _require_record(store.get_plugin(third["id"]))["name"] == "astrbot_plugin_other"


@pytest.mark.integration
def test_postgres_namespace_and_concurrent_registration() -> None:
    asyncio.run(run_postgres_namespace())


async def run_postgres_namespace() -> None:
    async with isolated_database() as url:
        store = PgRedisMarketStore(url, "redis://unused", 3600)
        pool = await asyncpg.create_pool(
            url,
            min_size=1,
            max_size=4,
            init=store._init_connection,
        )
        store.pool = pool
        try:
            alice = await store.upsert_github_user({"id": "101", "login": "Alice"})
            bob = await store.upsert_github_user({"id": "102", "login": "Bob"})
            first, second = await asyncio.gather(
                store.register_plugin(alice, payload("org")),
                store.register_plugin(bob, payload("Bob")),
            )
            assert first["id"] != second["id"]
            assert (
                _require_record(await store.get_plugin_by_author("ALICE", first["name"]))["id"]
                == first["id"]
            )

            repeated = await asyncio.gather(
                *(store.register_plugin(bob, payload("Bob")) for _ in range(3))
            )
            assert {plugin["id"] for plugin in repeated} == {second["id"]}
            assert (await store.submit_plugin(bob, payload("Bob")))["id"] == second["id"]
            assert len(await store.list_plugins()) == 2

            with pytest.raises(PluginIdentityConflict):
                await store.register_plugin(alice, payload("other-org"))
            with pytest.raises(PluginIdentityConflict):
                await store.merge_user_into_user(bob["id"], alice["id"])
            assert (
                _require_record(await store.get_plugin(first["id"]))["owner_user_id"] == alice["id"]
            )
            assert (
                _require_record(await store.get_plugin(second["id"]))["owner_user_id"] == bob["id"]
            )

            optional_name = payload("org", "astrbot_plugin_other")
            optional_name.pop("display_name")
            third = await store.register_plugin(alice, optional_name)
            assert third["display_name"] == ""
            assert (await store.submit_plugin(alice, optional_name))["display_name"] == ""
            with pytest.raises(PluginIdentityConflict):
                await store.update_plugin_metadata(third["id"], {"name": first["name"]})
            assert (
                _require_record(await store.get_plugin(third["id"]))["name"]
                == "astrbot_plugin_other"
            )
        finally:
            await pool.close()


@pytest.mark.integration
def test_postgres_revoking_primary_github_identity_selects_remaining_identity() -> None:
    asyncio.run(run_postgres_identity_revocation())


async def run_postgres_identity_revocation() -> None:
    async with isolated_database() as url:
        store = PgRedisMarketStore(url, "redis://unused", 3600)
        pool = await asyncpg.create_pool(
            url,
            min_size=1,
            max_size=2,
            init=store._init_connection,
        )
        store.pool = pool
        try:
            user = await store.upsert_github_user(
                {"id": "first-111", "login": "first_gh", "email": "first@example.com"}
            )
            (first_identity,) = await store.list_oauth_identities(user["id"])
            second_identity = await store.upsert_oauth_identity(
                user["id"],
                provider="github",
                instance_url="https://github.com",
                provider_user_id="second-222",
                provider_login="second_gh",
                provider_email="second@example.com",
            )
            primary = await store.get_user_by_id(user["id"])
            assert primary is not None and primary["github_id"] == "first-111"

            await store.revoke_oauth_identity(user["id"], first_identity["id"])
            (active,) = await store.list_oauth_identities(user["id"])
            assert active["id"] == second_identity["id"]
            remaining = await store.get_user_by_id(user["id"])
            assert remaining is not None
            assert remaining["github_id"] == "second-222"
            assert remaining["github_login"] == "second_gh"
            assert remaining["github_email"] == "second@example.com"
        finally:
            await pool.close()
