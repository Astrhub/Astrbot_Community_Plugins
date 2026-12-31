from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import asyncpg
import pytest
from fastapi import HTTPException

from app import github_app_store
from app.store import InMemoryMarketStore, LocalFileMarketStore, PgRedisMarketStore
from test_git_oauth_postgres import oauth_schema
from tests.support.services import isolated_database


Record = dict[str, Any]


def _http_detail(exc: HTTPException) -> dict[str, Any]:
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


STORE_KINDS = [
    pytest.param("memory", marks=pytest.mark.unit),
    pytest.param("local", marks=pytest.mark.unit),
    pytest.param("postgres", marks=pytest.mark.integration),
]
OWNER, OTHER = "owner-1", "reviewer-1"
INSTALL: Record = {
    "installation_id": "10",
    "app_id": "11",
    "linked_user_id": OWNER,
    "account_type": "Organization",
    "account_login": "Demo",
    "account_id": "22",
    "installed_by_github_id": "33",
    "installed_by_github_login": "Alice",
    "permissions": {"contents": "read"},
    "repository_selection": "selected",
}
REPO: Record = {
    "repo_external_id": "101",
    "repo_url": "https://github.com/Demo/One.git",
    "normalized_repo": "https://github.com/demo/one",
    "owner_id": "22",
    "is_private": False,
    "is_archived": False,
}
SECOND: Record = {
    **REPO,
    "repo_external_id": "102",
    "repo_url": "https://github.com/Demo/Two",
    "normalized_repo": "https://github.com/demo/two",
}
BIND: Record = {
    "normalized_repo": REPO["normalized_repo"],
    "repo_url": REPO["repo_url"],
    "provider": "github",
    "verification_method": "github_app",
    "installation_id": "10",
    "repo_external_id": "101",
    "owner_id": "22",
}


@asynccontextmanager
async def open_store(kind: str, path: Path) -> AsyncIterator[Any]:
    if kind == "postgres":
        async with oauth_schema() as (store, _):
            yield store
        return
    seed = {"users": [{"id": OWNER}, {"id": OTHER}]}
    if kind == "memory":
        yield InMemoryMarketStore(seed)
    else:
        store = LocalFileMarketStore(path, seed=seed)
        store.connect()
        try:
            yield store
        finally:
            store.close()


