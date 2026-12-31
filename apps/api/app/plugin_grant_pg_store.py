"""PostgreSQL transactions for plugin management delegation grants."""

from __future__ import annotations

from datetime import UTC, datetime
from collections.abc import Mapping
from typing import TYPE_CHECKING

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from .github_app_pg_store import unpack
from .plugin_grant_store import (
    DEFAULT_GRANT_TTL,
    LIVE_GRANT_STATUSES,
    Record,
    grant_covers_plugin,
    grant_error,
    new_grant_id,
    parse_grant_time,
    plugin_grant_summary,
    user_summary,
    validate_grant_scope,
)

GRANT_SELECT = """
    SELECT g.*,
           ou.public_username AS owner_public_username,
           ou.github_login AS owner_github_login,
           ou.internal_username AS owner_internal_username,
           ou.github_name AS owner_github_name,
           ou.uploaded_avatar_url AS owner_uploaded_avatar_url,
           ou.avatar_url AS owner_avatar_url,
           gu.public_username AS grantee_public_username,
           gu.github_login AS grantee_github_login,
           gu.internal_username AS grantee_internal_username,
           gu.github_name AS grantee_github_name,
           gu.uploaded_avatar_url AS grantee_uploaded_avatar_url,
           gu.avatar_url AS grantee_avatar_url
      FROM plugin_management_grants g
      JOIN market_users ou ON ou.id = g.owner_user_id
      JOIN market_users gu ON gu.id = g.grantee_user_id
"""


ConnectionLike = asyncpg.Connection | PoolConnectionProxy
QuerySource = ConnectionLike | asyncpg.Pool


def _optional_record(row: asyncpg.Record | None) -> Record | None:
    record = unpack(row)
    if record is None:
        return None
    return {str(key): value for key, value in record.items()}


def _required_record(row: asyncpg.Record | None) -> Record:
    record = _optional_record(row)
    if record is None:
        raise RuntimeError("Expected a PostgreSQL record")
    return record


def _record_value(record: Mapping[str, object] | asyncpg.Record, key: str) -> object | None:
    return record[key]


def _record_optional_text(record: Mapping[str, object] | asyncpg.Record, key: str) -> str | None:
    value = _record_value(record, key)
    return None if value is None else str(value)


def _record_text(record: Mapping[str, object] | asyncpg.Record, key: str) -> str:
    return _record_optional_text(record, key) or ""


def _unique_violation_constraint_name(exc: asyncpg.UniqueViolationError) -> str:
    return str(getattr(exc, "constraint_name", ""))


def _grant_user_summary(row: Mapping[str, object], prefix: str) -> dict[str, str]:
    return user_summary(
        {
            "public_username": row.get(f"{prefix}_public_username"),
            "github_login": row.get(f"{prefix}_github_login"),
            "internal_username": row.get(f"{prefix}_internal_username"),
            "github_name": row.get(f"{prefix}_github_name"),
            "uploaded_avatar_url": row.get(f"{prefix}_uploaded_avatar_url"),
            "avatar_url": row.get(f"{prefix}_avatar_url"),
        }
    )


def _pending_expired(grant: Record) -> bool:
    expires_at = parse_grant_time(grant.get("expires_at"))
    return grant.get("status") == "pending" and (
        expires_at is None or expires_at <= datetime.now(UTC)
    )


