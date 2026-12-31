from __future__ import annotations

import asyncio
from typing import Any

import asyncpg
import pytest
from fastapi import HTTPException

from app.artifacts.manual_review import _pg_has_collaborator_grant
from app.cdn import _lock_delegated_grant
from test_git_oauth_postgres import oauth_schema

pytestmark = pytest.mark.integration


Record = dict[str, Any]


def _http_detail(exc: HTTPException) -> Record:
    detail = exc.detail
    if not isinstance(detail, dict):
        raise AssertionError("HTTPException detail must be a dict")
    return detail


def _record(value: object) -> Record:
    if isinstance(value, BaseException):
        raise value
    if not isinstance(value, dict):
        raise AssertionError("Expected a record")
    return value


def test_concurrent_invitations_expiry_and_scope_update() -> None:
    async def scenario() -> None:
        async with oauth_schema() as (store, db):
            results = await asyncio.gather(
                *(
                    store.create_plugin_management_grant(
                        "owner-1", "reviewer-1", "selected", ["plugin-1"]
                    )
                    for _ in range(2)
                ),
                return_exceptions=True,
            )
            created_value = next(item for item in results if isinstance(item, dict))
            conflict = next(item for item in results if isinstance(item, HTTPException))
            created = _record(created_value)
            conflict_detail = _http_detail(conflict)
            conflict_code = conflict_detail.get("code")
            assert conflict.status_code == 409 and conflict_code == "plugin_grant_conflict"
            assert created["plugin_ids"] == ["plugin-1"]
            assert await db.fetchval("SELECT count(*) FROM plugin_management_grants") == 1

            await db.execute(
                "UPDATE plugin_management_grants SET expires_at = now() - interval '1 minute' "
                "WHERE id = $1",
                created["id"],
            )
            with pytest.raises(HTTPException) as expired:
                await store.accept_plugin_management_grant(created["id"], "reviewer-1")
            assert _http_detail(expired.value)["code"] == "plugin_grant_expired"
            replacement = await store.create_plugin_management_grant(
                "owner-1", "reviewer-1", "all_future", []
            )
            assert (
                await db.fetchval(
                    "SELECT status FROM plugin_management_grants WHERE id = $1", created["id"]
                )
                == "expired"
            )
            await store.accept_plugin_management_grant(replacement["id"], "reviewer-1")

            # Updating an existing grant must not wait for the invitation pair lock.
            async with db.transaction(), asyncio.timeout(5):
                await store._pg_grant_lock_pair(db, "owner-1", "reviewer-1")
                updated = await store.update_plugin_management_grant(
                    replacement["id"], "owner-1", scope="selected", plugin_ids=["plugin-1"]
                )
            assert updated["status"] == "active" and updated["plugin_ids"] == ["plugin-1"]
            assert not await store.find_active_plugin_management_grant(
                "reviewer-1", require_all_future=True
            )
            assert (
                await db.fetchval(
                    "SELECT plugin_id FROM plugin_management_grant_plugins WHERE grant_id = $1",
                    replacement["id"],
                )
                == "plugin-1"
            )

    asyncio.run(scenario())


def test_review_and_cdn_require_the_active_grant_for_the_same_plugin() -> None:
    async def scenario() -> None:
        async with oauth_schema() as (store, db):
            repo = "https://github.com/alice/astrbot_plugin_advanced"
            await db.execute(
                "UPDATE market_plugins SET normalized_repo = $1 WHERE id = 'plugin-1'", repo
            )
            grant = await store.create_plugin_management_grant(
                "owner-1", "reviewer-1", "selected", ["plugin-1"]
            )
            artifact = {"owner_user_id": "owner-1", "plugin_id": "plugin-1"}
            actor = {"id": "reviewer-1", "role": "admin"}
            proof = {"management_grant_id": grant["id"], "user_id": actor["id"]}
            assert not await _pg_has_collaborator_grant(db, artifact, actor)
            await store.accept_plugin_management_grant(grant["id"], actor["id"])
            assert await _pg_has_collaborator_grant(db, artifact, actor)
            with pytest.raises(HTTPException) as wrong_plugin:
                await _lock_delegated_grant(db, proof, repo, plugin_id="other-plugin")
            assert _http_detail(wrong_plugin.value)["code"] == "plugin_management_grant_revoked"

            async with db.transaction():
                await _lock_delegated_grant(db, proof, repo.upper(), plugin_id="plugin-1")
                pool = store.pool
                assert pool is not None
                with pytest.raises(asyncpg.LockNotAvailableError):
                    await pool.fetchval(
                        "SELECT id FROM plugin_management_grants WHERE id = $1 FOR UPDATE NOWAIT",
                        grant["id"],
                    )
            await store.revoke_plugin_management_grant(grant["id"], "owner-1")
            assert not await _pg_has_collaborator_grant(db, artifact, actor)
            with pytest.raises(HTTPException) as revoked:
                await _lock_delegated_grant(db, proof, repo, plugin_id="plugin-1")
            assert revoked.value.status_code == 403
            assert _http_detail(revoked.value)["code"] == "plugin_management_grant_revoked"

    asyncio.run(scenario())


def test_delegated_plugins_normalize_metadata_and_track_ownership() -> None:
    async def scenario() -> None:
        async with oauth_schema() as (store, db):
            await db.execute(
                """UPDATE market_plugins SET desc_text = '原始描述', status = 'listed',
                          metadata = '{"cdn_enabled":true,"repo_version":"v1.2.0"}'::jsonb
                    WHERE id = 'plugin-1'"""
            )
            grant = await store.create_plugin_management_grant(
                "owner-1", "reviewer-1", "all_future", []
            )
            await store.accept_plugin_management_grant(grant["id"], "reviewer-1")
            (item,) = await store.list_delegated_plugins_for_user("reviewer-1")
            assert item["desc"] == "原始描述" and "desc_text" not in item
            assert item["repo_version"] == "v1.2.0" and item["cdn_enabled"] is True
            assert item["management_role"] == "collaborator"
            assert item["delegated_owner_username"] == "alice"
            assert item["delegated_grant_id"] == grant["id"]

            await db.execute(
                "UPDATE market_plugins SET owner_user_id = 'reviewer-1' WHERE id = 'plugin-1'"
            )
            assert await store.list_delegated_plugins_for_user("reviewer-1") == []
            assert (
                await store.find_active_plugin_management_grant("reviewer-1", plugin_id="plugin-1")
                is None
            )

    asyncio.run(scenario())
