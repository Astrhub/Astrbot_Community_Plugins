"""PostgreSQL transactions for GitHub App installations and repository grants."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from .github_app_store import (
    ExpectedUpdatedAt,
    Record,
    check_binding,
    claim_matches,
    conflict,
    installation_record,
    repo_key,
    repository_records,
    required_id,
    snapshot_matches,
    timestamp,
)


ACTIVE_REPOS = """
    SELECT r.*, i.linked_user_id, i.account_id, i.account_type, i.account_login, i.status
    FROM market_github_app_installations i
    JOIN market_github_app_installation_repos r USING (installation_id)
    WHERE i.status = 'active' AND i.account_id = r.owner_id
      AND r.active AND NOT (r.is_private OR r.is_archived OR r.disabled)
"""
LIST_REPOS = """
    SELECT * FROM market_github_app_installation_repos
    WHERE installation_id = $1 AND active ORDER BY normalized_repo
"""
ConnectionLike = asyncpg.Connection | PoolConnectionProxy


def unpack(row: asyncpg.Record | None) -> Record | None:
    if row is None:
        return None
    result = dict(row)
    for field, value in result.items():
        if isinstance(value, datetime):
            result[field] = value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return result


def _unpack_rows(rows: Iterable[asyncpg.Record]) -> list[Record]:
    records: list[Record] = []
    for row in rows:
        record = unpack(row)
        if record is not None:
            records.append(record)
    return records


def _timestamp_text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("Expected timestamp as a string")
    return value


def _optional_timestamp_text(value: object) -> str | None:
    if value is None:
        return None
    return _timestamp_text(value)


def _unique_violation_constraint_name(exc: asyncpg.UniqueViolationError) -> str:
    return str(getattr(exc, "constraint_name", ""))


class PostgresGithubAppStore:
    if TYPE_CHECKING:

        def _pool(self) -> asyncpg.Pool:
            raise NotImplementedError

    async def _check_pg_retained_installations(
        self, connection: ConnectionLike, user_id: str
    ) -> None:
        if await connection.fetchval(
            "SELECT true FROM market_github_app_installations WHERE linked_user_id=$1 LIMIT 1",
            user_id,
        ):
            raise conflict(
                "github_app_installation_retained", "不能删除留有 GitHub App 安装记录的账号"
            )

    @asynccontextmanager
    async def _installation_transaction(
        self, installation_id: str
    ) -> AsyncIterator[tuple[ConnectionLike, Record | None]]:
        async with self._pool().acquire() as connection, connection.transaction():
            # The advisory lock also serializes first claims before an installation row exists.
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"github_app_installation:{installation_id}",
            )
            row = await connection.fetchrow(
                "SELECT * FROM market_github_app_installations WHERE installation_id=$1 FOR UPDATE",
                installation_id,
            )
            yield connection, unpack(row)

    async def _pg_save_installation(
        self,
        connection: ConnectionLike,
        installation: Record,
        repos: dict[str, Record] | None,
        removed: list[str] | None = None,
    ) -> Record:
        iid = installation["installation_id"]
        now = datetime.fromisoformat(_timestamp_text(installation["updated_at"]))
        if installation["status"] != "active":
            repos, removed = {}, None
        elif repos is not None:
            installation["synced_at"] = installation["updated_at"]
        await connection.execute(
            """
            INSERT INTO market_github_app_installations
            SELECT * FROM jsonb_populate_record(NULL::market_github_app_installations, $1::jsonb)
            ON CONFLICT (installation_id) DO UPDATE SET
                app_id=excluded.app_id, account_id=excluded.account_id,
                account_login=excluded.account_login, account_type=excluded.account_type,
                linked_user_id=excluded.linked_user_id, installed_by_github_id=excluded.installed_by_github_id,
                installed_by_github_login=excluded.installed_by_github_login,
                synced_at=excluded.synced_at, revoked_at=excluded.revoked_at,
                repository_selection=excluded.repository_selection, permissions=excluded.permissions,
                status=excluded.status, revoke_reason=excluded.revoke_reason, updated_at=excluded.updated_at
        """,
            installation,
        )
        if repos is not None:
            ids = None if removed is None else list(set(removed) | repos.keys())
            await connection.execute(
                """
                UPDATE market_github_app_installation_repos SET active=false, updated_at=$3
                WHERE installation_id=$1 AND active AND ($2::text[] IS NULL OR repo_external_id=ANY($2))
            """,
                iid,
                ids,
                now,
            )
            if repos:
                rows = [
                    {**repo, "updated_at": installation["updated_at"]} for repo in repos.values()
                ]
                await connection.execute(
                    """
                    INSERT INTO market_github_app_installation_repos SELECT * FROM
                    jsonb_populate_recordset(NULL::market_github_app_installation_repos, $1::jsonb)
                    ON CONFLICT (installation_id, repo_external_id) DO UPDATE SET
                        normalized_repo=excluded.normalized_repo, repo_url=excluded.repo_url,
                        full_name=excluded.full_name, owner_id=excluded.owner_id, owner_login=excluded.owner_login,
                        is_private=excluded.is_private, is_archived=excluded.is_archived,
                        disabled=excluded.disabled, description=excluded.description, fork=excluded.fork,
                        active=excluded.active, updated_at=excluded.updated_at
                """,
                    rows,
                )
        await connection.execute(
            f"""
            UPDATE market_git_repository_bindings b
            SET revoked_at=$2, updated_at=$2, revoke_reason=$3
            WHERE b.installation_id=$1 AND b.revoked_at IS NULL AND NOT EXISTS (
                {ACTIVE_REPOS} AND i.installation_id=b.installation_id AND i.linked_user_id=b.user_id
                  AND r.normalized_repo=b.normalized_repo AND r.repo_external_id=b.repo_external_id
                  AND r.owner_id=b.owner_id
            )
        """,
            iid,
            now,
            installation["revoke_reason"] or "github_app_repository_removed",
        )
        return installation

    async def upsert_github_app_installation(
        self,
        record: Record,
        *,
        repos: list[Record] | None = None,
        expected_updated_at: ExpectedUpdatedAt = ...,
    ) -> Record | None:
        iid = required_id(record["installation_id"])
        async with self._installation_transaction(iid) as (connection, current):
            if not claim_matches(record, current, expected_updated_at):
                return None
            return await self._pg_save_installation(
                connection,
                installation_record(record, current),
                repository_records(iid, repos) if repos is not None else None,
            )

    async def update_github_app_installation_snapshot(
        self, record: Record, repos: list[Record], *, expected_updated_at: str
    ) -> Record | None:
        iid = required_id(record["installation_id"])
        async with self._installation_transaction(iid) as (connection, current):
            if not snapshot_matches(current, record, expected_updated_at):
                return None
            return await self._pg_save_installation(
                connection, installation_record(record, current), repository_records(iid, repos)
            )

    async def get_github_app_installation(self, installation_id: str) -> Record | None:
        return unpack(
            await self._pool().fetchrow(
                "SELECT * FROM market_github_app_installations WHERE installation_id=$1",
                str(installation_id),
            )
        )

    async def list_user_github_app_installations(self, user_id: str) -> list[Record]:
        rows = await self._pool().fetch(
            "SELECT * FROM market_github_app_installations WHERE linked_user_id=$1 ORDER BY installation_id",
            user_id,
        )
        return _unpack_rows(rows)

    async def revoke_github_app_installation(
        self,
        installation_id: str,
        *,
        status: str = "revoked",
        reason: str = "",
        linked_user_id: str | None = None,
    ) -> Record | None:
        if status not in {"suspended", "revoked", "deleted"}:
            raise ValueError("Invalid GitHub App revocation status")
        async with self._installation_transaction(str(installation_id)) as (connection, current):
            if not current or (
                linked_user_id is not None and current["linked_user_id"] != linked_user_id
            ):
                return None
            if current["status"] == "deleted" or (
                current["status"] == "revoked" and status != "deleted"
            ):
                return current
            now = timestamp(_optional_timestamp_text(current["updated_at"]))
            return await self._pg_save_installation(
                connection,
                {
                    **current,
                    "status": status,
                    "revoke_reason": reason,
                    "revoked_at": now,
                    "updated_at": now,
                },
                {},
            )

    async def _pg_change_repos(
        self, installation_id: str, added: list[Record], removed: list[str] | None
    ) -> list[Record]:
        iid = str(installation_id)
        async with self._installation_transaction(iid) as (connection, current):
            if not current or current["status"] != "active":
                return []
            try:
                await self._pg_save_installation(
                    connection,
                    {
                        **current,
                        "updated_at": timestamp(_optional_timestamp_text(current["updated_at"])),
                    },
                    repository_records(iid, added),
                    removed,
                )
            except asyncpg.UniqueViolationError as exc:
                if (
                    _unique_violation_constraint_name(exc)
                    != "market_github_app_installation_repos_active_repo_idx"
                ):
                    raise
                raise ValueError("Duplicate active repository in GitHub App snapshot") from exc
            return _unpack_rows(await connection.fetch(LIST_REPOS, iid))

    async def replace_github_app_installation_repos(
        self, installation_id: str, repos: list[Record]
    ) -> list[Record]:
        return await self._pg_change_repos(installation_id, repos, None)

    async def apply_github_app_installation_repo_delta(
        self, installation_id: str, added: list[Record], removed: list[str]
    ) -> list[Record]:
        return await self._pg_change_repos(installation_id, added, removed)

    async def list_github_app_installation_repos(self, installation_id: str) -> list[Record]:
        return _unpack_rows(await self._pool().fetch(LIST_REPOS, str(installation_id)))

    async def list_user_github_app_repos(self, user_id: str) -> list[Record]:
        rows = await self._pool().fetch(
            ACTIVE_REPOS + " AND i.linked_user_id=$1 ORDER BY r.normalized_repo, i.installation_id",
            user_id,
        )
        return _unpack_rows(rows)

    async def find_active_github_app_repo_for_user(
        self, user_id: str, normalized_repo: str
    ) -> Record | None:
        return unpack(
            await self._pool().fetchrow(
                ACTIVE_REPOS
                + " AND i.linked_user_id=$1 AND lower(r.normalized_repo)=$2 ORDER BY i.installation_id LIMIT 1",
                user_id,
                repo_key(normalized_repo),
            )
        )

    async def find_active_github_app_installation_for_repo(
        self, normalized_repo: str
    ) -> Record | None:
        return unpack(
            await self._pool().fetchrow(
                ACTIVE_REPOS
                + " AND lower(r.normalized_repo)=$1 ORDER BY i.installation_id LIMIT 1",
                repo_key(normalized_repo),
            )
        )

    async def _check_app_binding(
        self,
        connection: ConnectionLike,
        iid: str,
        user_id: str,
        key: str,
        external_id: str,
        owner_id: str,
    ) -> None:
        # Lock first, then read the grants in a fresh READ COMMITTED statement after any wait.
        present = await connection.fetchval(
            "SELECT true FROM market_github_app_installations WHERE installation_id=$1 FOR UPDATE",
            iid,
        )
        if not present:
            check_binding(None, external_id, owner_id)
        repo = await connection.fetchrow(
            ACTIVE_REPOS
            + " AND i.installation_id=$1 AND i.linked_user_id=$2 AND lower(r.normalized_repo)=$3",
            iid,
            user_id,
            key,
        )
        check_binding(repo, external_id, owner_id)

    async def revoke_git_repository_bindings_for_installation(
        self, installation_id: str, *, normalized_repos: list[str] | None = None, reason: str = ""
    ) -> int:
        iid = required_id(installation_id)
        names = None if normalized_repos is None else [repo_key(url) for url in normalized_repos]
        async with self._installation_transaction(iid) as (connection, _):
            result = await connection.execute(
                """
                UPDATE market_git_repository_bindings
                   SET revoked_at=now(),updated_at=now(),revoke_reason=$3
                 WHERE installation_id=$1 AND verification_method='github_app' AND revoked_at IS NULL
                   AND ($2::text[] IS NULL OR normalized_repo = ANY($2))
            """,
                iid,
                names,
                reason,
            )
        return int(result.split()[-1])

    async def record_github_app_webhook_delivery(
        self, delivery_id: str, ttl_seconds: int = 86400
    ) -> bool:
        key = required_id(delivery_id)
        if ttl_seconds <= 0:
            raise ValueError("GitHub App delivery TTL must be positive")
        async with self._pool().acquire() as connection, connection.transaction():
            await connection.execute(
                "DELETE FROM market_github_app_webhook_deliveries WHERE expires_at <= now()"
            )
            return bool(
                await connection.fetchval(
                    """
                INSERT INTO market_github_app_webhook_deliveries (delivery_id,expires_at)
                VALUES ($1,now()+$2::interval) ON CONFLICT DO NOTHING RETURNING true
            """,
                    key,
                    timedelta(seconds=ttl_seconds),
                )
            )

    async def forget_github_app_webhook_delivery(self, delivery_id: str) -> bool:
        return bool(
            await self._pool().fetchval(
                "DELETE FROM market_github_app_webhook_deliveries WHERE delivery_id=$1 RETURNING true",
                required_id(delivery_id),
            )
        )