class PostgresPluginGrantStore:
    if TYPE_CHECKING:

        def _pool(self) -> asyncpg.Pool:
            raise NotImplementedError

        def _plugin_from_record(self, row: asyncpg.Record) -> Record:
            raise NotImplementedError

        async def get_plugin(self, plugin_id: str) -> Record | None:
            raise NotImplementedError

    async def _pg_grant_expire_pending(
        self,
        connection: ConnectionLike,
        *,
        user_id: str | None = None,
        grant_id: str | None = None,
        owner_user_id: str | None = None,
        grantee_user_id: str | None = None,
    ) -> None:
        await connection.execute(
            """
            UPDATE plugin_management_grants
               SET status='expired', ended_at=now(), updated_at=now()
             WHERE status='pending' AND expires_at <= now()
               AND ($1::text IS NULL OR owner_user_id=$1 OR grantee_user_id=$1)
               AND ($2::text IS NULL OR id=$2)
               AND ($3::text IS NULL OR owner_user_id=$3)
               AND ($4::text IS NULL OR grantee_user_id=$4)
            """,
            user_id,
            grant_id,
            owner_user_id,
            grantee_user_id,
        )

    async def _pg_grant_require_plugins(
        self, connection: ConnectionLike, owner_user_id: str, plugin_ids: list[str]
    ) -> None:
        if not plugin_ids:
            return
        rows = await connection.fetch(
            "SELECT id FROM market_plugins WHERE owner_user_id=$1 AND id = ANY($2::text[])",
            owner_user_id,
            plugin_ids,
        )
        if {_record_text(row, "id") for row in rows} != set(plugin_ids):
            raise grant_error(
                400,
                "plugin_grant_invalid_plugins",
                "指定插件不存在或不属于当前主号",
            )

    async def _pg_grant_records(
        self, connection: QuerySource, rows: list[asyncpg.Record | None]
    ) -> list[Record]:
        records = [_required_record(row) for row in rows]
        if not records:
            return []
        grant_ids = [_record_text(record, "id") for record in records]
        link_rows = await connection.fetch(
            """
            SELECT grant_id, plugin_id FROM plugin_management_grant_plugins
             WHERE grant_id = ANY($1::text[]) ORDER BY created_at, plugin_id
            """,
            grant_ids,
        )
        plugins_by_grant: dict[str, list[str]] = {grant_id: [] for grant_id in grant_ids}
        for link in link_rows:
            plugins_by_grant[_record_text(link, "grant_id")].append(_record_text(link, "plugin_id"))
        all_plugin_ids = sorted(
            {plugin_id for ids in plugins_by_grant.values() for plugin_id in ids}
        )
        summaries: dict[str, Record] = {}
        if all_plugin_ids:
            plugin_rows = await connection.fetch(
                """SELECT id, name, display_name, status, metadata
                     FROM market_plugins WHERE id = ANY($1::text[])""",
                all_plugin_ids,
            )
            for plugin_row in plugin_rows:
                data = _required_record(plugin_row)
                metadata = data.pop("metadata", None) or {}
                data.update(metadata)
                summaries[data["id"]] = plugin_grant_summary(data)
        for record in records:
            owner = _grant_user_summary(record, "owner")
            grantee = _grant_user_summary(record, "grantee")
            for prefix in ("owner", "grantee"):
                for field in (
                    "public_username",
                    "github_login",
                    "internal_username",
                    "github_name",
                    "uploaded_avatar_url",
                    "avatar_url",
                ):
                    record.pop(f"{prefix}_{field}", None)
            plugin_ids = plugins_by_grant[record["id"]]
            record.update(
                owner_username=owner["username"],
                owner_display_name=owner["display_name"],
                owner_avatar_url=owner["avatar_url"],
                grantee_username=grantee["username"],
                grantee_display_name=grantee["display_name"],
                grantee_avatar_url=grantee["avatar_url"],
                plugin_ids=plugin_ids,
                plugins=[
                    summaries[plugin_id] for plugin_id in plugin_ids if plugin_id in summaries
                ],
            )
        return records

    async def _pg_grant_lock_pair(
        self, connection: ConnectionLike, owner_user_id: str, grantee_user_id: str
    ) -> None:
        await connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
            f"plugin_grant_pair:{owner_user_id}:{grantee_user_id}",
        )

    async def _pg_grant_replace_plugins(
        self, connection: ConnectionLike, grant_id: str, plugin_ids: list[str]
    ) -> None:
        await connection.execute(
            "DELETE FROM plugin_management_grant_plugins WHERE grant_id=$1", grant_id
        )
        if plugin_ids:
            await connection.executemany(
                "INSERT INTO plugin_management_grant_plugins (grant_id, plugin_id) VALUES ($1, $2)",
                [(grant_id, plugin_id) for plugin_id in plugin_ids],
            )

    async def create_plugin_management_grant(
        self,
        owner_user_id: str,
        grantee_user_id: str,
        scope: str,
        plugin_ids: list[str] | None,
        note: str = "",
        expires_at: str | None = None,
    ) -> Record:
        owner_id = str(owner_user_id or "").strip()
        grantee_id = str(grantee_user_id or "").strip()
        if not owner_id or not grantee_id:
            raise grant_error(400, "plugin_grant_invalid_user", "主号与协作者不能为空")
        if owner_id == grantee_id:
            raise grant_error(400, "plugin_grant_self_invite", "不能邀请自己作为协作者")
        scope, selected = validate_grant_scope(scope, plugin_ids, note)
        expiry = parse_grant_time(expires_at) or (datetime.now(UTC) + DEFAULT_GRANT_TTL)
        grant_id = new_grant_id()
        async with self._pool().acquire() as connection, connection.transaction():
            await self._pg_grant_lock_pair(connection, owner_id, grantee_id)
            users = await connection.fetch(
                "SELECT id FROM market_users WHERE id = ANY($1::text[])",
                [owner_id, grantee_id],
            )
            if {_record_text(row, "id") for row in users} != {owner_id, grantee_id}:
                raise grant_error(404, "user_not_found", "主号或协作者不存在")
            await self._pg_grant_require_plugins(connection, owner_id, selected)
            await self._pg_grant_expire_pending(
                connection, owner_user_id=owner_id, grantee_user_id=grantee_id
            )
            live = await connection.fetchval(
                """
                SELECT true FROM plugin_management_grants
                 WHERE owner_user_id=$1 AND grantee_user_id=$2 AND status = ANY($3::text[])
                 LIMIT 1
                """,
                owner_id,
                grantee_id,
                sorted(LIVE_GRANT_STATUSES),
            )
            if live:
                raise grant_error(
                    409,
                    "plugin_grant_conflict",
                    "该协作者已存在待接受或生效中的授权，请先撤销或等待处理",
                )
            try:
                row = await connection.fetchrow(
                    """
                    INSERT INTO plugin_management_grants (
                        id, owner_user_id, grantee_user_id, scope, status, note, expires_at
                    ) VALUES ($1, $2, $3, $4, 'pending', $5, $6)
                    RETURNING id
                    """,
                    grant_id,
                    owner_id,
                    grantee_id,
                    scope,
                    str(note or "").strip(),
                    expiry,
                )
            except asyncpg.UniqueViolationError as exc:
                if _unique_violation_constraint_name(exc) == "uq_plugin_management_grants_live":
                    raise grant_error(
                        409,
                        "plugin_grant_conflict",
                        "该协作者已存在待接受或生效中的授权，请先撤销或等待处理",
                    ) from exc
                raise
            grant_row = _required_record(row)
            await self._pg_grant_replace_plugins(connection, grant_id, selected)
            fetched = await connection.fetchrow(
                GRANT_SELECT + " WHERE g.id=$1", _record_text(grant_row, "id")
            )
            return (await self._pg_grant_records(connection, [fetched]))[0]

    async def get_plugin_management_grant(self, grant_id: str) -> Record | None:
        async with self._pool().acquire() as connection, connection.transaction():
            await self._pg_grant_expire_pending(connection, grant_id=str(grant_id))
            row = await connection.fetchrow(GRANT_SELECT + " WHERE g.id=$1", str(grant_id))
            if row is None:
                return None
            return (await self._pg_grant_records(connection, [row]))[0]

    async def list_plugin_management_grants(self, user_id: str) -> dict[str, list[Record]]:
        uid = str(user_id)
        async with self._pool().acquire() as connection, connection.transaction():
            await self._pg_grant_expire_pending(connection, user_id=uid)
            rows = await connection.fetch(
                GRANT_SELECT
                + " WHERE g.owner_user_id=$1 OR g.grantee_user_id=$1"
                + " ORDER BY g.updated_at DESC, g.id DESC",
                uid,
            )
            records = await self._pg_grant_records(connection, rows)
        return {
            "outgoing": [item for item in records if item["owner_user_id"] == uid],
            "incoming": [item for item in records if item["grantee_user_id"] == uid],
        }

    async def update_plugin_management_grant(
        self,
        grant_id: str,
        owner_user_id: str,
        *,
        scope: str,
        plugin_ids: list[str] | None,
    ) -> Record:
        scope, selected = validate_grant_scope(scope, plugin_ids)
        async with self._pool().acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT * FROM plugin_management_grants WHERE id=$1 FOR UPDATE", str(grant_id)
            )
            current = _optional_record(row)
            if not current:
                raise grant_error(404, "plugin_grant_not_found", "协作授权不存在")
            if _record_text(current, "owner_user_id") != str(owner_user_id):
                raise grant_error(403, "plugin_grant_forbidden", "只有主号可以修改该授权")
            await self._pg_grant_expire_pending(connection, grant_id=_record_text(current, "id"))
            if _record_text(current, "status") == "expired" or _pending_expired(current):
                raise grant_error(409, "plugin_grant_expired", "授权邀请已过期，请重新发起邀请")
            if _record_text(current, "status") not in LIVE_GRANT_STATUSES:
                raise grant_error(409, "plugin_grant_invalid_state", "当前状态的授权不可修改")
            await self._pg_grant_require_plugins(
                connection, _record_text(current, "owner_user_id"), selected
            )
            await connection.execute(
                "UPDATE plugin_management_grants SET scope=$2, updated_at=now() WHERE id=$1",
                _record_text(current, "id"),
                scope,
            )
            await self._pg_grant_replace_plugins(connection, _record_text(current, "id"), selected)
            fetched = await connection.fetchrow(
                GRANT_SELECT + " WHERE g.id=$1", _record_text(current, "id")
            )
            return (await self._pg_grant_records(connection, [fetched]))[0]

    async def _pg_grant_transition(
        self,
        grant_id: str,
        actor_user_id: str,
        *,
        actor_field: str,
        allowed_statuses: set[str],
        target_status: str,
        expired_code: bool = False,
    ) -> Record:
        async with self._pool().acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT * FROM plugin_management_grants WHERE id=$1 FOR UPDATE", str(grant_id)
            )
            current = _optional_record(row)
            if not current:
                raise grant_error(404, "plugin_grant_not_found", "协作授权不存在")
            if _record_text(current, actor_field) != str(actor_user_id):
                raise grant_error(403, "plugin_grant_forbidden", "无权操作该协作授权")
            await self._pg_grant_expire_pending(connection, grant_id=_record_text(current, "id"))
            if expired_code and (
                _record_text(current, "status") == "expired" or _pending_expired(current)
            ):
                raise grant_error(409, "plugin_grant_expired", "授权邀请已过期，请重新发起邀请")
            if _record_text(current, "status") not in allowed_statuses:
                raise grant_error(409, "plugin_grant_invalid_state", "当前授权状态不允许该操作")
            if target_status == "active":
                await connection.execute(
                    """UPDATE plugin_management_grants
                          SET status=$2, accepted_at=now(), updated_at=now() WHERE id=$1""",
                    _record_text(current, "id"),
                    target_status,
                )
            else:
                await connection.execute(
                    """UPDATE plugin_management_grants
                          SET status=$2, ended_at=now(), updated_at=now() WHERE id=$1""",
                    _record_text(current, "id"),
                    target_status,
                )
            fetched = await connection.fetchrow(
                GRANT_SELECT + " WHERE g.id=$1", _record_text(current, "id")
            )
            return (await self._pg_grant_records(connection, [fetched]))[0]

    async def accept_plugin_management_grant(self, grant_id: str, grantee_user_id: str) -> Record:
        return await self._pg_grant_transition(
            grant_id,
            grantee_user_id,
            actor_field="grantee_user_id",
            allowed_statuses={"pending"},
            target_status="active",
            expired_code=True,
        )

    async def decline_plugin_management_grant(self, grant_id: str, grantee_user_id: str) -> Record:
        return await self._pg_grant_transition(
            grant_id,
            grantee_user_id,
            actor_field="grantee_user_id",
            allowed_statuses={"pending"},
            target_status="declined",
            expired_code=True,
        )

    async def revoke_plugin_management_grant(
        self, grant_id: str, actor_user_id: str, *, allow_admin: bool = False
    ) -> Record:
        async with self._pool().acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                "SELECT * FROM plugin_management_grants WHERE id=$1 FOR UPDATE", str(grant_id)
            )
            current = _optional_record(row)
            if not current:
                raise grant_error(404, "plugin_grant_not_found", "协作授权不存在")
            if _record_text(current, "owner_user_id") != str(actor_user_id) and not allow_admin:
                raise grant_error(403, "plugin_grant_forbidden", "只有主号或管理员可以撤销该授权")
            await self._pg_grant_expire_pending(connection, grant_id=_record_text(current, "id"))
            if _pending_expired(current):
                raise grant_error(409, "plugin_grant_expired", "授权邀请已过期，无需撤销")
            if _record_text(current, "status") not in LIVE_GRANT_STATUSES:
                raise grant_error(409, "plugin_grant_invalid_state", "当前授权状态不可撤销")
            await connection.execute(
                """UPDATE plugin_management_grants
                      SET status='revoked', ended_at=now(), updated_at=now() WHERE id=$1""",
                _record_text(current, "id"),
            )
            fetched = await connection.fetchrow(
                GRANT_SELECT + " WHERE g.id=$1", _record_text(current, "id")
            )
            return (await self._pg_grant_records(connection, [fetched]))[0]

    async def leave_plugin_management_grant(self, grant_id: str, grantee_user_id: str) -> Record:
        return await self._pg_grant_transition(
            grant_id,
            grantee_user_id,
            actor_field="grantee_user_id",
            allowed_statuses={"active"},
            target_status="left",
        )

    async def _pg_grant_covering_plugins(
        self, connection: ConnectionLike, records: list[Record]
    ) -> list[Record]:
        owner_ids = sorted({_record_text(record, "owner_user_id") for record in records})
        if not owner_ids:
            return []
        rows = await connection.fetch(
            """SELECT * FROM market_plugins
                WHERE owner_user_id = ANY($1::text[]) ORDER BY updated_at DESC, id""",
            owner_ids,
        )
        plugins: list[Record] = [self._plugin_from_record(row) for row in rows]
        by_id = {plugin["id"]: plugin for plugin in plugins}
        matched: dict[str, tuple[Record, Record]] = {}
        for record in records:
            if record["owner_user_id"] == record["grantee_user_id"]:
                continue
            selected = set(record["plugin_ids"])
            for plugin in plugins:
                if plugin["owner_user_id"] != record["owner_user_id"]:
                    continue
                if record["scope"] == "selected" and plugin["id"] not in selected:
                    continue
                previous = matched.get(plugin["id"])
                if previous is None or (record["updated_at"], record["id"]) > (
                    previous[0]["updated_at"],
                    previous[0]["id"],
                ):
                    matched[plugin["id"]] = (record, plugin)
        result: list[Record] = []
        for plugin_id in sorted(matched, key=lambda pid: by_id[pid]["id"]):
            record, plugin = matched[plugin_id]
            result.append(
                {
                    **plugin,
                    "delegated_grant_id": record["id"],
                    "delegated_scope": record["scope"],
                    "delegated_owner_user_id": record["owner_user_id"],
                    "delegated_owner_username": record["owner_username"],
                    "delegated_owner_display_name": record["owner_display_name"],
                    "management_role": "collaborator",
                }
            )
        return result

    async def find_active_plugin_management_grant(
        self,
        grantee_user_id: str,
        *,
        owner_user_id: str | None = None,
        plugin_id: str | None = None,
        grant_id: str | None = None,
        require_all_future: bool = False,
    ) -> Record | None:
        uid = str(grantee_user_id or "")
        if not uid:
            return None
        rows = await self._pool().fetch(
            GRANT_SELECT
            + """ WHERE g.grantee_user_id=$1 AND g.status='active'
                  AND ($2::text IS NULL OR g.owner_user_id=$2)
                  AND ($3::text IS NULL OR g.id=$3)
                  AND ($4::text IS NULL OR g.scope='all_future' OR EXISTS (
                      SELECT 1 FROM plugin_management_grant_plugins gp
                       WHERE gp.grant_id=g.id AND gp.plugin_id=$4
                  ))
                  AND ($5::boolean IS FALSE OR g.scope='all_future')
                  AND ($4::text IS NULL OR EXISTS (
                      SELECT 1 FROM market_plugins p
                       WHERE p.id=$4 AND p.owner_user_id=g.owner_user_id
                  ))
                ORDER BY g.updated_at DESC, g.id DESC""",
            uid,
            str(owner_user_id) if owner_user_id is not None else None,
            str(grant_id) if grant_id is not None else None,
            str(plugin_id) if plugin_id else None,
            require_all_future,
        )
        records = await self._pg_grant_records(self._pool(), rows)
        for record in records:
            if plugin_id:
                plugin = await self.get_plugin(str(plugin_id))
                if not grant_covers_plugin(record, plugin, require_all_future=require_all_future):
                    continue
            return record
        return None

    async def list_delegated_plugins_for_user(self, grantee_user_id: str) -> list[Record]:
        uid = str(grantee_user_id or "")
        if not uid:
            return []
        rows = await self._pool().fetch(
            GRANT_SELECT + " WHERE g.grantee_user_id=$1 AND g.status='active'",
            uid,
        )
        async with self._pool().acquire() as connection:
            records = await self._pg_grant_records(connection, rows)
            return await self._pg_grant_covering_plugins(connection, records)

    async def has_any_active_incoming_plugin_grant(self, grantee_user_id: str) -> bool:
        uid = str(grantee_user_id or "")
        if not uid:
            return False
        return bool(
            await self._pool().fetchval(
                """SELECT true FROM plugin_management_grants
                    WHERE grantee_user_id=$1 AND status='active' LIMIT 1""",
                uid,
            )
        )
