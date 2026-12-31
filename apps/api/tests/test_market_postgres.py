from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack

import pytest

from app.auth import Role
from app.store import PgRedisMarketStore
from test_git_oauth_postgres import oauth_schema
from tests.support.services import isolated_database, redis_url

pytestmark = pytest.mark.integration


def test_pg_redis_store_round_trip() -> None:
    asyncio.run(run_pg_redis_store_round_trip())


async def run_pg_redis_store_round_trip() -> None:
    async with AsyncExitStack() as stack:
        url = await stack.enter_async_context(isolated_database())
        store = PgRedisMarketStore(url, redis_url(), session_ttl_seconds=60)
        stack.push_async_callback(store.close)
        await store.connect()
        admin = await store.create_internal_admin("admin", "hash")
        alice = await store.upsert_github_user({"login": "alice", "name": "Alice"})
        assert admin["role"] == Role.CORE_ADMIN
        assert alice["role"] == Role.USER
        await store.update_user_role(alice["id"], Role.ADMIN.value)
        await store.upsert_options({"SITE_NAME": "Database Site"})
        assert (await store.list_options())["SITE_NAME"] == "Database Site"

        plugin = await store.submit_plugin(
            alice,
            {
                "name": "astrbot_plugin_demo",
                "display_name": "Demo",
                "desc": "Demo plugin",
                "author": "Alice",
                "repo": "https://github.com/alice/astrbot_plugin_demo",
                "tags": ["demo"],
            },
        )
        assert plugin["status"] == "pending"
        assert await store.list_public_plugins() == []

        listed = await store.update_plugin_status(plugin["id"], "listed", alice["id"])
        assert listed and listed["status"] == "listed"

        comment = await store.add_comment(plugin["id"], alice["id"], "Nice")
        assert comment["body"] == "Nice"
        assert len(await store.list_comments(plugin["id"])) == 1

        unlisted = await store.unlist_plugin(plugin["id"], admin["id"], "Needs fixes")
        assert unlisted and unlisted["unlist_reason"] == "Needs fixes"
        notification = await store.create_notification(
            alice["id"],
            "插件已下架",
            "Demo 已被管理员下架。原因：Needs fixes",
            "plugin_unlisted",
            {"plugin_id": plugin["id"], "reason": "Needs fixes"},
        )
        notifications = await store.list_notifications(alice["id"])
        assert notifications[0]["id"] == notification["id"]
        assert notifications[0]["metadata"]["reason"] == "Needs fixes"

        api_key = await store.issue_api_key("Alice Client", alice["id"], ["market:read"])
        assert api_key["key"].startswith("sk-ah-")
        user_keys = await store.list_api_keys_for_user(alice["id"])
        assert user_keys[0]["id"] == api_key["id"]
        assert await store.delete_api_key(alice["id"], api_key["id"]) == 1
        assert await store.list_api_keys_for_user(alice["id"]) == []

        session = await store.create_session(alice["id"])
        loaded_user = await store.get_user_by_session(session["token"])
        assert loaded_user is not None
        assert loaded_user["github_login"] == "alice"
        assert await store.revoke_session(session["token"]) is True
        assert await store.get_user_by_session(session["token"]) is None


def test_comment_list_and_like_use_uploaded_avatar_before_oauth() -> None:
    async def scenario() -> None:
        async with oauth_schema() as (store, db):
            avatar = "/v1/storage/public/stobj_alice?v=123456abcdef"
            oauth = "https://avatars.example.test/reviewer"
            await db.execute("UPDATE market_users SET avatar_url = $1", oauth)
            await store.set_user_uploaded_avatar(
                "owner-1",
                url=avatar,
                profile_id="avatars",
                object_id="stobj_alice",
                sha256="a" * 64,
                expected_object_id="",
            )
            comment = await store.add_comment("plugin-1", "owner-1", "Uploaded")
            await store.add_comment("plugin-1", "reviewer-1", "OAuth")
            listed = await store.list_comments("plugin-1")
            assert {row["body"]: row["avatar_url"] for row in listed} == {
                "Uploaded": avatar,
                "OAuth": oauth,
            }
            liked = await store.like_comment(comment["id"], "reviewer-1")
            assert liked and liked["liked"] and liked["likes"] == 1
            assert liked["avatar_url"] == avatar
            unliked = await store.unlike_comment(comment["id"], "reviewer-1")
            assert unliked and not unliked["liked"] and unliked["likes"] == 0
            assert unliked["avatar_url"] == avatar

    asyncio.run(scenario())
