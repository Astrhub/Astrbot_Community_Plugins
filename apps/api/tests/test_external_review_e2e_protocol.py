"""End-to-end acceptance tests (Groups 1 & 2) over TCP HTTP, Ed25519, PostgreSQL, Redis, and local storage."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import os
import secrets
import time
import uuid
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest
import redis.asyncio as redis_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI

from app import github_app as github
from app import main as app_main
from app.artifacts.external_review import ExternalReviewClient
from app.artifacts.external_review_contract import (
    CALLBACK_PATH,
    HEADER_IDEMPOTENCY_KEY,
    HEARTBEAT_PATH,
    canonical_json_bytes,
    heartbeat_idempotency_key,
)
from app.artifacts.external_review_signing import build_headers, generate_nonce
from app.artifacts.jobs import ArtifactJobRunner, worker_id
from app.artifacts.models import JobType, new_domain_id
from app.artifacts.notifications import ArtifactNotificationDispatcher
from app.artifacts.policy import review_policy_sha256
from app.artifacts.publication_authorization import PublicationAuthorizationClient
from app.artifacts.repository import PgArtifactRepository
from app.artifacts.review_source import ReviewSource
from app.artifacts.storage import create_artifact_storage
from app.auth import hash_password
from app.cdn import CdnSubscriptions, process_cdn_reviews
from app.config import Settings, load_settings
from app.main import create_app, fetch_publication_repository
from app.object_storage import StorageManager
from app.schema_migrations import apply_schema_migrations, discover_schema_migrations
from app.store import SCHEMA_SQL, PgRedisMarketStore
from external_review_peer import (
    ControllableClock,
    LiveMarketServer,
    LocalExternalReviewPeer,
    TestKeyPair,
    build_outcome_report,
    build_progress_report,
    generate_test_keypair,
)

HAS_PG_AND_REDIS = bool(
    os.getenv("ASTRBOT_TEST_DATABASE_URL", "").strip()
    and os.getenv("ASTRBOT_TEST_REDIS_URL", "").strip()
)

pytestmark = pytest.mark.skipif(
    not HAS_PG_AND_REDIS,
    reason="Set ASTRBOT_TEST_DATABASE_URL and ASTRBOT_TEST_REDIS_URL to run external review E2E tests",
)

PLUGIN_NAME = "astrbot_plugin_e2e_demo"
OWNER_LOGIN = "e2e_org"
REPO_ID = "407"
ORG_ID = "301"
INSTALLATION_ID = "901"
SECOND_PLUGIN_NAME = "astrbot_plugin_e2e_hook"
SECOND_REPO_ID = "408"
SECOND_INSTALLATION_ID = "902"
GITHUB_APP_ID = "104"
GITHUB_WEBHOOK_SECRET = "e2e-webhook-secret"


def _db_url() -> str:
    return os.environ["ASTRBOT_TEST_DATABASE_URL"]


def _redis_url() -> str:
    return os.environ["ASTRBOT_TEST_REDIS_URL"]


def _wall_ts() -> int:
    """Sample integer UTC seconds near the start of a second to avoid 1s boundary rollover."""
    if time.time() % 1.0 > 0.45:
        time.sleep(0.6)
    return int(time.time())


def _build_plugin_zip(
    *,
    name: str = PLUGIN_NAME,
    version: str = "v1.0.0",
    repo: str = f"https://github.com/{OWNER_LOGIN}/{PLUGIN_NAME}",
    main_source: str = "print('hello e2e')\n",
    extra_files: dict[str, bytes | str] | None = None,
) -> bytes:
    metadata = "\n".join(
        [
            f"name: {name}",
            "display_name: E2E Demo",
            "desc: E2E external review plugin",
            f"version: {version}",
            f"author: {OWNER_LOGIN}",
            f"repo: {repo}",
            "",
        ]
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("metadata.yaml", metadata)
        archive.writestr("main.py", main_source)
        archive.writestr("README.md", "# E2E Demo\n")
        for rel_path, content in (extra_files or {}).items():
            archive.writestr(rel_path, content)
    return buf.getvalue()


def _compatible_policy_payload() -> dict[str, Any]:
    return {
        "schema_version": "1",
        "required_stages": ["static", "diff"],
        "runtime_targets": [],
        "limits": {
            "cpu": 1,
            "memory_mb": 768,
            "pids": 128,
            "timeout_seconds": 120,
        },
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False},
        "dependency": {"enabled": False},
        "routing": {"auto_approve": False, "manual_review_at": "low"},
    }


def _retired_clamav_policy_payload() -> dict[str, Any]:
    return {
        "schema_version": "1",
        "required_stages": ["static", "diff", "clamav", "llm_package", "llm_file", "llm_summary"],
        "runtime_targets": [],
        "limits": {
            "cpu": 1,
            "memory_mb": 768,
            "pids": 128,
            "timeout_seconds": 120,
        },
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {
            "enabled": True,
            "model": "gpt-4o-mini",
            "max_tokens": 10000,
            "max_cost_microusd": 50000,
            "input_cost_microusd_per_million_tokens": 150000,
            "output_cost_microusd_per_million_tokens": 600000,
        },
        "malware": {"clamav": True},
        "dependency": {"enabled": False},
        "routing": {"auto_approve": False, "manual_review_at": "low"},
    }


class _IsolatedPgRedisStore(PgRedisMarketStore):
    """PgRedisMarketStore bound to an isolated PostgreSQL schema."""

    def __init__(
        self,
        database_url: str,
        redis_url: str,
        session_ttl_seconds: int,
        *,
        schema_name: str,
        ensure_schema_on_connect: bool = False,
    ) -> None:
        super().__init__(database_url, redis_url, session_ttl_seconds)
        self.schema_name = schema_name
        self.ensure_schema_on_connect = ensure_schema_on_connect

    async def connect(self) -> None:
        self.pool = await asyncpg.create_pool(
            self.database_url,
            min_size=1,
            max_size=8,
            init=self._init_connection,
            server_settings={"search_path": self.schema_name},
        )
        self.redis = redis_asyncio.from_url(self.redis_url, decode_responses=True)
        if self.ensure_schema_on_connect:
            await self._ensure_schema()
        await self.redis.ping()


class _FakeGithubUpstream:
    """In-process transport double for GitHub App & Codeload HTTP calls without mocking market code."""

    def __init__(self) -> None:
        self.repositories: dict[str, dict[str, Any]] = {
            f"{OWNER_LOGIN}/{PLUGIN_NAME}": {
                "id": int(REPO_ID),
                "name": PLUGIN_NAME,
                "full_name": f"{OWNER_LOGIN}/{PLUGIN_NAME}",
                "owner": {"id": int(ORG_ID), "login": OWNER_LOGIN, "type": "Organization"},
                "private": False,
                "archived": False,
                "disabled": False,
                "default_branch": "main",
            },
            f"{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}": {
                "id": int(SECOND_REPO_ID),
                "name": SECOND_PLUGIN_NAME,
                "full_name": f"{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                "owner": {"id": int(ORG_ID), "login": OWNER_LOGIN, "type": "Organization"},
                "private": False,
                "archived": False,
                "disabled": False,
                "default_branch": "main",
            },
        }
        self.installations: dict[str, str] = {
            INSTALLATION_ID: f"{OWNER_LOGIN}/{PLUGIN_NAME}",
            SECOND_INSTALLATION_ID: f"{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
        }
        self.version = "v1.0.0"
        self.commit_sha = "1" * 40
        self.archives: dict[tuple[str, str], bytes] = {}
        self._refresh_archives()

    def set_release(
        self, version: str, commit_sha: str, *, main_source: str = "VALUE = 2\n"
    ) -> None:
        self.version = version
        self.commit_sha = commit_sha
        self._refresh_archives(main_source=main_source)

    def _refresh_archives(self, *, main_source: str = "print('git e2e')\n") -> None:
        for full_name in self.repositories:
            name = full_name.split("/", 1)[1]
            self.archives[(full_name, self.commit_sha)] = _build_plugin_zip(
                name=name,
                version=self.version,
                repo=f"https://github.com/{full_name}",
                main_source=main_source,
            )

    def handle_app_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if (
            request.method == "POST"
            and path.startswith("/app/installations/")
            and path.endswith("/access_tokens")
        ):
            iid = path.split("/")[3]
            expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
            return httpx.Response(201, json={"token": f"ghs_{iid}", "expires_at": expires})
        if path.startswith("/app/installations/"):
            iid = path.split("/")[3]
            full_name = self.installations.get(iid)
            if not full_name:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                200,
                json={
                    "id": int(iid),
                    "app_id": int(GITHUB_APP_ID),
                    "account": {"id": int(ORG_ID), "login": OWNER_LOGIN, "type": "Organization"},
                    "repository_selection": "selected",
                    "permissions": {"contents": "read"},
                },
            )
        if path == "/installation/repositories":
            token = request.headers.get("authorization", "").removeprefix("Bearer ")
            iid = token.removeprefix("ghs_")
            full_name = self.installations.get(iid)
            repos = [self.repositories[full_name]] if full_name in self.repositories else []
            return httpx.Response(200, json={"repositories": repos, "total_count": len(repos)})
        if path.startswith("/repos/"):
            full_name = path.removeprefix("/repos/")
            repo = self.repositories.get(full_name)
            if repo is None:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json=repo)
        raise AssertionError(f"Unexpected GitHub App request: {request.method} {path}")

    async def handle_public_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "codeload.github.com":
            parts = path.strip("/").split("/")
            # /{owner}/{repo}/zip/{commit_sha}
            full_name = f"{parts[0]}/{parts[1]}"
            sha = parts[3]
            blob = self.archives.get((full_name, sha))
            if blob is None:
                return httpx.Response(404)
            return httpx.Response(200, content=blob)
        if request.url.host == "api.github.com" and path.startswith("/repos/"):
            trimmed = path.removeprefix("/repos/")
            for full_name, repo in self.repositories.items():
                if trimmed == full_name:
                    return httpx.Response(200, json=repo)
                if trimmed == f"{full_name}/commits/main":
                    return httpx.Response(200, json={"sha": self.commit_sha})
                if trimmed == f"{full_name}/releases/latest":
                    return httpx.Response(404)
        raise AssertionError(f"Unexpected public GitHub request: {request.url}")


@dataclass
class E2EHarness:
    schema_name: str
    admin_conn: asyncpg.Connection
    market: LiveMarketServer
    peer: LocalExternalReviewPeer
    clock: ControllableClock
    settings: Settings
    worker_store: _IsolatedPgRedisStore
    worker_storage_manager: StorageManager
    worker_repo: PgArtifactRepository
    worker_storage: Any
    worker_runner: ArtifactJobRunner
    worker_app: FastAPI
    market_keys: dict[str, TestKeyPair]
    reviewer_keys: dict[str, TestKeyPair]
    reviewer_id: str
    github_upstream: _FakeGithubUpstream
    core_admin_user: dict[str, Any]
    admin_user: dict[str, Any]
    developer_user: dict[str, Any]
    regular_user: dict[str, Any]
    cookies: dict[str, dict[str, str]]
    policy: dict[str, Any] | None = None

    def new_runner(self) -> ArtifactJobRunner:
        """Create a fresh ArtifactJobRunner simulating worker process restart."""
        dispatcher = ArtifactNotificationDispatcher(
            repository=self.worker_repo,
            store=self.worker_store,
            settings=self.settings,
            worker_id=worker_id(),
            lease_seconds=self.settings.artifacts.job_lease_seconds,
        )
        return ArtifactJobRunner(
            repository=self.worker_repo,
            storage=self.worker_storage,
            prechecker=self.worker_runner.prechecker,
            worker_id=worker_id(),
            lease_seconds=self.settings.artifacts.job_lease_seconds,
            poll_seconds=self.settings.artifacts.worker_poll_seconds,
            notification_dispatcher=dispatcher,
            advanced_review_enabled=True,
            auto_approve_enabled=self.settings.artifacts.review.auto_approve_enabled,
            publication_authorizer=PublicationAuthorizationClient(
                self.market.base_url,
                self.settings.artifact_authorization_token,
            ),
            storage_refresh=self.worker_storage_manager.refresh,
            external_review_settings=self.settings.artifacts.external_review,
            redis_client=self.worker_store.redis,
            clock=self.clock,
        )

    def update_market_signing_key(self, key_id: str) -> None:
        keypair = self.market_keys[key_id]
        ext = replace(
            self.settings.artifacts.external_review,
            signing_key_id=key_id,
            signing_private_key=keypair.private_pem,
        )
        self.settings = self.settings.with_updates(
            artifacts=replace(self.settings.artifacts, external_review=ext)
        )
        self.worker_app.state.settings = self.settings
        self.worker_app.state.artifact_runtime.update_settings(self.settings)
        new_client = ExternalReviewClient(ext, clock=self.clock)
        self.worker_runner.update_external_review_settings(ext, external_review_client=new_client)

    def set_maintenance(self, enabled: bool) -> None:
        self.settings = self.settings.with_updates(
            artifacts=replace(self.settings.artifacts, review_maintenance=enabled)
        )
        api = self.market.app.state
        api.settings = api.settings.with_updates(
            artifacts=replace(api.settings.artifacts, review_maintenance=enabled)
        )
        api.artifact_runtime.update_settings(api.settings)
        self.worker_app.state.settings = self.settings
        self.worker_app.state.artifact_runtime.update_settings(self.settings)

    async def activate_compatible_policy(
        self,
        *,
        policy_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now_dt = datetime.now(UTC)
        hb = await self.peer.send_heartbeat(
            ready=True,
            active_count=0,
            queue_length=0,
            sampled_at=now_dt,
            ruleset_updated_at=now_dt,
            timestamp_override=_wall_ts(),
        )
        assert hb.status_code == 200, hb.text
        async with httpx.AsyncClient(
            base_url=self.market.base_url,
            cookies=self.cookies["core_admin"],
            trust_env=False,
            timeout=10.0,
        ) as client:
            created = await client.post(
                "/v1/core-admin/review-policies",
                json={
                    "version": f"e2e-policy-{uuid.uuid4().hex[:8]}",
                    "policy": policy_payload or _compatible_policy_payload(),
                    "reason": "E2E external review policy",
                    "idempotency_key": f"create-{uuid.uuid4().hex}",
                },
            )
            assert created.status_code == 201, created.text
            policy_id = created.json()["policy"]["id"]
            activated = await client.post(
                f"/v1/core-admin/review-policies/{policy_id}/activate",
                json={
                    "reason": "Activate E2E policy",
                    "idempotency_key": f"activate-{uuid.uuid4().hex}",
                },
            )
            assert activated.status_code == 200, activated.text
            self.policy = activated.json()["policy"]
            return self.policy

    async def register_and_upload(
        self,
        *,
        plugin_name: str = PLUGIN_NAME,
        version: str = "v1.0.0",
        main_source: str = "print('safe')\n",
        existing_plugin_id: str | None = None,
        extra_files: dict[str, bytes | str] | None = None,
        expected_upload_status: int = 202,
    ) -> tuple[dict[str, Any], dict[str, Any], bytes]:
        repo_url = f"https://github.com/{OWNER_LOGIN}/{plugin_name}"
        zip_bytes = _build_plugin_zip(
            name=plugin_name,
            version=version,
            repo=repo_url,
            main_source=main_source,
            extra_files=extra_files,
        )
        async with httpx.AsyncClient(
            base_url=self.market.base_url,
            cookies=self.cookies["developer"],
            trust_env=False,
            timeout=10.0,
        ) as client:
            if existing_plugin_id is None:
                reg = await client.post(
                    "/v1/plugins/registrations",
                    json={
                        "name": plugin_name,
                        "display_name": "E2E Demo",
                        "desc": "E2E demo plugin",
                        "author": OWNER_LOGIN,
                        "repo": repo_url,
                        "tags": [],
                        "category": "other",
                    },
                )
                assert reg.status_code == 200, reg.text
                plugin = reg.json()["plugin"]
            else:
                plugin = await self.worker_store.get_plugin(existing_plugin_id)
                assert plugin is not None
            up = await client.post(
                f"/v1/plugins/{plugin['id']}/artifacts/upload",
                files={"file": ("plugin.zip", zip_bytes, "application/zip")},
            )
            assert up.status_code == expected_upload_status, up.text
            if expected_upload_status != 202:
                return plugin, up.json(), zip_bytes
            return plugin, up.json()["artifact"], zip_bytes

    async def run_jobs_until_idle(
        self,
        runner: ArtifactJobRunner | None = None,
        *,
        max_steps: int = 20,
    ) -> int:
        active_runner = runner or self.worker_runner
        total = 0
        for _ in range(max_steps):
            ran = await active_runner.run_once(limit=4)
            if ran == 0:
                break
            total += ran
        return total

    async def drive_to_dispatched(
        self,
        artifact_id: str,
        *,
        runner: ArtifactJobRunner | None = None,
    ) -> dict[str, Any]:
        active_runner = runner or self.worker_runner
        for _ in range(30):
            await active_runner.run_once(limit=1)
            req = await self.worker_repo.get_active_external_review_request(artifact_id)
            if req is not None and req.get("phase") == "queued":
                return req
            await asyncio.sleep(0.01)
        req = await self.worker_repo.get_active_external_review_request(artifact_id)
        assert req is not None
        return req


async def _cleanup_redis_keys(redis_client: redis_asyncio.Redis, patterns: list[str]) -> None:
    for pattern in patterns:
        cursor = 0
        while True:
            cursor, keys = await redis_client.scan(cursor=cursor, match=pattern, count=200)
            if keys:
                await redis_client.delete(*keys)
            if cursor == 0:
                break


@asynccontextmanager
async def open_e2e_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    callback_max_bytes: int = 1_048_576,
    heartbeat_max_bytes: int = 16_384,
    maintenance: bool = False,
    max_attempts: int = 2,
    capacity: int = 2,
    extra_env: dict[str, str] | None = None,
    extra_peer_public_keys: dict[str, dict[str, str]] | None = None,
) -> AsyncIterator[E2EHarness]:
    db_url = _db_url()
    r_url = _redis_url()
    run_id = uuid.uuid4().hex[:10]
    schema_name = f"e2e_ext_{run_id}"
    reviewer_id = f"rev-{run_id}"

    market_k1 = generate_test_keypair("market-k1")
    market_k2 = generate_test_keypair("market-k2")
    rev_k1 = generate_test_keypair("rev-k1")
    rev_k2 = generate_test_keypair("rev-k2")
    market_keys = {"market-k1": market_k1, "market-k2": market_k2}
    reviewer_keys = {"rev-k1": rev_k1, "rev-k2": rev_k2}

    clock = ControllableClock(datetime.now(UTC))
    github._credentials.cache_clear()
    github_upstream = _FakeGithubUpstream()
    real_async_handle = httpx.AsyncHTTPTransport.handle_async_request

    async def _route_async_transport(
        transport_self: httpx.AsyncHTTPTransport,
        request: httpx.Request,
    ) -> httpx.Response:
        if request.url.host in {"127.0.0.1", "localhost", "::1"}:
            return await real_async_handle(transport_self, request)
        return await github_upstream.handle_public_request(request)

    monkeypatch.setattr(
        httpx.AsyncHTTPTransport,
        "handle_async_request",
        _route_async_transport,
    )

    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    github_app_pem = rsa_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")

    admin_conn = await asyncpg.connect(db_url)
    await admin_conn.set_type_codec(
        "jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads
    )
    worker_store: _IsolatedPgRedisStore | None = None
    worker_storage_manager: StorageManager | None = None
    worker_runner: ArtifactJobRunner | None = None
    worker_app: FastAPI | None = None
    peer_cm: LocalExternalReviewPeer | None = None
    market_cm: LiveMarketServer | None = None
    created_session_hashes: list[str] = []

    try:
        await admin_conn.execute(f"CREATE SCHEMA {schema_name}")
        await admin_conn.execute(f"SET search_path TO {schema_name}")
        await admin_conn.execute(SCHEMA_SQL)
        await apply_schema_migrations(admin_conn, discover_schema_migrations())

        peer_pub_map: dict[str, dict[str, str]] = {
            reviewer_id: {
                "rev-k1": rev_k1.public_pem,
                "rev-k2": rev_k2.public_pem,
            },
            **(extra_peer_public_keys or {}),
        }

        peer_cm = LocalExternalReviewPeer(
            market_public_keys={
                "market-k1": market_k1.public_pem,
                "market-k2": market_k2.public_pem,
            },
            reviewer_keys=reviewer_keys,
            reviewer_id=reviewer_id,
            capacity=capacity,
            active_reviewer_key_id="rev-k1",
            clock=clock,
        )
        peer_cm.start()

        env_map = {
            "APP_ENV_FILE": str(tmp_path / "absent.env"),
            "WEB_URL": "http://127.0.0.1:8787",
            "DATABASE_URL": db_url,
            "REDIS_URL": r_url,
            "ENABLE_DEV_AUTH": "false",
            "GITHUB_LOGIN_ENABLED": "false",
            "EMAIL_PROVIDER": "disabled",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "OAUTH_CREDENTIAL_KEY": secrets.token_hex(32),
            "GITHUB_APP_ENABLED": "true",
            "GITHUB_APP_ID": GITHUB_APP_ID,
            "GITHUB_APP_SLUG": "e2e-market-app",
            "GITHUB_APP_CLIENT_ID": "e2e-client-id",
            "GITHUB_APP_CLIENT_SECRET": secrets.token_hex(16),
            "GITHUB_APP_WEBHOOK_SECRET": GITHUB_WEBHOOK_SECRET,
            "GITHUB_APP_PRIVATE_KEY": github_app_pem,
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_STORAGE_BACKEND": "local",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "ARTIFACT_SUBMISSION_RPM": "0",
            "ARTIFACT_ADVANCED_REVIEW_ENABLED": "true",
            "ARTIFACT_AUTO_APPROVE_ENABLED": "true",
            "ARTIFACT_AUTHORIZATION_TOKEN": secrets.token_hex(32),
            "ARTIFACT_REVIEW_MAINTENANCE": "true" if maintenance else "false",
            "EXTERNAL_REVIEW_ENDPOINT": peer_cm.base_url,
            "EXTERNAL_REVIEW_CALLBACK_URL": f"http://127.0.0.1:8787{CALLBACK_PATH}",
            "EXTERNAL_REVIEW_REVIEWER_ID": reviewer_id,
            "EXTERNAL_REVIEW_SIGNING_KEY_ID": "market-k1",
            "EXTERNAL_REVIEW_SIGNING_PRIVATE_KEY": market_k1.private_pem,
            "EXTERNAL_REVIEW_PEER_PUBLIC_KEYS": json.dumps(peer_pub_map),
            "EXTERNAL_REVIEW_MAX_ATTEMPTS": str(max_attempts),
            "EXTERNAL_REVIEW_CALLBACK_MAX_BYTES": str(callback_max_bytes),
            "EXTERNAL_REVIEW_HEARTBEAT_MAX_BYTES": str(heartbeat_max_bytes),
            **(extra_env or {}),
        }
        settings = load_settings(env_map)

        market_store = _IsolatedPgRedisStore(
            db_url,
            r_url,
            settings.session_max_age_seconds,
            schema_name=schema_name,
        )
        api_env = {
            key: value for key, value in env_map.items() if not key.startswith("EXTERNAL_REVIEW_")
        }
        for name in (
            "REVIEWER_ID",
            "PEER_PUBLIC_KEYS",
            "CALLBACK_MAX_BYTES",
            "HEARTBEAT_MAX_BYTES",
        ):
            key = f"EXTERNAL_REVIEW_{name}"
            api_env[key] = env_map[key]
        api_env["EXTERNAL_REVIEW_MAX_ATTEMPTS"] = "1"
        api_settings = load_settings(api_env)
        market_app = create_app(api_settings, store=market_store)
        market_app.state.github_app_transport = httpx.MockTransport(
            github_upstream.handle_app_request
        )
        market_cm = LiveMarketServer(market_app)
        market_cm.start()

        peer_cm.market_base_url = market_cm.base_url
        ext_settings = replace(
            settings.artifacts.external_review,
            callback_url=market_cm.callback_url,
            endpoint=peer_cm.base_url,
        )
        settings = settings.with_updates(
            web_url=market_cm.base_url,
            artifacts=replace(settings.artifacts, external_review=ext_settings),
        )
        api_settings = api_settings.with_updates(web_url=market_cm.base_url)
        market_app.state.settings = api_settings
        market_app.state.artifact_runtime.update_settings(api_settings)

        worker_store = _IsolatedPgRedisStore(
            db_url,
            r_url,
            settings.session_max_age_seconds,
            schema_name=schema_name,
        )
        await worker_store.connect()
        worker_app = create_app(settings, store=worker_store)
        worker_app.state.github_app_transport = httpx.MockTransport(
            github_upstream.handle_app_request
        )
        worker_storage_manager = worker_app.state.storage_manager
        await worker_storage_manager.initialize()
        await worker_app.state.artifact_runtime.start(worker_store)
        worker_repo = PgArtifactRepository(worker_store)
        worker_storage = create_artifact_storage(
            settings.artifacts,
            object_storage=worker_storage_manager.service,
            master_key=settings.oauth_credential_key,
        )
        dispatcher = ArtifactNotificationDispatcher(
            repository=worker_repo,
            store=worker_store,
            settings=settings,
            worker_id=worker_id(),
            lease_seconds=settings.artifacts.job_lease_seconds,
        )
        worker_runner = ArtifactJobRunner(
            repository=worker_repo,
            storage=worker_storage,
            prechecker=market_app.state.artifact_runtime.job_runner.prechecker,
            worker_id=worker_id(),
            lease_seconds=settings.artifacts.job_lease_seconds,
            poll_seconds=settings.artifacts.worker_poll_seconds,
            notification_dispatcher=dispatcher,
            advanced_review_enabled=True,
            auto_approve_enabled=settings.artifacts.review.auto_approve_enabled,
            publication_authorizer=PublicationAuthorizationClient(
                market_cm.base_url,
                settings.artifact_authorization_token,
            ),
            storage_refresh=worker_storage_manager.refresh,
            external_review_settings=ext_settings,
            redis_client=worker_store.redis,
            clock=clock,
        )

        core_admin = await worker_store.create_internal_admin(
            f"core_{run_id}", hash_password("core-pass-123")
        )
        admin_user = await worker_store.create_internal_user(
            f"admin_{run_id}", hash_password("admin-pass-123"), "admin"
        )
        regular_user = await worker_store.create_internal_user(
            f"user_{run_id}", hash_password("user-pass-123"), "user"
        )
        developer_user = await worker_store.create_email_user(
            username=f"dev_{run_id}",
            email=f"dev_{run_id}@example.test",
            password_hash=hash_password("dev-pass-123"),
            email_verified_at=datetime.now(UTC).isoformat(),
        )
        await worker_store.upsert_github_app_installation(
            {
                "installation_id": INSTALLATION_ID,
                "app_id": GITHUB_APP_ID,
                "account_id": ORG_ID,
                "account_login": OWNER_LOGIN,
                "account_type": "Organization",
                "linked_user_id": developer_user["id"],
                "installed_by_github_id": "205",
                "installed_by_github_login": "org-maintainer",
                "repository_selection": "selected",
                "status": "active",
                "permissions": {"contents": "read"},
            },
            repos=[
                {
                    "installation_id": INSTALLATION_ID,
                    "repo_external_id": REPO_ID,
                    "normalized_repo": f"https://github.com/{OWNER_LOGIN}/{PLUGIN_NAME}",
                    "repo_url": f"https://github.com/{OWNER_LOGIN}/{PLUGIN_NAME}",
                    "full_name": f"{OWNER_LOGIN}/{PLUGIN_NAME}",
                    "owner_id": ORG_ID,
                    "owner_login": OWNER_LOGIN,
                    "is_private": False,
                    "is_archived": False,
                    "active": True,
                }
            ],
        )

        cookies: dict[str, dict[str, str]] = {"public": {}}
        for role_name, user_obj in (
            ("core_admin", core_admin),
            ("admin", admin_user),
            ("user", regular_user),
            ("developer", developer_user),
        ):
            sess = await worker_store.create_session(user_obj["id"])
            created_session_hashes.append(sess["token_hash"])
            cookies[role_name] = {settings.session_cookie_name: sess["token"]}

        harness = E2EHarness(
            schema_name=schema_name,
            admin_conn=admin_conn,
            market=market_cm,
            peer=peer_cm,
            clock=clock,
            settings=settings,
            worker_store=worker_store,
            worker_storage_manager=worker_storage_manager,
            worker_repo=worker_repo,
            worker_storage=worker_storage,
            worker_runner=worker_runner,
            worker_app=worker_app,
            market_keys=market_keys,
            reviewer_keys=reviewer_keys,
            reviewer_id=reviewer_id,
            github_upstream=github_upstream,
            core_admin_user=core_admin,
            admin_user=admin_user,
            developer_user=developer_user,
            regular_user=regular_user,
            cookies=cookies,
        )
        yield harness
    finally:
        if worker_runner is not None:
            await worker_runner.close()
        if worker_app is not None:
            await worker_app.state.artifact_runtime.close()
        if worker_storage_manager is not None:
            await worker_storage_manager.close()
        if market_cm is not None:
            market_cm.stop()
        if peer_cm is not None:
            peer_cm.stop()
        if worker_store is not None:
            if worker_store.redis is not None:
                patterns = [
                    f"review:nonce:{reviewer_id}:*",
                    "review:nonce:wrong-reviewer:*",
                    "rate_limit:*",
                ]
                await _cleanup_redis_keys(worker_store.redis, patterns)
                for th in created_session_hashes:
                    await worker_store.redis.delete(f"session:{th}")
            await worker_store.close()
        await admin_conn.execute("RESET search_path")
        await admin_conn.execute(f"DROP SCHEMA IF EXISTS {schema_name} CASCADE")
        await admin_conn.close()


def test_cdn_blocked_notification_and_mixed_case_recovery(tmp_path, monkeypatch):
    async def scenario() -> None:
        async with (
            open_e2e_harness(tmp_path, monkeypatch) as h,
            httpx.AsyncClient(
                base_url=h.market.base_url, cookies=h.cookies["developer"], trust_env=False
            ) as client,
        ):
            await h.activate_compatible_policy()
            name = "astrbot_plugin_ScoreEcho"
            full_name = f"{OWNER_LOGIN}/{PLUGIN_NAME}"
            repo = f"https://github.com/{full_name}"
            response = await client.post(
                "/v1/plugins/registrations",
                json={"name": name, "author": OWNER_LOGIN, "desc": "Legacy plugin", "repo": repo},
            )
            assert response.status_code == 200, response.text
            plugin_id = response.json()["plugin"]["id"]
            subscriptions = CdnSubscriptions(h.worker_store)

            async def queue(version: str, commit: str, package_name: str) -> None:
                h.github_upstream.archives[full_name, commit] = _build_plugin_zip(
                    name=package_name, version=version, repo=repo
                )
                plugin = await h.worker_store.update_plugin_metadata(
                    plugin_id, {"repo_version": version}
                )
                target = ReviewSource(
                    repo, "default_branch", "main", commit, repo_external_id=REPO_ID
                )
                await subscriptions.queue_version(plugin, target)

            async def run_worker() -> int:
                return await process_cdn_reviews(
                    h.worker_app,
                    repository_loader=lambda url: fetch_publication_repository(h.worker_app, url),
                )

            await queue("v1.0.0", "1" * 40, "missing_prefix")
            await h.admin_conn.execute(
                "ALTER TABLE outbox_events ADD CONSTRAINT reject_notice "
                "CHECK (event_type <> 'cdn_review_blocked')"
            )
            with pytest.raises(asyncpg.CheckViolationError):
                await run_worker()
            assert (await subscriptions.get(plugin_id))["state"] == "running"
            await h.admin_conn.execute("ALTER TABLE outbox_events DROP CONSTRAINT reject_notice")
            await h.admin_conn.execute(
                "UPDATE plugin_cdn_review_requests SET lease_until=now()-interval '1 second' "
                "WHERE plugin_id=$1",
                plugin_id,
            )
            assert sum(await asyncio.gather(run_worker(), run_worker())) == 1
            blocked = (await client.get("/v1/me/plugins")).json()["items"][0]
            assert blocked["cdn_state"] == "blocked"
            assert blocked["last_error_code"] == "plugin_name_invalid"
            assert not await h.admin_conn.fetchval("SELECT count(*) FROM plugin_artifacts")
            await h.worker_runner.run_once()
            notices = (await client.get("/v1/me/notifications")).json()["items"]
            (notice,) = [item for item in notices if item["type"] == "plugin_cdn"]
            assert name in notice["body"] and "plugin_name_invalid" in notice["body"]
            assert notice["metadata"]["action_path"].startswith("/author/")

            await queue("v1.1.0", "2" * 40, name)
            assert await run_worker() == 1
            current = (await client.get("/v1/me/plugins")).json()["items"][0]
            assert current["cdn_state"] == "submitted" and current["last_error_code"] == ""
            assert current["name"] == name
            row = await subscriptions.get(plugin_id)
            request = await h.drive_to_dispatched(row["artifact_id"])
            assert request["phase"] == "queued"
            assert json.loads(request["request_body"])["plugin_id"] == name

    asyncio.run(scenario())


# ==============================================================================
# 验收组 1：迁移与维护
# ==============================================================================


def test_e2e_migrations_idempotent_and_legacy_read_only_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        db_url = _db_url()
        r_url = _redis_url()
        run_id = uuid.uuid4().hex[:10]
        schema_name = f"e2e_mig_{run_id}"
        admin_conn = await asyncpg.connect(db_url)
        await admin_conn.set_type_codec(
            "jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads
        )
        market_srv: LiveMarketServer | None = None
        helper_store: _IsolatedPgRedisStore | None = None
        session_hashes: list[str] = []

        try:
            await admin_conn.execute(f"CREATE SCHEMA {schema_name}")
            await admin_conn.execute(f"SET search_path TO {schema_name}")
            await admin_conn.execute(SCHEMA_SQL)

            migrations = discover_schema_migrations()
            external_review_index = next(
                index
                for index, item in enumerate(migrations)
                if item.version == "20261219_027_external_review_requests"
            )
            assert [item.version for item in migrations[external_review_index:]] == [
                "20261219_027_external_review_requests",
                "20261219_028_author_rereview_modes",
                "20261225_029_pyright_and_review_extensions",
                "20261226_030_worker_idle_perf_and_storage_revision",
                "20261226_031_zip_plugin_hosting",
                "20261227_032_decision_model_category_backfill",
            ]
            # First upgrade schema up to 026 and seed legacy records.
            applied_pre = await apply_schema_migrations(
                admin_conn, migrations[:external_review_index]
            )
            assert applied_pre == [item.version for item in migrations[:external_review_index]]

            await admin_conn.execute(
                """
                INSERT INTO market_users (
                    id, github_id, github_login, internal_username, public_username,
                    password_hash, auth_source, github_name, role
                )
                VALUES
                    ('legacy-owner', '700', 'legacy_alice', '', 'legacy_alice', '', 'github', 'Legacy Alice', 'user'),
                    ('legacy-core', NULL, '', 'legacy_core', 'legacy_core', $1, 'internal', 'Legacy Core', 'core_admin')
                """,
                hash_password("legacy-core-pass-123"),
            )
            await admin_conn.execute(
                """
                INSERT INTO market_plugins (
                    id, name, display_name, desc_text, author, repo,
                    owner_user_id, owner_github_login, status
                )
                VALUES (
                    'legacy-plugin', 'astrbot_plugin_legacy', 'Legacy',
                    'Legacy ClamAV/LLM plugin', 'Legacy Alice',
                    'https://github.com/legacy_alice/astrbot_plugin_legacy',
                    'legacy-owner', 'legacy_alice', 'pending'
                )
                """
            )
            retired_policy = _retired_clamav_policy_payload()
            retired_sha = review_policy_sha256(retired_policy)
            await admin_conn.execute(
                """
                INSERT INTO review_policies (
                    id, version, schema_version, status, is_default,
                    policy, policy_sha256, created_by_nickname,
                    validation_summary, validated_at, activated_at, retired_at
                )
                VALUES (
                    'policy-legacy-clamav', 'policy-legacy-v1', '1', 'retired', true,
                    $1::jsonb, $2, 'legacy_core',
                    '{"valid":true,"issues":[]}'::jsonb, now(), now(), now()
                )
                """,
                retired_policy,
                retired_sha,
            )
            await admin_conn.execute(
                """
                INSERT INTO plugin_artifacts (
                    id, plugin_id, version, normalized_version, source_type, source_repo,
                    archive_sha256, tree_sha256, size_bytes, quarantine_key, path_suffix,
                    review_status, publication_status, risk_level, rejection_code,
                    policy_version_id, submitted_by
                )
                VALUES (
                    'artifact-legacy-1', 'legacy-plugin', 'v1.0.0', '1.0.0', 'upload',
                    'https://github.com/legacy_alice/astrbot_plugin_legacy',
                    $1, $2, 256, 'artifacts/artifact-legacy-1/source.zip', 'abc12345',
                    'rejected', 'unpublished', 'critical', 'CLAMAV001',
                    'policy-legacy-clamav', 'legacy-owner'
                )
                """,
                "a" * 64,
                "b" * 64,
            )
            await admin_conn.execute(
                """
                INSERT INTO review_runs (
                    id, artifact_id, type, status, tool_name, tool_version,
                    ruleset_version, policy_version_id, summary
                )
                VALUES
                    ('run-legacy-clamav', 'artifact-legacy-1', 'clamav', 'succeeded',
                     'clamav', '1.4.0', 'cvd-2026', 'policy-legacy-clamav', 'ClamAV detected signature'),
                    ('run-legacy-llm', 'artifact-legacy-1', 'llm_summary', 'succeeded',
                     'llm_summary', 'v1', '', 'policy-legacy-clamav', 'Legacy LLM summary')
                """
            )
            await admin_conn.execute(
                """
                INSERT INTO review_findings (
                    id, artifact_id, run_id, fingerprint, rule_id, file_path,
                    line_start, line_end, severity, category, message,
                    source, deterministic
                )
                VALUES (
                    'finding-legacy-clamav', 'artifact-legacy-1', 'run-legacy-clamav',
                    'fp-clamav-001', 'CLAMAV001', 'payload.bin',
                    1, 1, 'critical', 'malware', 'Legacy ClamAV signature match',
                    'clamav', true
                )
                """
            )
            await admin_conn.execute(
                """
                INSERT INTO review_decisions (
                    id, artifact_id, action, from_status, to_status, reason,
                    reviewer_nickname, policy_version, idempotency_key,
                    source, policy_version_id
                )
                VALUES (
                    'dec-legacy-1', 'artifact-legacy-1', 'auto_reject', 'scanning', 'rejected',
                    'Legacy CLAMAV001 rejection', '自动策略', 'policy-legacy-v1',
                    'legacy-reject-key-1', 'policy', 'policy-legacy-clamav'
                )
                """
            )
            await admin_conn.execute(
                """
                INSERT INTO author_rereview_requests (
                    id, actor_id, request_key, plugin_id, target_id,
                    listing_version, listing_version_updated_at, state
                )
                VALUES (
                    'rereview-legacy-1', 'legacy-owner',
                    '00000000-0000-0000-0000-000000000101',
                    'legacy-plugin', 'artifact-legacy-1',
                    'v1.0.0', now(), 'completed'
                )
                """
            )

            # Upgrade through 032, then verify full repeat idempotency.
            assert await apply_schema_migrations(admin_conn, migrations) == [
                "20261219_027_external_review_requests",
                "20261219_028_author_rereview_modes",
                "20261225_029_pyright_and_review_extensions",
                "20261226_030_worker_idle_perf_and_storage_revision",
                "20261226_031_zip_plugin_hosting",
                "20261227_032_decision_model_category_backfill",
            ]
            assert await apply_schema_migrations(admin_conn, migrations) == []
            assert await apply_schema_migrations(admin_conn) == []

            migrated_rereview = await admin_conn.fetchrow(
                "SELECT mode, request_sha256 FROM author_rereview_requests WHERE id = 'rereview-legacy-1'"
            )
            assert migrated_rereview is not None
            assert migrated_rereview["mode"] == "git_refresh"
            assert migrated_rereview["request_sha256"] == ""

            # Boot real Market HTTP server against the upgraded schema.
            settings = load_settings(
                {
                    "APP_ENV_FILE": str(tmp_path / "absent.env"),
                    "WEB_URL": "http://127.0.0.1:8787",
                    "DATABASE_URL": db_url,
                    "REDIS_URL": r_url,
                    "ENABLE_DEV_AUTH": "false",
                    "GITHUB_METADATA_SYNC_ENABLED": "false",
                    "ARTIFACTS_ENABLED": "true",
                    "ARTIFACT_STORAGE_BACKEND": "local",
                    "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
                    "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
                    "ARTIFACT_ADVANCED_REVIEW_ENABLED": "true",
                }
            )
            server_store = _IsolatedPgRedisStore(
                db_url,
                r_url,
                settings.session_max_age_seconds,
                schema_name=schema_name,
                ensure_schema_on_connect=True,
            )
            app = create_app(settings, store=server_store)
            market_srv = LiveMarketServer(app)
            market_srv.start()

            helper_store = _IsolatedPgRedisStore(
                db_url, r_url, settings.session_max_age_seconds, schema_name=schema_name
            )
            await helper_store.connect()
            owner_sess = await helper_store.create_session("legacy-owner")
            core_sess = await helper_store.create_session("legacy-core")
            session_hashes.extend([owner_sess["token_hash"], core_sess["token_hash"]])

            async with httpx.AsyncClient(
                base_url=market_srv.base_url,
                cookies={settings.session_cookie_name: owner_sess["token"]},
                trust_env=False,
                timeout=10.0,
            ) as owner_client:
                detail = await owner_client.get("/v1/artifacts/artifact-legacy-1")
                assert detail.status_code == 200, detail.text
                detail_json = detail.json()
                assert detail_json["artifact"]["review_status"] == "rejected"
                assert {r["type"] for r in detail_json["runs"]} == {"clamav", "llm_summary"}
                assert [f["rule_id"] for f in detail_json["findings"]] == ["CLAMAV001"]
                assert detail_json["decisions"][0]["id"] == "dec-legacy-1"

                runs_resp = await owner_client.get("/v1/artifacts/artifact-legacy-1/runs")
                assert runs_resp.status_code == 200
                assert {r["type"] for r in runs_resp.json()["items"]} == {"clamav", "llm_summary"}

                findings_resp = await owner_client.get("/v1/artifacts/artifact-legacy-1/findings")
                assert findings_resp.status_code == 200
                assert findings_resp.json()["items"][0]["rule_id"] == "CLAMAV001"
                assert findings_resp.json()["items"][0]["source"] == "clamav"

            async with httpx.AsyncClient(
                base_url=market_srv.base_url,
                cookies={settings.session_cookie_name: core_sess["token"]},
                trust_env=False,
                timeout=10.0,
            ) as core_client:
                policies_resp = await core_client.get("/v1/core-admin/review-policies")
                assert policies_resp.status_code == 200, policies_resp.text
                items = policies_resp.json()["items"]
                assert len(items) == 1
                assert items[0]["id"] == "policy-legacy-clamav"
                assert items[0]["status"] == "retired"
                assert items[0]["policy"]["malware"]["clamav"] is True

                # Creating a policy containing ClamAV or retired LLM/category stages must fail.
                clamav_draft = await core_client.post(
                    "/v1/core-admin/review-policies",
                    json={
                        "version": "reject-clamav-v1",
                        "policy": _retired_clamav_policy_payload(),
                        "idempotency_key": "reject-clamav-draft",
                    },
                )
                assert clamav_draft.status_code == 400
                assert clamav_draft.json()["code"] == "review_policy_invalid"

                llm_only_retired = {
                    **_compatible_policy_payload(),
                    "required_stages": ["static", "diff", "llm_package", "llm_file", "llm_summary"],
                    "llm": {
                        "enabled": True,
                        "model": "gpt-4o-mini",
                        "max_tokens": 10000,
                        "max_cost_microusd": 50000,
                    },
                }
                llm_draft = await core_client.post(
                    "/v1/core-admin/review-policies",
                    json={
                        "version": "reject-llm-summary-v1",
                        "policy": llm_only_retired,
                        "idempotency_key": "reject-llm-draft",
                    },
                )
                assert llm_draft.status_code == 400
                assert llm_draft.json()["code"] == "review_policy_invalid"

                # Validating, activating, or rolling back the historical ClamAV policy must fail.
                val_legacy = await core_client.post(
                    "/v1/core-admin/review-policies/policy-legacy-clamav/validate",
                    json={"idempotency_key": "validate-legacy-policy"},
                )
                assert val_legacy.status_code == 200
                assert val_legacy.json()["policy"]["validation_summary"]["valid"] is False

                act_legacy = await core_client.post(
                    "/v1/core-admin/review-policies/policy-legacy-clamav/activate",
                    json={
                        "reason": "Must fail",
                        "idempotency_key": "reject-legacy-activate",
                    },
                )
                assert act_legacy.status_code == 400
                assert act_legacy.json()["code"] == "review_policy_invalid"

                rb_legacy = await core_client.post(
                    "/v1/core-admin/review-policies/policy-legacy-clamav/rollback",
                    json={
                        "reason": "Must fail",
                        "idempotency_key": "reject-legacy-rollback",
                    },
                )
                assert rb_legacy.status_code == 400
                assert rb_legacy.json()["code"] == "review_policy_invalid"

            row = await admin_conn.fetchrow(
                "SELECT status FROM review_policies WHERE id = 'policy-legacy-clamav'"
            )
            assert row is not None and row["status"] == "retired"
        finally:
            if market_srv is not None:
                market_srv.stop()
            if helper_store is not None:
                if helper_store.redis is not None:
                    for th in session_hashes:
                        await helper_store.redis.delete(f"session:{th}")
                await helper_store.close()
            await admin_conn.execute("RESET search_path")
            await admin_conn.execute(f"DROP SCHEMA IF EXISTS {schema_name} CASCADE")
            await admin_conn.close()

    asyncio.run(scenario())


def test_e2e_maintenance_rejects_new_intake_and_completes_inflight_and_webhooks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            policy = await h.activate_compatible_policy()

            # 1. Seed targets before enabling maintenance:
            #    (a) inflight_artifact: active external review request already dispatched (202)
            #    (b) zip_target: failed upload artifact eligible for reuse_existing / upload_new / retry_review
            #    (c) git_target: failed github artifact eligible for git_refresh
            #    (d) hook_plugin: second GitHub App installation for webhook revocation during maintenance
            #    (e) cdn_queued_plugin: queued CDN review subscription awaiting claim
            plugin, inflight_art, inflight_zip = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v1.0.0",
                main_source="print('inflight v1')\n",
            )
            inflight_req = await h.drive_to_dispatched(inflight_art["id"])
            assert inflight_req["phase"] == "queued"

            _, zip_target, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v1.1.0",
                main_source="print('zip target')\n",
                existing_plugin_id=plugin["id"],
            )
            await h.admin_conn.execute(
                "UPDATE plugin_artifacts SET review_status = 'processing_failed', tree_sha256 = $2 WHERE id = $1",
                zip_target["id"],
                "c" * 64,
            )

            git_target_id = new_domain_id("artifact")
            git_zip = _build_plugin_zip(
                name=PLUGIN_NAME,
                version="v1.2.0",
                repo=plugin["repo"],
                main_source="print('git target')\n",
            )
            git_sha = hashlib.sha256(git_zip).hexdigest()
            git_qkey = f"artifacts/{git_target_id}/source.zip"

            async def _one_chunk() -> AsyncIterator[bytes]:
                yield git_zip

            await h.worker_storage.put_quarantine(_one_chunk(), git_qkey, 65536)
            await h.worker_repo.create_artifact(
                {
                    "id": git_target_id,
                    "plugin_id": plugin["id"],
                    "version": "v1.2.0",
                    "normalized_version": "1.2.0",
                    "source_type": "github",
                    "source_repo": plugin["repo"],
                    "source_ref": "main",
                    "source_commit_sha": "1" * 40,
                    "archive_sha256": git_sha,
                    "tree_sha256": "d" * 64,
                    "size_bytes": len(git_zip),
                    "quarantine_key": git_qkey,
                    "policy_version_id": policy["id"],
                    "submitted_by": h.developer_user["id"],
                    "submitted_by_snapshot": {"github_login": ""},
                }
            )
            await h.admin_conn.execute(
                "UPDATE plugin_artifacts SET review_status = 'processing_failed' WHERE id = $1",
                git_target_id,
            )

            # Seed second installation + plugin for webhook authorization test and queued CDN claim.
            await h.worker_store.upsert_github_app_installation(
                {
                    "installation_id": SECOND_INSTALLATION_ID,
                    "app_id": GITHUB_APP_ID,
                    "account_id": ORG_ID,
                    "account_login": OWNER_LOGIN,
                    "account_type": "Organization",
                    "linked_user_id": h.developer_user["id"],
                    "installed_by_github_id": "205",
                    "installed_by_github_login": "org-maintainer",
                    "repository_selection": "selected",
                    "status": "active",
                    "permissions": {"contents": "read"},
                },
                repos=[
                    {
                        "installation_id": SECOND_INSTALLATION_ID,
                        "repo_external_id": SECOND_REPO_ID,
                        "normalized_repo": f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                        "repo_url": f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                        "full_name": f"{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                        "owner_id": ORG_ID,
                        "owner_login": OWNER_LOGIN,
                        "is_private": False,
                        "is_archived": False,
                        "active": True,
                    }
                ],
            )
            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as dev_client:
                monkeypatch.setattr(
                    app_main,
                    "fetch_plugin_github_metadata",
                    lambda *_, **__: asyncio.sleep(
                        0,
                        result={
                            "version": "v1.0.0",
                            "_review_source": ReviewSource(
                                f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                                "default_branch",
                                "main",
                                h.github_upstream.commit_sha,
                                repo_external_id=SECOND_REPO_ID,
                            ),
                        },
                    ),
                )
                cdn_sub = await dev_client.post(
                    "/v1/plugins/submissions",
                    json={
                        "name": SECOND_PLUGIN_NAME,
                        "repo": f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                        "desc": "Queued CDN plugin",
                        "author": OWNER_LOGIN,
                        "cdn_enabled": True,
                    },
                )
                assert cdn_sub.status_code == 201, cdn_sub.text
                hook_plugin = cdn_sub.json()

            # Snapshot pre-maintenance DB & quarantine storage state.
            before_rereview_count = await h.admin_conn.fetchval(
                "SELECT count(*) FROM author_rereview_requests"
            )
            before_artifact_count = await h.admin_conn.fetchval(
                "SELECT count(*) FROM plugin_artifacts"
            )
            before_job_count = await h.admin_conn.fetchval("SELECT count(*) FROM artifact_jobs")
            before_quarantine_files = sorted(
                str(p.relative_to(tmp_path / "storage"))
                for p in (tmp_path / "storage" / "quarantine").rglob("*")
                if p.is_file()
            )

            # 2. Enable maintenance switch and verify all new review intake endpoints return 503.
            h.set_maintenance(True)

            def _assert_503(resp: httpx.Response) -> None:
                assert resp.status_code == 503, resp.text
                assert resp.headers.get("retry-after") == "300"
                cc = resp.headers.get("cache-control", "")
                assert "private" in cc and "no-store" in cc
                assert resp.json()["code"] == "artifact_review_maintenance"

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["developer"],
                trust_env=False,
                timeout=10.0,
            ) as dev_client:
                _assert_503(
                    await dev_client.post(
                        "/v1/plugins/submissions",
                        json={
                            "name": "astrbot_plugin_blocked_cdn",
                            "repo": f"https://github.com/{OWNER_LOGIN}/astrbot_plugin_blocked_cdn",
                            "desc": "Blocked CDN",
                            "author": OWNER_LOGIN,
                            "cdn_enabled": True,
                        },
                    )
                )
                _assert_503(
                    await dev_client.post(
                        f"/v1/plugins/{plugin['id']}/artifacts/upload",
                        files={"file": ("plugin.zip", _build_plugin_zip(), "application/zip")},
                    )
                )
                _assert_503(
                    await dev_client.post(
                        f"/v1/plugins/{plugin['id']}/artifacts/upload",
                        data={
                            "mode": "upload_new",
                            "target_artifact_id": zip_target["id"],
                            "idempotency_key": str(uuid.uuid4()),
                        },
                        files={"file": ("plugin.zip", _build_plugin_zip(), "application/zip")},
                    )
                )
                _assert_503(
                    await dev_client.post(
                        f"/v1/plugins/{plugin['id']}/artifacts/github",
                        json={},
                    )
                )
                _assert_503(
                    await dev_client.post(
                        f"/v1/artifacts/{zip_target['id']}/author-rereview",
                        json={"idempotency_key": str(uuid.uuid4()), "mode": "reuse_existing"},
                    )
                )
                _assert_503(
                    await dev_client.post(
                        f"/v1/artifacts/{git_target_id}/author-rereview",
                        json={"idempotency_key": str(uuid.uuid4()), "mode": "git_refresh"},
                    )
                )

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                _assert_503(
                    await admin_client.post(
                        f"/v1/admin/artifacts/{zip_target['id']}/review-action",
                        json={
                            "action": "retry_review",
                            "reason": "maintenance retry",
                            "archive_sha256": zip_target["archive_sha256"],
                            "confirmed": True,
                            "idempotency_key": "maint-retry-1",
                        },
                    )
                )

            assert (
                await h.admin_conn.fetchval("SELECT count(*) FROM author_rereview_requests")
                == before_rereview_count
            )
            assert (
                await h.admin_conn.fetchval("SELECT count(*) FROM plugin_artifacts")
                == before_artifact_count
            )
            assert (
                await h.admin_conn.fetchval("SELECT count(*) FROM artifact_jobs")
                == before_job_count
            )
            after_quarantine_files = sorted(
                str(p.relative_to(tmp_path / "storage"))
                for p in (tmp_path / "storage" / "quarantine").rglob("*")
                if p.is_file()
            )
            assert after_quarantine_files == before_quarantine_files

            # 3. Accepted in-flight external request finishes download, callback, routing, approval & publish.
            peer_state = h.peer.get_request_state(inflight_req["request_id"])
            assert peer_state is not None
            dl_resp = await h.peer.download_archive(
                peer_state.request.source.download_path,
                timestamp_override=_wall_ts(),
            )
            assert dl_resp.status_code == 200, dl_resp.text
            assert dl_resp.content == inflight_zip
            assert dl_resp.headers["x-archive-sha256"] == inflight_art["archive_sha256"]

            terminal_report = build_outcome_report(
                "clean_pass",
                request=peer_state.request,
                sequence=2,
                now=datetime.now(UTC),
            )
            cb_resp = await h.peer.send_callback(
                terminal_report,
                request_id=inflight_req["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_resp.status_code == 200, cb_resp.text
            assert cb_resp.json()["applied"] is True

            await h.run_jobs_until_idle()
            routed_art = await h.worker_repo.get_artifact(inflight_art["id"])
            assert routed_art is not None and routed_art["review_status"] == "pending_review"

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                approve_resp = await admin_client.post(
                    f"/v1/admin/artifacts/{inflight_art['id']}/review-action",
                    json={
                        "action": "manual_approve",
                        "reason": "Approved during maintenance",
                        "archive_sha256": inflight_art["archive_sha256"],
                        "confirmed": True,
                        "idempotency_key": "maint-approve-1",
                    },
                )
                assert approve_resp.status_code == 200, approve_resp.text
                assert approve_resp.json()["artifact"]["review_status"] == "approved"

            await h.run_jobs_until_idle()
            published_art = await h.worker_repo.get_artifact(inflight_art["id"])
            assert published_art is not None
            assert published_art["publication_status"] == "published"

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                trust_env=False,
                timeout=10.0,
            ) as pub_client:
                pkg_resp = await pub_client.get(f"/packages/{plugin['id']}/{inflight_art['id']}")
                assert pkg_resp.status_code == 200
                assert pkg_resp.content == inflight_zip

            # 4. CDN background claiming skips while maintenance is enabled.
            async def repo_loader(repo: str) -> dict[str, Any]:
                return await fetch_publication_repository(h.worker_app, repo)

            paused_claims = await process_cdn_reviews(
                h.worker_app, repository_loader=repo_loader, limit=5
            )
            assert paused_claims == 0
            queued_sub = await CdnSubscriptions(h.worker_store).get(hook_plugin["id"])
            assert queued_sub is not None
            assert queued_sub["state"] == "queued"
            assert not queued_sub.get("lease_id")

            # 5. GitHub App webhook authorization changes are NOT blocked by maintenance 503.
            hook_body = json.dumps(
                {
                    "installation": {
                        "id": int(SECOND_INSTALLATION_ID),
                        "app_id": int(GITHUB_APP_ID),
                    },
                    "action": "suspend",
                }
            ).encode("utf-8")
            hook_sig = (
                "sha256="
                + hmac.new(
                    GITHUB_WEBHOOK_SECRET.encode("utf-8"), hook_body, hashlib.sha256
                ).hexdigest()
            )
            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                trust_env=False,
                timeout=10.0,
            ) as anon_client:
                hook_resp = await anon_client.post(
                    "/v1/webhooks/github-app",
                    content=hook_body,
                    headers={
                        "X-GitHub-Delivery": "maint-hook-suspend-1",
                        "X-GitHub-Event": "installation",
                        "X-Hub-Signature-256": hook_sig,
                    },
                )
                assert hook_resp.status_code == 200, hook_resp.text
                assert hook_resp.json() == {"ok": True}
            inst_row = await h.worker_store.get_github_app_installation(SECOND_INSTALLATION_ID)
            assert inst_row is not None and inst_row["status"] == "suspended"

            # Unsuspend hook_plugin via SQL/installation restore? Wait: let's test resumption with
            # a third non-suspended queued CDN plugin or unsuspend event via webhook before disabling
            # maintenance, or queue a fresh CDN submission after webhook test? Wait: webhook test
            # verified suspend succeeded! Now send `unsuspend` webhook OR test a separate queued plugin.
            # Actually, testing `unsuspend` or keeping hook_plugin suspended shows revocation worked AND
            # testing resumption on another queued CDN subscription tests no-drop/no-dup cleanly!
            await h.worker_store.upsert_github_app_installation(
                {
                    "installation_id": SECOND_INSTALLATION_ID,
                    "app_id": GITHUB_APP_ID,
                    "account_id": ORG_ID,
                    "account_login": OWNER_LOGIN,
                    "account_type": "Organization",
                    "linked_user_id": h.developer_user["id"],
                    "installed_by_github_id": "205",
                    "installed_by_github_login": "org-maintainer",
                    "repository_selection": "selected",
                    "status": "active",
                    "permissions": {"contents": "read"},
                },
                repos=[
                    {
                        "installation_id": SECOND_INSTALLATION_ID,
                        "repo_external_id": SECOND_REPO_ID,
                        "normalized_repo": f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                        "repo_url": f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                        "full_name": f"{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                        "owner_id": ORG_ID,
                        "owner_login": OWNER_LOGIN,
                        "is_private": False,
                        "is_archived": False,
                        "active": True,
                    }
                ],
            )
            await h.worker_store.upsert_git_repository_binding(
                h.developer_user["id"],
                normalized_repo=f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                repo_url=f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}",
                provider="github",
                repo_external_id=SECOND_REPO_ID,
                owner_id=ORG_ID,
                verification_method="github_app",
                installation_id=SECOND_INSTALLATION_ID,
            )
            # Re-bind matching generation after reactivation.
            resumed_sub = await CdnSubscriptions(h.worker_store).get(hook_plugin["id"])
            assert resumed_sub is not None
            updated_auth = {
                **resumed_sub["authorization"],
                "binding_generation": (
                    await h.worker_store.get_active_git_repository_binding(
                        f"https://github.com/{OWNER_LOGIN}/{SECOND_PLUGIN_NAME}"
                    )
                )["binding_generation"],
            }
            await h.admin_conn.execute(
                'UPDATE plugin_cdn_subscriptions SET "authorization" = $2::jsonb WHERE plugin_id = $1',
                hook_plugin["id"],
                updated_auth,
            )

            # 6. Disable maintenance and verify queued CDN request claims once without duplicates.
            h.set_maintenance(False)
            resumed_claims = await process_cdn_reviews(
                h.worker_app, repository_loader=repo_loader, limit=5
            )
            assert resumed_claims == 1
            after_sub = await CdnSubscriptions(h.worker_store).get(hook_plugin["id"])
            assert after_sub is not None
            assert after_sub["state"] == "submitted"
            assert after_sub["artifact_id"]
            assert (
                await process_cdn_reviews(h.worker_app, repository_loader=repo_loader, limit=5) == 0
            )

            dispatched_cdn = await h.drive_to_dispatched(after_sub["artifact_id"])
            assert dispatched_cdn["phase"] == "queued"
            assert h.peer.get_request_state(dispatched_cdn["request_id"]) is not None

    asyncio.run(scenario())


# ==============================================================================
# 验收组 2：协议、安全与竞态
# ==============================================================================


def test_e2e_key_rotation_timestamp_window_nonce_replay_redis_outage_bounds_and_openapi(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            callback_max_bytes=8192,
            heartbeat_max_bytes=1024,
        ) as h:
            await h.activate_compatible_policy()

            # 1. Bidirectional key rotation: Market rotates market-k1 -> market-k2;
            #    Peer alternates rev-k1 / rev-k2 for heartbeats and callbacks.
            _, art1, _ = await h.register_and_upload(
                version="v1.0.0", main_source="print('rot1')\n"
            )
            req1 = await h.drive_to_dispatched(art1["id"])
            assert h.peer.received_dispatches[-1]["headers"]["x-review-key-id"] == "market-k1"

            h.update_market_signing_key("market-k2")
            _, art2, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v2.0.0",
                main_source="print('rot2')\n",
                existing_plugin_id=art1["plugin_id"],
            )
            req2 = await h.drive_to_dispatched(art2["id"])
            assert h.peer.received_dispatches[-1]["headers"]["x-review-key-id"] == "market-k2"

            base_sampled = datetime.now(UTC)
            hb_k1 = await h.peer.send_heartbeat(
                key_id="rev-k1",
                sampled_at=base_sampled + timedelta(seconds=1),
                timestamp_override=_wall_ts(),
            )
            assert hb_k1.status_code == 200
            assert hb_k1.headers["cache-control"] == "private, no-store"
            assert hb_k1.json() == {"applied": True, "reason": ""}

            hb_k2 = await h.peer.send_heartbeat(
                key_id="rev-k2",
                sampled_at=base_sampled + timedelta(seconds=2),
                timestamp_override=_wall_ts(),
            )
            assert hb_k2.status_code == 200
            assert hb_k2.headers["cache-control"] == "private, no-store"
            assert hb_k2.json() == {"applied": True, "reason": ""}

            state1 = h.peer.get_request_state(req1["request_id"])
            assert state1 is not None
            cb_k1 = await h.peer.send_callback(
                build_progress_report(
                    request=state1.request,
                    sequence=1,
                    phase="running",
                    now=datetime.now(UTC),
                ),
                request_id=req1["request_id"],
                attempt=1,
                sequence=1,
                key_id="rev-k1",
                timestamp_override=_wall_ts(),
            )
            assert cb_k1.status_code == 200
            assert cb_k1.json()["applied"] is True
            assert cb_k1.headers["cache-control"] == "private, no-store"

            cb_k2 = await h.peer.send_callback(
                build_outcome_report(
                    "clean_pass",
                    request=state1.request,
                    sequence=2,
                    now=datetime.now(UTC),
                ),
                request_id=req1["request_id"],
                attempt=1,
                sequence=2,
                key_id="rev-k2",
                timestamp_override=_wall_ts(),
            )
            assert cb_k2.status_code == 200
            assert cb_k2.json()["applied"] is True
            assert cb_k2.headers["cache-control"] == "private, no-store"

            # 2. Timestamp window boundaries: +299s/-299s accepted, +301s/-301s rejected (401).
            ts_step = 10
            for offset in (299, -299):
                ts_step += 1
                resp_ok = await h.peer.send_heartbeat(
                    sampled_at=base_sampled + timedelta(seconds=ts_step),
                    timestamp_override=_wall_ts() + offset,
                )
                assert resp_ok.status_code == 200, f"offset={offset}: {resp_ok.text}"
                assert resp_ok.headers["cache-control"] == "private, no-store"

            for offset in (301, -301):
                ts_step += 1
                resp_skew = await h.peer.send_heartbeat(
                    sampled_at=base_sampled + timedelta(seconds=ts_step),
                    timestamp_override=_wall_ts() + offset,
                )
                assert resp_skew.status_code == 401, f"offset={offset}: {resp_skew.text}"
                assert resp_skew.json()["error_code"] == "review_timestamp_skewed"
                assert resp_skew.headers["cache-control"] == "private, no-store"

            # 3. Concurrent replay of identical Nonce (5 concurrent requests -> 1x 200, 4x 401).
            replay_hb_id = f"hb_concurrent_{uuid.uuid4().hex[:12]}"
            replay_payload = {
                "schema_version": "1.2",
                "reviewer_id": h.reviewer_id,
                "instance_id": f"{h.reviewer_id}-1",
                "heartbeat_id": replay_hb_id,
                "sampled_at": (base_sampled + timedelta(seconds=30))
                .isoformat()
                .replace("+00:00", "Z"),
                "capacity": 2,
                "active_count": 0,
                "queue_length": 0,
                "tool_versions": {"reviewer": "1.2.0", "static": "py-rules-v3"},
                "ready": True,
                "reason": "",
                "ruleset_updated_at": None,
            }
            replay_body = canonical_json_bytes(replay_payload)
            replay_headers = build_headers(
                key_id="rev-k1",
                sender=h.reviewer_id,
                private_key=h.reviewer_keys["rev-k1"].private_key,
                method="POST",
                path=HEARTBEAT_PATH,
                body=replay_body,
                timestamp=str(_wall_ts()),
                nonce=generate_nonce(),
            )
            replay_headers["Content-Type"] = "application/json"
            replay_headers["Accept"] = "application/json"
            replay_headers[HEADER_IDEMPOTENCY_KEY] = heartbeat_idempotency_key(
                h.reviewer_id, replay_hb_id
            )
            async with httpx.AsyncClient(
                base_url=h.market.base_url, trust_env=False, timeout=10.0
            ) as client:
                concurrent_resps = await asyncio.gather(
                    *(
                        client.post(HEARTBEAT_PATH, content=replay_body, headers=replay_headers)
                        for _ in range(5)
                    )
                )
            assert sorted(r.status_code for r in concurrent_resps) == [200, 401, 401, 401, 401]
            for r in concurrent_resps:
                assert r.headers["cache-control"] == "private, no-store"
                if r.status_code == 401:
                    assert r.json()["error_code"] == "review_nonce_replayed"
                else:
                    assert r.json()["applied"] is True

            # 4. Redis outage must return 503 without falling back to in-memory nonce cache.
            class _FailingRedis:
                async def set(self, *_: Any, **__: Any) -> bool:
                    raise ConnectionError("simulated redis outage")

            real_redis = h.market.app.state.store.redis
            outage_hb_id = f"hb_outage_{uuid.uuid4().hex[:12]}"
            outage_payload = {
                **replay_payload,
                "heartbeat_id": outage_hb_id,
                "sampled_at": (base_sampled + timedelta(seconds=40))
                .isoformat()
                .replace("+00:00", "Z"),
            }
            outage_body = canonical_json_bytes(outage_payload)
            outage_headers = build_headers(
                key_id="rev-k2",
                sender=h.reviewer_id,
                private_key=h.reviewer_keys["rev-k2"].private_key,
                method="POST",
                path=HEARTBEAT_PATH,
                body=outage_body,
                timestamp=str(_wall_ts()),
                nonce=generate_nonce(),
            )
            outage_headers["Content-Type"] = "application/json"
            outage_headers["Accept"] = "application/json"
            outage_headers[HEADER_IDEMPOTENCY_KEY] = heartbeat_idempotency_key(
                h.reviewer_id, outage_hb_id
            )

            try:
                h.market.app.state.store.redis = _FailingRedis()
                async with httpx.AsyncClient(
                    base_url=h.market.base_url, trust_env=False, timeout=10.0
                ) as client:
                    err_resp = await client.post(
                        HEARTBEAT_PATH, content=outage_body, headers=outage_headers
                    )
                assert err_resp.status_code == 503
                assert err_resp.json()["error_code"] == "external_review_unavailable"
                assert err_resp.headers["cache-control"] == "private, no-store"

                h.market.app.state.store.redis = None
                async with httpx.AsyncClient(
                    base_url=h.market.base_url, trust_env=False, timeout=10.0
                ) as client:
                    none_resp = await client.post(
                        HEARTBEAT_PATH, content=outage_body, headers=outage_headers
                    )
                assert none_resp.status_code == 503
                assert none_resp.json()["error_code"] == "external_review_unavailable"
                assert none_resp.headers["cache-control"] == "private, no-store"
            finally:
                h.market.app.state.store.redis = real_redis

            # After Redis recovers, the unrecorded signed request passes cleanly.
            async with httpx.AsyncClient(
                base_url=h.market.base_url, trust_env=False, timeout=10.0
            ) as client:
                recovered_resp = await client.post(
                    HEARTBEAT_PATH, content=outage_body, headers=outage_headers
                )
            assert recovered_resp.status_code == 200
            assert recovered_resp.json() == {"applied": True, "reason": ""}
            assert recovered_resp.headers["cache-control"] == "private, no-store"

            # 5. Query string (400), max_bytes (413), extra fields / malformed schema (422)
            #    across all 3 internal endpoints with Cache-Control: private, no-store.
            state2 = h.peer.get_request_state(req2["request_id"])
            assert state2 is not None
            dl_query = await h.peer.download_archive(
                state2.request.source.download_path,
                extra_query="?foo=1",
                timestamp_override=_wall_ts(),
            )
            assert dl_query.status_code == 400
            assert dl_query.json()["error_code"] == "unexpected_query"
            assert dl_query.headers["cache-control"] == "private, no-store"

            hb_query = await h.peer.send_heartbeat(
                extra_query="?foo=1",
                sampled_at=base_sampled + timedelta(seconds=50),
                timestamp_override=_wall_ts(),
            )
            assert hb_query.status_code == 400
            assert hb_query.json()["error_code"] == "unexpected_query"
            assert hb_query.headers["cache-control"] == "private, no-store"

            cb_query = await h.peer.send_callback(
                build_progress_report(request=state2.request, sequence=1, now=datetime.now(UTC)),
                request_id=req2["request_id"],
                attempt=1,
                sequence=1,
                extra_query="?foo=1",
                timestamp_override=_wall_ts(),
            )
            assert cb_query.status_code == 400
            assert cb_query.json()["error_code"] == "unexpected_query"
            assert cb_query.headers["cache-control"] == "private, no-store"

            # > heartbeat_max_bytes (1024) -> 413
            oversized_hb = json.dumps(
                {**replay_payload, "heartbeat_id": "hb_" + "x" * 1200}
            ).encode("utf-8")
            assert len(oversized_hb) > 1024
            hb_413 = await h.peer.send_signed_raw(
                "POST",
                HEARTBEAT_PATH,
                oversized_hb,
                idempotency_key=heartbeat_idempotency_key(h.reviewer_id, "hb_big"),
                timestamp_override=_wall_ts(),
            )
            assert hb_413.status_code == 413
            assert hb_413.json()["error_code"] == "external_review_payload_too_large"
            assert hb_413.headers["cache-control"] == "private, no-store"

            # > callback_max_bytes (8192) -> 413
            oversized_cb = canonical_json_bytes(
                {
                    **build_progress_report(
                        request=state2.request, sequence=1, now=datetime.now(UTC)
                    ).model_dump(mode="json"),
                    "padding": "p" * 8500,
                }
            )
            assert len(oversized_cb) > 8192
            cb_413 = await h.peer.send_callback(
                oversized_cb,
                request_id=req2["request_id"],
                attempt=1,
                sequence=1,
                timestamp_override=_wall_ts(),
            )
            assert cb_413.status_code == 413
            assert cb_413.json()["error_code"] == "external_review_payload_too_large"
            assert cb_413.headers["cache-control"] == "private, no-store"

            # Illegal extra field -> 422 ProtocolError
            extra_hb = canonical_json_bytes({**replay_payload, "unexpected_field": True})
            hb_422 = await h.peer.send_signed_raw(
                "POST",
                HEARTBEAT_PATH,
                extra_hb,
                idempotency_key=heartbeat_idempotency_key(h.reviewer_id, replay_hb_id),
                timestamp_override=_wall_ts(),
            )
            assert hb_422.status_code == 422
            assert hb_422.json()["error_code"] == "external_review_payload_invalid"
            assert hb_422.headers["cache-control"] == "private, no-store"

            extra_cb = canonical_json_bytes(
                {
                    **build_progress_report(
                        request=state2.request, sequence=1, now=datetime.now(UTC)
                    ).model_dump(mode="json"),
                    "unexpected_field": "forbid_me",
                }
            )
            assert len(extra_cb) <= 8192
            cb_422 = await h.peer.send_callback(
                extra_cb,
                request_id=req2["request_id"],
                attempt=1,
                sequence=1,
                timestamp_override=_wall_ts(),
            )
            assert cb_422.status_code == 422
            assert cb_422.json()["error_code"] == "external_review_payload_invalid"
            assert cb_422.headers["cache-control"] == "private, no-store"

            # 6. All 5 roles must never see /v1/internal/artifacts/ in /openapi.json.
            for role in ("public", "user", "developer", "admin", "core_admin"):
                async with httpx.AsyncClient(
                    base_url=h.market.base_url,
                    cookies=h.cookies[role],
                    trust_env=False,
                    timeout=10.0,
                ) as role_client:
                    openapi_resp = await role_client.get("/openapi.json")
                    assert openapi_resp.status_code == 200, role
                    paths = openapi_resp.json().get("paths", {})
                    assert not any(path.startswith("/v1/internal/artifacts/") for path in paths), (
                        f"role={role} leaked internal artifact route"
                    )

    asyncio.run(scenario())


def test_e2e_archive_download_authorization_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        wrong_keypair = generate_test_keypair("wrong-k1")
        async with open_e2e_harness(
            tmp_path,
            monkeypatch,
            extra_peer_public_keys={"wrong-reviewer": {"wrong-k1": wrong_keypair.public_pem}},
        ) as h:
            await h.activate_compatible_policy()

            # 1. Publish v1.0.0 so it becomes the plugin's current_artifact_id (base for v2.0.0).
            plugin, art_v1, zip_v1 = await h.register_and_upload(
                version="v1.0.0", main_source="print('v1 base')\n"
            )
            await h.admin_conn.execute(
                "UPDATE market_plugins SET repo_version = 'v1.0.0' WHERE id = $1",
                plugin["id"],
            )
            req_v1 = await h.drive_to_dispatched(art_v1["id"])
            state_v1 = h.peer.get_request_state(req_v1["request_id"])
            assert state_v1 is not None
            cb_v1 = await h.peer.send_callback(
                build_outcome_report("clean_pass", request=state_v1.request, sequence=2),
                request_id=req_v1["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_v1.status_code == 200
            await h.run_jobs_until_idle()

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                appr = await admin_client.post(
                    f"/v1/admin/artifacts/{art_v1['id']}/review-action",
                    json={
                        "action": "manual_approve",
                        "reason": "Publish v1 base",
                        "archive_sha256": art_v1["archive_sha256"],
                        "confirmed": True,
                        "idempotency_key": "approve-v1-base",
                    },
                )
                assert appr.status_code == 200, appr.text
            await h.run_jobs_until_idle()
            v1_pub = await h.worker_repo.get_artifact(art_v1["id"])
            assert v1_pub is not None and v1_pub["publication_status"] == "published"
            assert (
                await h.admin_conn.fetchval(
                    "SELECT current_artifact_id FROM market_plugins WHERE id = $1",
                    plugin["id"],
                )
                == art_v1["id"]
            )

            # 2. Submit v2.0.0 which binds base_source to v1.0.0.
            _, art_v2, zip_v2 = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v2.0.0",
                main_source="print('v2 current')\n",
                existing_plugin_id=plugin["id"],
            )
            req_v2 = await h.drive_to_dispatched(art_v2["id"])
            state_v2 = h.peer.get_request_state(req_v2["request_id"])
            assert state_v2 is not None
            assert state_v2.request.base_source is not None
            assert state_v2.request.base_source.archive_sha256 == art_v1["archive_sha256"]

            # 3. Authorized peer downloads current and bound base archives (200, exact bytes, no download_count).
            curr_dl = await h.peer.download_archive(
                state_v2.request.source.download_path,
                timestamp_override=_wall_ts(),
            )
            assert curr_dl.status_code == 200, curr_dl.text
            assert curr_dl.content == zip_v2
            assert curr_dl.headers["content-length"] == str(len(zip_v2))
            assert curr_dl.headers["x-archive-sha256"] == art_v2["archive_sha256"]
            assert curr_dl.headers["cache-control"] == "private, no-store"

            base_dl = await h.peer.download_archive(
                state_v2.request.base_source.download_path,
                timestamp_override=_wall_ts(),
            )
            assert base_dl.status_code == 200, base_dl.text
            assert base_dl.content == zip_v1
            assert base_dl.headers["content-length"] == str(len(zip_v1))
            assert base_dl.headers["x-archive-sha256"] == art_v1["archive_sha256"]
            assert base_dl.headers["cache-control"] == "private, no-store"

            dl_count = await h.admin_conn.fetchval(
                "SELECT download_count FROM market_plugins WHERE id = $1", plugin["id"]
            )
            assert dl_count == 0

            # 4. Wrong reviewer identity -> 403.
            wrong_path = state_v2.request.source.download_path
            wrong_headers = build_headers(
                key_id="wrong-k1",
                sender="wrong-reviewer",
                private_key=wrong_keypair.private_key,
                method="GET",
                path=wrong_path,
                body=b"",
                timestamp=str(_wall_ts()),
                nonce=generate_nonce(),
            )
            async with httpx.AsyncClient(
                base_url=h.market.base_url, trust_env=False, timeout=10.0
            ) as raw_client:
                wrong_resp = await raw_client.get(wrong_path, headers=wrong_headers)
            assert wrong_resp.status_code == 403
            assert wrong_resp.json()["error_code"] == "external_review_forbidden"
            assert wrong_resp.headers["cache-control"] == "private, no-store"

            # 5. Unbound digest -> 404; missing quarantine object -> 404.
            unbound_resp = await h.peer.download_archive(
                f"/v1/internal/artifacts/review-requests/{req_v2['request_id']}/archives/{'f' * 64}",
                timestamp_override=_wall_ts(),
            )
            assert unbound_resp.status_code == 404
            assert unbound_resp.json()["error_code"] == "external_review_not_found"
            assert unbound_resp.headers["cache-control"] == "private, no-store"

            art_v2_row = await h.worker_repo.get_artifact(art_v2["id"])
            assert art_v2_row is not None
            q_file = tmp_path / "storage" / "quarantine" / art_v2_row["quarantine_key"]
            assert q_file.exists(), f"missing expected quarantine file: {q_file}"
            saved_bytes = q_file.read_bytes()
            q_file.unlink()
            try:
                missing_obj_resp = await h.peer.download_archive(
                    state_v2.request.source.download_path,
                    timestamp_override=_wall_ts(),
                )
                assert missing_obj_resp.status_code == 404
                assert missing_obj_resp.json()["error_code"] == "external_review_not_found"
                assert missing_obj_resp.headers["cache-control"] == "private, no-store"
            finally:
                q_file.write_bytes(saved_bytes)

            # 6a. Expired deadline_at -> 410 (respecting deadline_at >= queue_deadline_at >= queued_at).
            orig_times = await h.admin_conn.fetchrow(
                "SELECT queued_at, queue_deadline_at, deadline_at FROM external_review_requests WHERE request_id = $1",
                req_v2["request_id"],
            )
            assert orig_times is not None
            await h.admin_conn.execute(
                """
                UPDATE external_review_requests
                   SET queued_at = now() - interval '1 hour',
                       queue_deadline_at = now() - interval '10 minutes',
                       deadline_at = now() - interval '5 seconds'
                 WHERE request_id = $1
                """,
                req_v2["request_id"],
            )
            expired_resp = await h.peer.download_archive(
                state_v2.request.source.download_path,
                timestamp_override=_wall_ts(),
            )
            assert expired_resp.status_code == 410
            assert expired_resp.json()["error_code"] == "external_review_expired"
            assert expired_resp.headers["cache-control"] == "private, no-store"

            await h.admin_conn.execute(
                """
                UPDATE external_review_requests
                   SET queued_at = $2,
                       queue_deadline_at = $3,
                       deadline_at = $4
                 WHERE request_id = $1
                """,
                req_v2["request_id"],
                orig_times["queued_at"],
                orig_times["queue_deadline_at"],
                orig_times["deadline_at"],
            )

            # 6b. Superseded request -> 410 (attempt 1 superseded by retryable transient_service_error).
            retry_report = build_outcome_report(
                "transient_service_error",
                request=state_v2.request,
                sequence=2,
                error_code="reviewer_internal_error",
                now=datetime.now(UTC),
            )
            cb_retry = await h.peer.send_callback(
                retry_report,
                request_id=req_v2["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_retry.status_code == 200
            assert cb_retry.json()["applied"] is True

            superseded_dl = await h.peer.download_archive(
                state_v2.request.source.download_path,
                timestamp_override=_wall_ts(),
            )
            assert superseded_dl.status_code == 410
            assert superseded_dl.json()["error_code"] == "external_review_expired"

            # 6c. Attempt 2 dispatched -> active download 200 -> terminal callback -> 410.
            req_v2_attempt2 = await h.drive_to_dispatched(art_v2["id"])
            assert req_v2_attempt2["attempt"] == 2
            state_v2_a2 = h.peer.get_request_state(req_v2_attempt2["request_id"])
            assert state_v2_a2 is not None
            cb_term = await h.peer.send_callback(
                build_outcome_report(
                    "clean_pass",
                    request=state_v2_a2.request,
                    sequence=2,
                    now=datetime.now(UTC),
                ),
                request_id=req_v2_attempt2["request_id"],
                attempt=2,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert cb_term.status_code == 200
            terminal_dl = await h.peer.download_archive(
                state_v2_a2.request.source.download_path,
                timestamp_override=_wall_ts(),
            )
            assert terminal_dl.status_code == 410
            assert terminal_dl.json()["error_code"] == "external_review_expired"

            # 6d. Manually decided (approved/rejected) artifact while active -> immediately 410.
            _, art_v3, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v3.0.0",
                main_source="print('v3 manual reject')\n",
                existing_plugin_id=plugin["id"],
            )
            req_v3 = await h.drive_to_dispatched(art_v3["id"])
            state_v3 = h.peer.get_request_state(req_v3["request_id"])
            assert state_v3 is not None
            assert (
                await h.peer.download_archive(
                    state_v3.request.source.download_path,
                    timestamp_override=_wall_ts(),
                )
            ).status_code == 200

            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                rej = await admin_client.post(
                    f"/v1/admin/artifacts/{art_v3['id']}/reject",
                    json={
                        "reason": "Manual reject closes active download",
                        "idempotency_key": "rej-v3",
                    },
                )
                assert rej.status_code == 200, rej.text

            after_manual_dl = await h.peer.download_archive(
                state_v3.request.source.download_path,
                timestamp_override=_wall_ts(),
            )
            assert after_manual_dl.status_code == 410
            assert after_manual_dl.json()["error_code"] == "external_review_expired"

    asyncio.run(scenario())


def test_e2e_protocol_and_state_machine_races(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        async with open_e2e_harness(tmp_path, monkeypatch) as h:
            await h.activate_compatible_policy()

            # 1. Lost 202 (drop_after_accept 502) -> worker retries with identical raw body & idempotency key.
            h.peer.next_dispatch_responses.append(("drop_after_accept", 502))
            plugin, art_a, _ = await h.register_and_upload(
                version="v1.0.0", main_source="print('lost 202')\n"
            )
            # Precheck -> Diff -> First dispatch (hits 502)
            for _ in range(3):
                await h.worker_runner.run_once(limit=1)

            assert len(h.peer.received_dispatches) == 1
            first_dispatch = h.peer.received_dispatches[0]
            assert first_dispatch["outcome"] == "drop_after_accept_502"
            original_job_id = first_dispatch["external_job_id"]

            dispatch_jobs = [
                j
                for j in await h.worker_repo.list_artifact_jobs(art_a["id"])
                if j["type"] == JobType.EXTERNAL_REVIEW_DISPATCH.value
            ]
            assert len(dispatch_jobs) == 1
            assert dispatch_jobs[0]["status"] == "queued"
            assert dispatch_jobs[0]["attempts"] == 1

            # Advance available_at so worker retries immediately without sleeping.
            await h.admin_conn.execute(
                "UPDATE artifact_jobs SET available_at = now() - interval '1 second' WHERE id = $1",
                dispatch_jobs[0]["id"],
            )
            await h.worker_runner.run_once(limit=1)

            assert len(h.peer.received_dispatches) == 2
            replay_dispatch = h.peer.received_dispatches[1]
            assert replay_dispatch["outcome"] == "accepted_replay_202"
            assert replay_dispatch["external_job_id"] == original_job_id
            assert replay_dispatch["body_sha256"] == first_dispatch["body_sha256"]
            assert replay_dispatch["raw_body"] == first_dispatch["raw_body"]
            assert replay_dispatch["idempotency_key"] == first_dispatch["idempotency_key"]
            assert (
                replay_dispatch["headers"]["x-review-nonce"]
                != first_dispatch["headers"]["x-review-nonce"]
            )
            a_reqs = await h.worker_repo.list_external_review_requests(art_a["id"])
            assert len(a_reqs) == 1
            assert a_reqs[0]["external_job_id"] == original_job_id
            assert a_reqs[0]["phase"] == "queued"

            # Close art_a cleanly.
            await h.peer.send_callback(
                build_outcome_report(
                    "clean_pass",
                    request=h.peer.get_request_state(a_reqs[0]["request_id"]).request,
                    sequence=2,
                    now=datetime.now(UTC),
                ),
                request_id=a_reqs[0]["request_id"],
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            await h.run_jobs_until_idle()

            # 2. Callback arrives BEFORE 202 (callback_before_202 hook) -> no phase regression, 1 route_review.
            h.peer.next_dispatch_responses.append(
                (
                    "callback_before_202",
                    lambda req: build_outcome_report(
                        "clean_pass",
                        request=req,
                        sequence=2,
                        now=datetime.now(UTC),
                    ),
                )
            )
            _, art_b, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v2.0.0",
                main_source="print('cb before 202')\n",
                existing_plugin_id=plugin["id"],
            )
            for _ in range(3):
                await h.worker_runner.run_once(limit=1)

            b_reqs = await h.worker_repo.list_external_review_requests(art_b["id"])
            assert len(b_reqs) == 1
            assert b_reqs[0]["request_state"] == "terminal"
            assert b_reqs[0]["phase"] == "completed"
            assert b_reqs[0]["last_sequence"] == 2
            b_route_jobs = [
                j
                for j in await h.worker_repo.list_artifact_jobs(art_b["id"])
                if j["type"] == JobType.ROUTE_REVIEW.value
            ]
            assert len(b_route_jobs) == 1
            await h.run_jobs_until_idle()

            # 3. Sequence conflict (409), identical replay (200 applied:false), out_of_order (200 applied:false),
            #    plus concurrent reconcile vs HTTP terminal callback.
            _, art_c, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v3.0.0",
                main_source="print('seq & race')\n",
                existing_plugin_id=plugin["id"],
            )
            req_c = await h.drive_to_dispatched(art_c["id"])
            req_c_id = req_c["request_id"]
            state_c = h.peer.get_request_state(req_c_id)
            assert state_c is not None

            seq1_report = build_progress_report(
                request=state_c.request,
                sequence=1,
                phase="running",
                message="step 1",
                now=datetime.now(UTC),
            )
            seq1_resp = await h.peer.send_callback(
                seq1_report,
                request_id=req_c_id,
                attempt=1,
                sequence=1,
                timestamp_override=_wall_ts(),
            )
            assert seq1_resp.status_code == 200
            assert seq1_resp.json() == {
                "applied": True,
                "reason": "",
                "last_applied_sequence": 1,
            }

            # Same sequence, different body -> 409
            seq1_tampered = build_progress_report(
                request=state_c.request,
                sequence=1,
                phase="running",
                message="tampered step 1",
                now=datetime.now(UTC),
            )
            seq1_conflict = await h.peer.send_callback(
                seq1_tampered,
                request_id=req_c_id,
                attempt=1,
                sequence=1,
                timestamp_override=_wall_ts(),
            )
            assert seq1_conflict.status_code == 409
            assert seq1_conflict.json()["error_code"] == "external_review_conflict"
            assert seq1_conflict.headers["cache-control"] == "private, no-store"

            # Same sequence, identical body -> 200 applied:false (duplicate_in_progress)
            seq1_replay = await h.peer.send_callback(
                seq1_report,
                request_id=req_c_id,
                attempt=1,
                sequence=1,
                timestamp_override=_wall_ts(),
            )
            assert seq1_replay.status_code == 200
            assert seq1_replay.json()["applied"] is False
            assert seq1_replay.json()["reason"] == "duplicate_in_progress"
            assert seq1_replay.json()["last_applied_sequence"] == 1

            # Advance to sequence=3, then send out-of-order sequence=2 -> 200 applied:false (out_of_order)
            seq3_resp = await h.peer.send_callback(
                build_progress_report(
                    request=state_c.request,
                    sequence=3,
                    phase="running",
                    message="step 3",
                    now=datetime.now(UTC),
                ),
                request_id=req_c_id,
                attempt=1,
                sequence=3,
                timestamp_override=_wall_ts(),
            )
            assert seq3_resp.status_code == 200
            assert seq3_resp.json()["last_applied_sequence"] == 3

            seq2_ooo = await h.peer.send_callback(
                build_progress_report(
                    request=state_c.request,
                    sequence=2,
                    phase="running",
                    message="late step 2",
                    now=datetime.now(UTC),
                ),
                request_id=req_c_id,
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert seq2_ooo.status_code == 200
            assert seq2_ooo.json() == {
                "applied": False,
                "reason": "out_of_order",
                "last_applied_sequence": 3,
            }

            # 4. Concurrent external_review_reconcile vs HTTP terminal callback -> 1 route_review job.
            terminal_c = build_outcome_report(
                "clean_pass",
                request=state_c.request,
                sequence=4,
                now=datetime.now(UTC),
            )
            h.peer.set_report(req_c_id, terminal_c)
            await h.admin_conn.execute(
                "UPDATE external_review_requests SET next_reconcile_at = now() - interval '5 seconds' WHERE request_id = $1",
                req_c_id,
            )

            _, race_cb_resp = await asyncio.gather(
                h.worker_runner.run_once(limit=4),
                h.peer.send_callback(
                    terminal_c,
                    request_id=req_c_id,
                    attempt=1,
                    sequence=4,
                    timestamp_override=_wall_ts(),
                ),
            )
            assert race_cb_resp.status_code == 200
            final_c = await h.worker_repo.get_external_review_request(req_c_id)
            assert final_c is not None
            assert final_c["request_state"] == "terminal"
            assert final_c["phase"] == "completed"
            assert final_c["last_sequence"] == 4
            c_reports = await h.worker_repo.list_external_review_reports(req_c_id)
            assert [r["sequence"] for r in c_reports] == [1, 3, 4]
            c_route_jobs = [
                j
                for j in await h.worker_repo.list_artifact_jobs(art_c["id"])
                if j["type"] == JobType.ROUTE_REVIEW.value
            ]
            assert len(c_route_jobs) == 1
            await h.run_jobs_until_idle()

            # 5. Worker restart recovery: persisted pending_dispatch request without job ->
            #    new ArtifactJobRunner.review_orchestrator.reconcile() restores dispatch job cleanly.
            _, art_d, _ = await h.register_and_upload(
                plugin_name=PLUGIN_NAME,
                version="v4.0.0",
                main_source="print('restart recovery')\n",
                existing_plugin_id=plugin["id"],
            )
            # Run precheck + diff_graph (which registers pending_dispatch + dispatch job).
            await h.worker_runner.run_once(limit=1)
            await h.worker_runner.run_once(limit=1)

            pre_restart_reqs = await h.worker_repo.list_external_review_requests(art_d["id"])
            assert len(pre_restart_reqs) == 1
            assert pre_restart_reqs[0]["phase"] == "pending_dispatch"
            req_d_id = pre_restart_reqs[0]["request_id"]

            await h.admin_conn.execute(
                "DELETE FROM artifact_jobs WHERE artifact_id = $1 AND type = 'external_review_dispatch'",
                art_d["id"],
            )
            assert not any(
                j["type"] == JobType.EXTERNAL_REVIEW_DISPATCH.value
                for j in await h.worker_repo.list_artifact_jobs(art_d["id"])
            )

            restarted_runner = h.new_runner()
            try:
                orch_res = await restarted_runner.review_orchestrator.reconcile(art_d["id"])
                assert len(orch_res.enqueued_job_ids) == 1
                after_restart_reqs = await h.worker_repo.list_external_review_requests(art_d["id"])
                assert len(after_restart_reqs) == 1
                assert after_restart_reqs[0]["request_id"] == req_d_id
                assert after_restart_reqs[0]["attempt"] == 1

                await restarted_runner.run_once(limit=1)
                dispatched_d = await h.worker_repo.get_external_review_request(req_d_id)
                assert dispatched_d is not None and dispatched_d["phase"] == "queued"
            finally:
                await restarted_runner.close()

            # 6. Manual approval vs late terminal callback:
            #    download immediately becomes 410, late callback returns 200 applied:false (manual_decided),
            #    no decision overwrite, no extra outbox notification, no extra route_review job.
            state_d = h.peer.get_request_state(req_d_id)
            assert state_d is not None
            async with httpx.AsyncClient(
                base_url=h.market.base_url,
                cookies=h.cookies["admin"],
                trust_env=False,
                timeout=10.0,
            ) as admin_client:
                manual_resp = await admin_client.post(
                    f"/v1/admin/artifacts/{art_d['id']}/review-action",
                    json={
                        "action": "manual_approve",
                        "reason": "Manual approve supersedes external review",
                        "archive_sha256": art_d["archive_sha256"],
                        "confirmed": True,
                        "idempotency_key": "manual-approve-race-d",
                    },
                )
                assert manual_resp.status_code == 200, manual_resp.text
                assert manual_resp.json()["artifact"]["review_status"] == "approved"

            dl_after_manual = await h.peer.download_archive(
                state_d.request.source.download_path,
                timestamp_override=_wall_ts(),
            )
            assert dl_after_manual.status_code == 410
            assert dl_after_manual.json()["error_code"] == "external_review_expired"

            outbox_before = await h.admin_conn.fetchval(
                "SELECT count(*) FROM outbox_events WHERE aggregate_id = $1",
                art_d["id"],
            )
            route_before = await h.admin_conn.fetchval(
                "SELECT count(*) FROM artifact_jobs WHERE artifact_id = $1 AND type = 'route_review'",
                art_d["id"],
            )

            late_critical = build_outcome_report(
                "deterministic_critical",
                request=state_d.request,
                sequence=2,
                now=datetime.now(UTC),
            )
            late_cb = await h.peer.send_callback(
                late_critical,
                request_id=req_d_id,
                attempt=1,
                sequence=2,
                timestamp_override=_wall_ts(),
            )
            assert late_cb.status_code == 200
            assert late_cb.json() == {"applied": False, "reason": "manual_decided"}
            assert late_cb.headers["cache-control"] == "private, no-store"

            final_art_d = await h.worker_repo.get_artifact(art_d["id"])
            assert final_art_d is not None and final_art_d["review_status"] == "approved"
            assert await h.worker_repo.list_external_review_reports(req_d_id) == []
            assert (
                await h.admin_conn.fetchval(
                    "SELECT count(*) FROM outbox_events WHERE aggregate_id = $1",
                    art_d["id"],
                )
                == outbox_before
            )
            assert (
                await h.admin_conn.fetchval(
                    "SELECT count(*) FROM artifact_jobs WHERE artifact_id = $1 AND type = 'route_review'",
                    art_d["id"],
                )
                == route_before
            )

    asyncio.run(scenario())
