"""Provision disposable databases inside scripts/market_sandbox.py --services."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Protocol, cast

from redis import Redis

from app.store import PgRedisMarketStore


# asyncpg ships without type stubs; only the provisioning connection needs this interface.
class _Connection(Protocol):
    async def execute(self, query: str) -> str: ...
    async def fetchval(self, query: str, *args: object) -> object: ...
    async def close(self) -> None: ...


class _Postgres(Protocol):
    async def connect(self, dsn: str, *, timeout: float) -> _Connection: ...


class _RedisStatus(Protocol):
    def info(self, section: str) -> dict[str, object]: ...
    def client_info(self) -> dict[str, object]: ...
    def config_get(self, pattern: str) -> dict[str, str]: ...


_pg = cast(_Postgres, import_module("asyncpg"))
_WORKER_PASSWORDS = "_MARKET_TEST_WORKER_PASSWORDS"


@dataclass(frozen=True, repr=False)
class _Sandbox:
    run_id: str
    admin_password: str
    pg_port: int
    redis_port: int

    @property
    def template(self) -> str:
        return f"mt_{self.run_id}_template"

    def pg_url(self, user: str, password: str, database: str) -> str:
        return f"postgresql://{user}:{password}@127.0.0.1:{self.pg_port}/{database}"

    def redis_url(self, db: int) -> str:
        return f"redis://127.0.0.1:{self.redis_port}/{db}"


@dataclass(frozen=True, repr=False)
class _Worker:
    sandbox: _Sandbox
    index: int
    password: str

    @property
    def name(self) -> str:
        return f"mt_{self.sandbox.run_id}_gw{self.index}"

    def url(self, database: str) -> str:
        return self.sandbox.pg_url(self.name, self.password, database)


_worker: _Worker | None = None


def _check_executor(run_id: str) -> None:
    if (
        not re.fullmatch(r"[0-9a-f]{32}", run_id)
        or os.environ.get("MARKET_TEST_RUN_ID") != run_id
        or os.environ.get("ASTRBOT_TEST_REQUIRE_SERVICES") != "1"
        or socket.if_nameindex() != [(1, "lo")]
        or not any(
            line.startswith("0::/") and line.endswith(f"/market-{run_id}.scope")
            for line in Path("/proc/self/cgroup").read_text().splitlines()
        )
    ):
        raise RuntimeError("Test services require the current market sandbox scope")


def _sandbox() -> _Sandbox:
    run_id = os.environ.get("MARKET_TEST_RUN_ID", "")
    _check_executor(run_id)
    pg = re.fullmatch(
        r"postgresql://postgres:([a-f0-9]{48})@127[.]0[.]0[.]1:(1[0-9]{4})/postgres",
        os.environ.get("ASTRBOT_TEST_DATABASE_URL", ""),
    )
    redis = re.fullmatch(
        r"redis://127[.]0[.]0[.]1:(2[0-9]{4})/15", os.environ.get("ASTRBOT_TEST_REDIS_URL", "")
    )
    if not pg or not redis:
        raise RuntimeError("Invalid sandbox service endpoints")
    return _Sandbox(run_id, pg[1], int(pg[2]), int(redis[1]))


def _check_redis(sandbox: _Sandbox, db: int, worker_count: int) -> None:
    with closing(
        Redis(
            host="127.0.0.1",
            port=sandbox.redis_port,
            db=db,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )
    ) as client:
        status = cast(_RedisStatus, client)
        server = status.info("server")
        if (
            not str(server["redis_version"]).startswith("8.")
            or server["tcp_port"] != sandbox.redis_port
            or status.client_info()["db"] != db
            or not 1 <= worker_count < int(status.config_get("databases")["databases"])
        ):
            raise RuntimeError("Invalid sandbox Redis instance or worker database allocation")


@asynccontextmanager
async def _admin(
    sandbox: _Sandbox, database: str = "postgres"
) -> AsyncGenerator[_Connection, None]:
    _check_executor(sandbox.run_id)
    url = sandbox.pg_url("postgres", sandbox.admin_password, database)
    connection = await _pg.connect(url, timeout=5)
    try:
        valid = await connection.fetchval(
            """
            SELECT current_database() = $1 AND current_schema() = 'public'
               AND current_user = 'postgres' AND inet_server_addr() = '127.0.0.1'::inet
               AND inet_server_port() = $2
               AND current_setting('server_version_num')::int / 10000 = 16
            """,
            database,
            sandbox.pg_port,
        )
        if valid is not True:
            raise RuntimeError("Invalid sandbox PostgreSQL instance or database")
        yield connection
    finally:
        await connection.close()


async def _grant_access(admin: _Connection, database: str, role: str) -> None:
    # Keep database ownership with postgres, even for tests that create their own schemas.
    await admin.execute(f"REVOKE CONNECT ON DATABASE {database} FROM PUBLIC")
    await admin.execute(f"GRANT CONNECT, CREATE ON DATABASE {database} TO {role}")


async def _prepare(sandbox: _Sandbox, passwords: list[str]) -> None:
    template = sandbox.template
    schema_role = f"mt_{sandbox.run_id}_schema"
    password = secrets.token_hex(24)
    async with _admin(sandbox) as admin:
        capacity = await admin.fetchval(
            "SELECT current_setting('max_connections')::int "
            "- current_setting('superuser_reserved_connections')::int"
        )
        # Reserve one full store pool and one provisioning connection per worker.
        if not isinstance(capacity, int) or len(passwords) * 11 > capacity:
            raise RuntimeError("Worker count exceeds the PostgreSQL connection budget")
        await admin.execute(f"CREATE ROLE {schema_role} LOGIN PASSWORD '{password}'")
        await admin.execute(f"CREATE DATABASE {template} TEMPLATE template0")
        async with _admin(sandbox, template) as setup:
            await setup.execute(f"GRANT CREATE ON SCHEMA public TO {schema_role}")

        store = PgRedisMarketStore(
            sandbox.pg_url(schema_role, password, template),
            sandbox.redis_url(15),
            session_ttl_seconds=60,
        )
        try:
            # connect runs the production _ensure_schema with the store's connection codecs.
            await store.connect()
        finally:
            await store.close()
        await admin.execute(f"ALTER DATABASE {template} ALLOW_CONNECTIONS false")
        await admin.execute(f"ALTER ROLE {schema_role} NOLOGIN")

        for index, secret in enumerate(passwords):
            worker = _Worker(sandbox, index, secret)
            await admin.execute(
                f"CREATE ROLE {worker.name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                f"PASSWORD '{secret}' IN ROLE {schema_role}"
            )
            await admin.execute(f"CREATE DATABASE {worker.name} TEMPLATE {template}")
            await _grant_access(admin, worker.name, worker.name)


def prepare_services(worker_count: int) -> None:
    """Run once on the controller before spawning local xdist workers."""
    sandbox = _sandbox()
    if "PYTEST_XDIST_WORKER" in os.environ or _WORKER_PASSWORDS in os.environ:
        raise RuntimeError("Only the controller may prepare test services, once per run")
    budget = int(os.environ["PYTEST_XDIST_AUTO_NUM_WORKERS"])
    if type(worker_count) is not int or not 1 <= worker_count <= budget:
        raise ValueError("Worker count exceeds the sandbox worker budget")
    _check_redis(sandbox, 15, worker_count)
    passwords = [secrets.token_hex(24) for _ in range(worker_count)]
    asyncio.run(_prepare(sandbox, passwords))
    os.environ[_WORKER_PASSWORDS] = ":".join(passwords)


async def _check_worker(worker: _Worker) -> None:
    connection = await _pg.connect(worker.url(worker.name), timeout=5)
    try:
        valid = await connection.fetchval(
            """
            SELECT current_database() = $1 AND current_user = $1 AND current_schema() = 'public'
               AND NOT (rolsuper OR rolcreatedb OR rolcreaterole)
               AND to_regclass('public.market_schema_migrations') IS NOT NULL
              FROM pg_roles WHERE rolname = current_user
            """,
            worker.name,
        )
        if valid is not True:
            raise RuntimeError("Invalid worker database, schema or login privileges")
    finally:
        await connection.close()


def select_worker(worker_id: str) -> None:
    """Replace the bootstrap URLs before importing tests, including in serial mode."""
    global _worker
    sandbox = _sandbox()
    match = re.fullmatch(r"gw(0|[1-9][0-9]*)", "gw0" if worker_id == "master" else worker_id)
    passwords = os.environ.get(_WORKER_PASSWORDS, "").split(":")
    if (
        not match
        or int(match[1]) >= len(passwords)
        or os.environ.get("PYTEST_XDIST_WORKER", worker_id) != worker_id
    ):
        raise ValueError(f"Unknown test worker: {worker_id}")
    index = int(match[1])
    if not re.fullmatch(r"[a-f0-9]{48}", passwords[index]):
        raise RuntimeError("Test services were not prepared by the controller")
    _check_redis(sandbox, index + 1, len(passwords))
    worker = _Worker(sandbox, index, passwords[index])
    asyncio.run(_check_worker(worker))
    del os.environ[_WORKER_PASSWORDS]
    os.environ["ASTRBOT_TEST_DATABASE_URL"] = worker.url(worker.name)
    os.environ["ASTRBOT_TEST_REDIS_URL"] = sandbox.redis_url(index + 1)
    _worker = worker


def _selected() -> _Worker:
    if _worker is None:
        raise RuntimeError("No integration test worker selected")
    _check_executor(_worker.sandbox.run_id)
    return _worker


def database_url() -> str:
    worker = _selected()
    return worker.url(worker.name)


def redis_url() -> str:
    worker = _selected()
    return worker.sandbox.redis_url(worker.index + 1)


async def _owned_database_oid(admin: _Connection, database: str) -> int:
    oid = await admin.fetchval(
        "SELECT oid FROM pg_database WHERE datname = $1 AND datdba = current_user::regrole",
        database,
    )
    if not isinstance(oid, int):
        raise RuntimeError(f"Database ownership mismatch: {database}")
    return oid


@asynccontextmanager
async def isolated_database() -> AsyncGenerator[str, None]:
    """Yield a fresh migrated database for all connections of one test."""
    worker = _selected()
    sandbox = worker.sandbox
    database = f"{worker.name}_{secrets.token_hex(8)}"
    async with _admin(sandbox) as admin:
        await _owned_database_oid(admin, sandbox.template)
        await admin.execute(f"CREATE DATABASE {database} TEMPLATE {sandbox.template}")
        oid = await _owned_database_oid(admin, database)
        try:
            await _grant_access(admin, database, worker.name)
            yield worker.url(database)
        finally:
            _check_executor(sandbox.run_id)
            if await _owned_database_oid(admin, database) != oid:
                raise RuntimeError(f"Refusing to drop a replaced database: {database}")
            await admin.execute(f"DROP DATABASE {database} WITH (FORCE)")
