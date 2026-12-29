from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager

import pytest

from app.schema_migrations import (
    SchemaMigrationError,
    SqlMigration,
    apply_schema_migrations,
)
from app.store import PgRedisMarketStore, SCHEMA_COMPATIBILITY_SQL, SCHEMA_SQL

pytestmark = pytest.mark.unit


class FakeTransaction(AbstractAsyncContextManager[None]):
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: object) -> None:
        return None


class FakeConnection:
    def __init__(self) -> None:
        self.applied: dict[str, str] = {}
        self.executed: list[tuple[str, tuple[object, ...]]] = []

    async def __aenter__(self) -> FakeConnection:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def execute(self, sql: str, *args: object) -> str:
        normalized = " ".join(sql.split())
        self.executed.append((normalized, args))
        if normalized.startswith("INSERT INTO market_schema_migrations"):
            self.applied[str(args[0])] = str(args[1])
        return "OK"

    async def fetch(self, _: str) -> list[dict[str, str]]:
        return [
            {"version": version, "checksum": checksum}
            for version, checksum in sorted(self.applied.items())
        ]

    def transaction(self) -> FakeTransaction:
        return FakeTransaction()


class LegacyNotificationConnection(FakeConnection):
    def __init__(self) -> None:
        super().__init__()
        self.has_notification_dedupe_key = False

    async def execute(self, sql: str, *args: object) -> str:
        normalized = " ".join(sql.split())
        if normalized == " ".join(SCHEMA_COMPATIBILITY_SQL.split()):
            self.has_notification_dedupe_key = True
        if "market_notifications_dedupe_idx" in normalized:
            assert self.has_notification_dedupe_key
        return await super().execute(sql, *args)

    async def fetchval(self, *_: object) -> str:
        return "done"


class FakePool:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection

    def acquire(self) -> FakeConnection:
        return self.connection


def migration(version: str, sql: str) -> SqlMigration:
    return SqlMigration(version=version, checksum=f"sha-{version}", sql=sql)


def test_schema_migrations_apply_in_version_order_and_are_idempotent() -> None:
    connection = FakeConnection()
    migrations = [
        migration("20260710_002_second", "SELECT 'second'"),
        migration("20260710_001_first", "SELECT 'first'"),
    ]

    first = asyncio.run(apply_schema_migrations(connection, migrations))
    second = asyncio.run(apply_schema_migrations(connection, migrations))

    assert first == ["20260710_001_first", "20260710_002_second"]
    assert second == []
    assert connection.applied == {
        "20260710_001_first": "sha-20260710_001_first",
        "20260710_002_second": "sha-20260710_002_second",
    }
    migration_sql = [sql for sql, _ in connection.executed if sql.startswith("SELECT '")]
    assert migration_sql == ["SELECT 'first'", "SELECT 'second'"]


def test_store_bootstrap_adds_legacy_notification_column_before_schema_indexes() -> None:
    connection = LegacyNotificationConnection()
    store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
    store.pool = FakePool(connection)  # type: ignore[assignment]

    asyncio.run(store._ensure_schema())

    assert connection.has_notification_dedupe_key is True
    assert connection.executed[0][0] == " ".join(SCHEMA_COMPATIBILITY_SQL.split())
    assert connection.executed[1][0] == " ".join(SCHEMA_SQL.split())


def test_schema_migrations_reject_changed_checksum() -> None:
    connection = FakeConnection()
    connection.applied["20260710_001_first"] = "old-checksum"

    with pytest.raises(SchemaMigrationError, match="checksum mismatch"):
        asyncio.run(
            apply_schema_migrations(
                connection,
                [migration("20260710_001_first", "SELECT 'changed'")],
            )
        )

    assert any(sql.startswith("SELECT pg_advisory_unlock") for sql, _ in connection.executed)


def test_schema_migrations_reject_duplicate_versions() -> None:
    with pytest.raises(SchemaMigrationError, match="Duplicate schema migration versions"):
        asyncio.run(
            apply_schema_migrations(
                FakeConnection(),
                [
                    migration("20260710_001_same", "SELECT 1"),
                    migration("20260710_001_same", "SELECT 2"),
                ],
            )
        )