async def call(store: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    method = getattr(store, name)
    if inspect.iscoroutinefunction(method):
        return await method(*args, **kwargs)
    return await asyncio.to_thread(method, *args, **kwargs)


@pytest.mark.parametrize("kind", STORE_KINDS)
def test_installation_claim_snapshot_and_revocation(kind: str, tmp_path: Path) -> None:
    async def scenario() -> None:
        async with open_store(kind, tmp_path / "market.json") as store:
            claims = await asyncio.gather(
                *(
                    call(
                        store,
                        "upsert_github_app_installation",
                        {**INSTALL, "linked_user_id": u},
                        repos=[REPO],
                    )
                    for u in (OWNER, OTHER)
                ),
                return_exceptions=True,
            )
            (winner,) = [c for c in claims if isinstance(c, dict)]
            (conflict,) = [c for c in claims if isinstance(c, HTTPException)]
            assert (conflict.status_code, _http_detail(conflict)["code"]) == (
                409,
                "github_app_installation_conflict",
            )
            uid = winner["linked_user_id"]
            other = OTHER if uid == OWNER else OWNER
            assert winner["synced_at"] and winner["revoked_at"] is None
            assert winner["installed_by_github_login"] == "Alice"
            assert await call(store, "list_user_github_app_installations", uid) == [winner]
            assert await call(store, "list_user_github_app_repos", other) == []
            assert (
                await call(store, "revoke_github_app_installation", "10", linked_user_id=other)
                is None
            )
            assert await call(store, "get_github_app_installation", "10") == winner
            found = await call(
                store, "find_active_github_app_installation_for_repo", REPO["repo_url"]
            )
            assert (found["installation_id"], found["owner_id"], found["repo_external_id"]) == (
                "10",
                "22",
                "101",
            )
            assert found == await call(
                store, "find_active_github_app_repo_for_user", uid, REPO["normalized_repo"]
            )
            assert not await call(
                store, "find_active_github_app_repo_for_user", other, REPO["repo_url"]
            )
            for user, changes in (
                (other, {}),
                (uid, {"repo_external_id": "99"}),
                (uid, {"owner_id": "123"}),
                (uid, {"installation_id": "999"}),
            ):
                with pytest.raises(HTTPException):
                    await call(store, "upsert_git_repository_binding", user, **{**BIND, **changes})
            original = await call(store, "upsert_git_repository_binding", uid, **BIND)
            snapshots = await asyncio.gather(
                *(
                    call(
                        store,
                        "update_github_app_installation_snapshot",
                        winner,
                        [REPO, SECOND],
                        expected_updated_at=winner["updated_at"],
                    )
                    for _ in range(2)
                )
            )
            (current,) = [s for s in snapshots if s]
            assert snapshots.count(None) == 1
            assert datetime.fromisoformat(current["updated_at"]) > datetime.fromisoformat(
                winner["updated_at"]
            )
            assert (
                await call(store, "get_active_git_repository_binding", REPO["normalized_repo"])
                == original
            )
            await call(store, "apply_github_app_installation_repo_delta", "10", [], ["101"])
            assert (
                await call(store, "get_active_git_repository_binding", REPO["normalized_repo"])
                is None
            )
            assert (
                await call(
                    store,
                    "update_github_app_installation_snapshot",
                    current,
                    [REPO],
                    expected_updated_at=current["updated_at"],
                )
                is None
            )
            assert [
                r["repo_external_id"]
                for r in await call(store, "list_github_app_installation_repos", "10")
            ] == ["102"]
            if isinstance(store, PgRedisMarketStore):
                pool = store.pool
                assert pool is not None
                active = await pool.fetchval(
                    "SELECT active FROM market_github_app_installation_repos WHERE installation_id='10' AND repo_external_id='101'"
                )
            else:
                active = store.state["githubAppRepos"]["10"]["101"]["active"]
            assert active is False
            # A concurrent writer either binds first and is revoked, or sees the removal and fails.
            await call(store, "replace_github_app_installation_repos", "10", [REPO])
            rebound, revoked = await asyncio.gather(
                call(store, "upsert_git_repository_binding", uid, **BIND),
                call(
                    store,
                    "revoke_github_app_installation",
                    "10",
                    linked_user_id=uid,
                    reason="unlink",
                ),
                return_exceptions=True,
            )
            assert isinstance(rebound, (dict, HTTPException))
            revoked_record = _record(revoked)
            assert revoked_record["revoked_at"] and revoked_record["revoke_reason"] == "unlink"
            assert (
                await call(store, "get_active_git_repository_binding", REPO["normalized_repo"])
                is None
            )
            assert (
                await call(store, "apply_github_app_installation_repo_delta", "10", [REPO], [])
                == []
            )
            assert await call(store, "replace_github_app_installation_repos", "10", [REPO]) == []
            assert (
                await call(
                    store,
                    "update_github_app_installation_snapshot",
                    {**revoked_record, "status": "active"},
                    [REPO],
                    expected_updated_at=revoked_record["updated_at"],
                )
                is None
            )
            claimed = await call(
                store,
                "upsert_github_app_installation",
                {**INSTALL, "linked_user_id": other},
                repos=[REPO],
            )
            assert claimed["status"] == "active"
            assert (
                await call(store, "revoke_github_app_installation", "10", linked_user_id=uid)
                is None
            )
            tombstone = await call(store, "revoke_github_app_installation", "10", status="deleted")
            assert tombstone["status"] == "deleted" and tombstone["revoked_at"]
            assert (
                await call(
                    store,
                    "update_github_app_installation_snapshot",
                    claimed,
                    [REPO],
                    expected_updated_at=tombstone["updated_at"],
                )
                is None
            )
            with pytest.raises(HTTPException):
                await call(store, "upsert_github_app_installation", claimed)

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", STORE_KINDS)
@pytest.mark.parametrize("initial", ["missing", "revoked"])
def test_callback_claim_cannot_restore_removed_repo(
    kind: str, initial: str, tmp_path: Path
) -> None:
    async def scenario() -> None:
        async with open_store(kind, tmp_path / "market.json") as store:
            upsert = "upsert_github_app_installation"
            get = "get_github_app_installation"
            iid = INSTALL["installation_id"]
            if initial == "revoked":
                await call(store, upsert, INSTALL)
                await call(store, "revoke_github_app_installation", iid)

            observed = await call(store, get, iid)
            expected = observed["updated_at"] if observed else None
            claim = {"repos": [REPO, SECOND], "expected_updated_at": expected}
            results = await asyncio.gather(
                call(store, upsert, INSTALL, **claim),
                call(store, upsert, INSTALL, **claim),
                return_exceptions=True,
            )
            (winner,) = [result for result in results if isinstance(result, dict)]
            assert winner["status"] == "active" and results.count(None) == 1

            await call(store, "upsert_git_repository_binding", OWNER, **BIND)
            remaining = await call(
                store,
                "apply_github_app_installation_repo_delta",
                iid,
                [],
                [REPO["repo_external_id"]],
            )
            after_removal = await call(store, get, iid)
            assert [r["repo_external_id"] for r in remaining] == [SECOND["repo_external_id"]]

            # The delayed callback still holds its original observation and pre-webhook repository list.
            assert await call(store, upsert, INSTALL, **claim) is None
            with pytest.raises(HTTPException) as exc:
                await call(store, upsert, {**INSTALL, "linked_user_id": OTHER}, **claim)
            assert (exc.value.status_code, _http_detail(exc.value)["code"]) == (
                409,
                "github_app_installation_conflict",
            )
            assert await call(store, get, iid) == after_removal
            assert await call(store, "list_github_app_installation_repos", iid) == remaining
            assert not await call(
                store, "find_active_github_app_repo_for_user", OWNER, REPO["repo_url"]
            )
            assert not await call(
                store, "get_active_git_repository_binding", REPO["normalized_repo"]
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", STORE_KINDS)
def test_app_binding_generations_isolation_and_delivery_retry(kind: str, tmp_path: Path) -> None:
    async def scenario() -> None:
        async with open_store(kind, tmp_path / "market.json") as store:
            await call(store, "upsert_github_app_installation", INSTALL, repos=[REPO, SECOND])
            await call(
                store,
                "upsert_github_app_installation",
                {**INSTALL, "installation_id": "20"},
                repos=[REPO],
            )
            oauth = {
                **BIND,
                "installation_id": "",
                "verification_method": "oauth",
                "credential_ref": "cred",
            }
            first = await call(store, "upsert_git_repository_binding", OWNER, **oauth)
            app = await call(store, "upsert_git_repository_binding", OWNER, **BIND)
            assert (
                app["binding_generation"] == first["binding_generation"] + 1
                and app["credential_ref"] == ""
            )
            repeat = await call(store, "upsert_git_repository_binding", OWNER, **BIND)
            assert repeat["binding_generation"] == app["binding_generation"]
            identity = await call(
                store,
                "upsert_oauth_identity",
                OWNER,
                provider="github",
                instance_url="https://github.com",
                provider_user_id="42",
                provider_login="installer",
                credential_ref="cred",
            )
            await call(store, "revoke_oauth_identity", OWNER, identity["id"])
            assert (
                await call(store, "get_active_git_repository_binding", BIND["normalized_repo"])
                == repeat
            )
            switch = await call(
                store, "upsert_git_repository_binding", OWNER, **{**BIND, "installation_id": "20"}
            )
            assert switch["binding_generation"] == app["binding_generation"] + 1
            await call(store, "replace_github_app_installation_repos", "10", [])
            assert (
                await call(store, "get_active_git_repository_binding", BIND["normalized_repo"])
                == switch
            )
            assert (
                await call(
                    store,
                    "revoke_git_repository_bindings_for_installation",
                    "20",
                    normalized_repos=[],
                )
                == 0
            )
            assert (
                await call(
                    store,
                    "revoke_git_repository_bindings_for_installation",
                    "20",
                    normalized_repos=[SECOND["repo_url"]],
                )
                == 0
            )
            assert (
                await call(
                    store,
                    "revoke_git_repository_bindings_for_installation",
                    "20",
                    normalized_repos=[REPO["repo_url"]],
                    reason="removed",
                )
                == 1
            )
            assert (
                await call(store, "get_active_git_repository_binding", BIND["normalized_repo"])
                is None
            )
            restored = await call(
                store, "upsert_git_repository_binding", OWNER, **{**BIND, "installation_id": "20"}
            )
            back = await call(store, "upsert_git_repository_binding", OWNER, **oauth)
            assert (
                back["installation_id"] == ""
                and back["binding_generation"] == restored["binding_generation"] + 1
            )
            await call(store, "revoke_github_app_installation", "20", status="suspended")
            assert (
                await call(store, "get_active_git_repository_binding", BIND["normalized_repo"])
                == back
            )
            recorded = await asyncio.gather(
                *(
                    call(store, "record_github_app_webhook_delivery", "delivery", 60)
                    for _ in range(6)
                )
            )
            assert recorded.count(True) == 1
            assert await call(store, "record_github_app_webhook_delivery", "state:delivery")
            assert await call(store, "forget_github_app_webhook_delivery", "delivery")
            assert await call(store, "record_github_app_webhook_delivery", "delivery")
            assert not await call(store, "record_github_app_webhook_delivery", "state:delivery")
            now = 1_800_000_000.0
            if kind == "postgres":
                before = await store.pool.fetchval("SELECT now()")
                assert await call(store, "record_github_app_webhook_delivery", "expires", 60)
                assert not await call(store, "record_github_app_webhook_delivery", "expires")
                row = await store.pool.fetchrow(
                    "SELECT expires_at, now() FROM market_github_app_webhook_deliveries "
                    "WHERE delivery_id='expires'"
                )
                assert row is not None
                expiry, after = row
                ttl = timedelta(seconds=60)
                assert before + ttl <= expiry <= after + ttl
                await store.pool.execute(
                    "UPDATE market_github_app_webhook_deliveries SET expires_at = now() "
                    "WHERE delivery_id='expires'"
                )
                assert await call(store, "record_github_app_webhook_delivery", "expires")
            else:
                now = 1_800_000_000.0
                with patch.object(github_app_store, "time", SimpleNamespace(time=lambda: now)):
                    assert await call(store, "record_github_app_webhook_delivery", "expires", 60)
                    assert not await call(store, "record_github_app_webhook_delivery", "expires")
                    assert store.state["githubAppDeliveries"]["expires"] == now + 60
                    now += 60
                    assert await call(store, "record_github_app_webhook_delivery", "expires")
            with pytest.raises(ValueError):
                await call(store, "revoke_git_repository_bindings_for_installation", "")
            assert (
                await call(store, "get_active_git_repository_binding", BIND["normalized_repo"])
                == back
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", STORE_KINDS)
def test_snapshot_preserves_identity_and_rolls_back_invalid_input(
    kind: str, tmp_path: Path
) -> None:
    async def scenario() -> None:
        async with open_store(kind, tmp_path / "market.json") as store:
            initial = await call(
                store, "upsert_github_app_installation", INSTALL, repos=[REPO, SECOND]
            )
            binding = await call(store, "upsert_git_repository_binding", OWNER, **BIND)
            with pytest.raises(ValueError):
                await call(
                    store,
                    "upsert_github_app_installation",
                    {**INSTALL, "account_login": "changed"},
                    repos=[SECOND, {**REPO, "normalized_repo": SECOND["normalized_repo"]}],
                )
            with pytest.raises(ValueError, match="Duplicate active repository"):
                await call(
                    store,
                    "apply_github_app_installation_repo_delta",
                    "10",
                    [{**REPO, "repo_external_id": "303"}],
                    ["102"],
                )
            assert await call(
                store, "find_active_github_app_repo_for_user", OWNER, SECOND["repo_url"]
            )
            assert await call(store, "get_github_app_installation", "10") == initial
            assert (
                await call(store, "get_active_git_repository_binding", BIND["normalized_repo"])
                == binding
            )
            await call(store, "upsert_github_app_installation", INSTALL)
            assert await call(
                store, "find_active_github_app_repo_for_user", OWNER, REPO["repo_url"]
            )
            for changes in (
                {"is_private": True},
                {"is_archived": True},
                {"disabled": True},
                {"owner_id": "other"},
                {"active": False},
            ):
                await call(
                    store, "replace_github_app_installation_repos", "10", [{**REPO, **changes}]
                )
                assert not await call(
                    store, "find_active_github_app_repo_for_user", OWNER, REPO["repo_url"]
                )
                assert not await call(
                    store, "get_active_git_repository_binding", BIND["normalized_repo"]
                )
                with pytest.raises(HTTPException):
                    await call(store, "upsert_git_repository_binding", OWNER, **BIND)
            await call(store, "apply_github_app_installation_repo_delta", "10", [REPO], [])
            restored = await call(store, "upsert_git_repository_binding", OWNER, **BIND)
            assert restored["binding_generation"] > binding["binding_generation"]
            await call(
                store,
                "replace_github_app_installation_repos",
                "10",
                [{**REPO, "repo_external_id": "303"}],
            )
            assert not await call(
                store, "get_active_git_repository_binding", BIND["normalized_repo"]
            )
            replacement = await call(
                store, "find_active_github_app_repo_for_user", OWNER, REPO["repo_url"]
            )
            assert replacement["repo_external_id"] == "303"

    asyncio.run(scenario())


@pytest.mark.unit
def test_local_failed_write_rolls_back_and_restart_retains_grants(tmp_path: Path) -> None:
    path = tmp_path / "store.json"
    store = LocalFileMarketStore(path, seed={"users": [{"id": OWNER}]})
    store.connect()
    row = store.upsert_github_app_installation(INSTALL, repos=[REPO])
    binding = store.upsert_git_repository_binding(OWNER, **BIND)
    assert store.record_github_app_webhook_delivery("state:nonce")

    def fail() -> None:
        raise OSError("disk is full")

    with patch.object(store, "_save_locked", new=fail):
        with pytest.raises(OSError, match="disk is full"):
            store.revoke_github_app_installation("10")
    restarted = LocalFileMarketStore(path)
    restarted.connect()
    for current in (store, restarted):
        assert current.get_github_app_installation("10") == row
        assert current.get_active_git_repository_binding(REPO["normalized_repo"]) == binding
        assert current.find_active_github_app_repo_for_user(OWNER, REPO["repo_url"])
        assert not current.record_github_app_webhook_delivery("state:nonce")


@pytest.mark.integration
def test_postgres_oauth_binding_defaults_and_installation_user_deletion_guard() -> None:
    async def scenario() -> None:
        async with isolated_database() as url:
            conn = await asyncpg.connect(url)
            try:
                await conn.execute(
                    """
                    INSERT INTO market_users (
                        id, github_id, github_login, github_name, role
                    )
                    VALUES
                        ('owner-1', '100', 'alice', 'Alice', 'user'),
                        ('reviewer-1', '200', 'reviewer', 'Reviewer', 'admin')
                    """
                )
                await conn.execute(
                    """
                    INSERT INTO market_git_repository_bindings (
                        id, user_id, normalized_repo, repo_url, provider
                    )
                    VALUES (
                        'legacy', 'owner-1', 'https://github.com/demo/one',
                        'https://github.com/Demo/One', 'github'
                    )
                    """
                )
                binding_row = await conn.fetchrow(
                    """
                    SELECT verification_method, installation_id
                    FROM market_git_repository_bindings
                    WHERE id = 'legacy'
                    """
                )
                assert binding_row is not None
                assert tuple(binding_row) == ("oauth", "")
                await conn.execute(
                    """
                    INSERT INTO market_github_app_installations (
                        installation_id, linked_user_id, account_id, account_login,
                        account_type, repository_selection, status
                    )
                    VALUES ('10', 'reviewer-1', '22', 'Demo', 'Organization', 'selected', 'deleted')
                    """
                )
                with pytest.raises(asyncpg.ForeignKeyViolationError) as exc:
                    async with conn.transaction():
                        await conn.execute("DELETE FROM market_users WHERE id = 'reviewer-1'")
                assert "market_github_app_installations" in str(exc.value)
            finally:
                await conn.close()

    asyncio.run(scenario())
