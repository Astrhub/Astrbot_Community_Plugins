"""Owner re-review through HTTP, PostgreSQL, encrypted OAuth credentials and real quarantine files."""

import asyncio
import hashlib
import io
import secrets
import uuid
import zipfile
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping

import asyncpg
import httpx
import pytest

from fastapi import FastAPI
from app.artifacts.archive import ArchivePrechecker
from app.artifacts.github_source import GithubSourceClient, ResolvedGithubSource
from app.artifacts.jobs import ArtifactJobRunner
from app.artifacts.models import new_domain_id
from app.artifacts.notifications import ArtifactNotificationDispatcher
from app.artifacts.repository import PgArtifactRepository
from app.artifacts.service import ArtifactService, ArtifactServiceError
from app.artifacts.storage import LocalArtifactStorage, build_quarantine_key
from app.artifacts.author_rereview_store import quota_retry_after
from app.config import Settings, load_settings
from app.git_sources.credentials import CredentialStore
from app.git_sources.models import OAuthTokenSet
from app.git_sources.registry import get_provider_adapter
from app.github_authorization import GithubRepositoryAccess
from app.main import create_app
from app.store import PgRedisMarketStore
from test_advanced_artifact_postgres import _configure_json_codec, pg_connection, seed_market
from test_artifact_pipeline import _activate_compatible_policy, byte_stream
from tests.support.services import isolated_database

pytestmark = pytest.mark.integration


class Upstream:
    """Serve provider HTTP responses without substituting the permission or source resolvers."""

    def __init__(self, name: str, provider: str, number: int) -> None:
        self.name = name
        self.provider = provider
        self.repo = f"https://{provider}.com/alice/{name}"
        self.repository_id = number
        self.head = "a" * 40
        self.owner_id = 100
        self.downloads = 0
        self.requests: list[str] = []
        self.on_download: Callable[[], Awaitable[None]] | None = None
        self.archive = self.zip("v1.0.0")

    def zip(
        self,
        version: str,
        *,
        source: str = "VALUE = 1\n",
        comment: bytes = b"",
        wrapped: bool = True,
    ) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            for filename, contents in {
                "metadata.yaml": f"name: {self.name}\nversion: {version}\nrepo: {self.repo}\nauthor: alice\ndesc: demo\n",
                "main.py": source,
            }.items():
                archive.writestr(
                    zipfile.ZipInfo(f"source/{filename}" if wrapped else filename), contents
                )
            archive.comment = comment
        return buf.getvalue()

    async def respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append(path)
        if path.endswith(self.name):
            return httpx.Response(
                200,
                json={
                    "id": self.repository_id,
                    "name": self.name,
                    "full_name": f"alice/{self.name}",
                    "owner": {"id": self.owner_id, "login": "alice", "type": "User"},
                    "permissions": {"push": True},
                    "private": False,
                    "archived": False,
                    "default_branch": "trunk",
                },
            )
        if path.endswith("/commits/trunk"):
            assert (
                "authorization" not in request.headers and "access_token" not in request.url.params
            )
            return httpx.Response(200, json={"sha": self.head})
        if path.endswith((f"/zip/{self.head}", f"/archive/{self.head}.zip")):
            assert (
                "authorization" not in request.headers and "access_token" not in request.url.params
            )
            self.downloads += 1
            if self.on_download:
                await self.on_download()
            return httpx.Response(200, content=self.archive)
        raise AssertionError(f"Unexpected provider request: {path}")


class Market:
    db: asyncpg.Connection
    store: PgRedisMarketStore
    settings: Settings
    sessions: dict[str, str]
    origins: dict[str, Upstream]
    repo: PgArtifactRepository
    storage: LocalArtifactStorage
    checker: ArchivePrechecker
    app: FastAPI
    client: httpx.AsyncClient
    service: ArtifactService

    async def require_artifact(self, artifact_id: str) -> dict[str, Any]:
        artifact = await self.repo.get_artifact(artifact_id)
        assert artifact is not None
        return artifact

    async def require_artifact_by_sha(self, plugin_id: str, archive_sha256: str) -> dict[str, Any]:
        artifact = await self.repo.get_artifact_by_sha(plugin_id, archive_sha256)
        assert artifact is not None
        return artifact

    async def require_plugin(self, plugin_id: str) -> dict[str, Any]:
        plugin = await self.store.get_plugin(plugin_id)
        assert plugin is not None
        return plugin

    async def require_user(self, user_id: str) -> dict[str, Any]:
        user = await self.store.get_user_by_id(user_id)
        assert user is not None
        return user

    async def add(
        self,
        provider: str = "github",
        *,
        bind: bool = True,
        source_type: str | None = None,
        source_ref: str | None = None,
        source_commit_sha: str | None = None,
    ) -> tuple[Upstream, str]:
        number = len(self.origins) + 20
        name = f"astrbot_plugin_source_{number}"
        origin = Upstream(name, provider, number)
        self.origins[name] = origin
        plugin_id = f"plugin-{number}"
        await self.db.execute(
            """INSERT INTO market_plugins (id,name,display_name,desc_text,author,repo,owner_user_id,
                      owner_github_login,status,repo_version,repo_external_id,normalized_repo,repo_provider,metadata)
               VALUES ($1,$2,$2,'demo','alice',$3,'owner-1','alice','listed','v1.0.0',$4,$3,$5,$6::jsonb)""",
            plugin_id,
            name,
            origin.repo,
            str(number),
            provider,
            {"cdn_enabled": True, "cdn_generation": 7},
        )
        proof = {
            "id": str(number),
            "owner_id": "100",
            "user_id": "owner-1",
            "plugin_owner_user_id": "owner-1",
            "repo": origin.repo,
            "normalized_repo": origin.repo,
            "provider": provider,
            "github_user_id" if provider == "github" else "provider_user_id": "100",
        }
        if bind:
            binding = await self.store.upsert_git_repository_binding(
                "owner-1",
                normalized_repo=origin.repo,
                repo_url=origin.repo,
                provider=provider,
                repo_external_id=str(number),
                owner_id="100",
            )
            proof["binding_generation"] = binding["binding_generation"]
        await self.db.execute(
            """INSERT INTO plugin_cdn_subscriptions (plugin_id, "authorization", generation, requested_version, state)
                VALUES ($1,$2::jsonb,7,'1.0.0','submitted')""",
            plugin_id,
            proof,
        )
        old_id = new_domain_id("artifact")
        old = await self.storage.put_quarantine(
            byte_stream(origin.zip("v1.0.0", source="OLD = 1\n", wrapped=source_type != "upload")),
            build_quarantine_key(old_id),
            65536,
        )
        resolved_source_type = (
            source_type
            if source_type is not None
            else ("github" if provider == "github" else "git")
        )
        if resolved_source_type in {"github", "git"}:
            resolved_source_ref = "trunk" if source_ref is None else source_ref
            resolved_commit_sha = origin.head if source_commit_sha is None else source_commit_sha
        else:
            resolved_source_ref = "" if source_ref is None else source_ref
            resolved_commit_sha = "" if source_commit_sha is None else source_commit_sha
        await self.repo.create_artifact(
            {
                "id": old_id,
                "plugin_id": plugin_id,
                "source_type": resolved_source_type,
                "source_repo": origin.repo,
                "source_ref": resolved_source_ref,
                "source_commit_sha": resolved_commit_sha,
                "version": "v1.0.0",
                "normalized_version": "1.0.0",
                "archive_sha256": old.sha256,
                "size_bytes": old.size_bytes,
                "quarantine_key": old.key,
                "submitted_by": "owner-1",
            }
        )
        await self.db.execute(
            "UPDATE plugin_artifacts SET review_status='processing_failed' WHERE id=$1", old_id
        )
        return origin, old_id

    async def call(
        self,
        artifact: str,
        *,
        key: uuid.UUID | None = None,
        actor: str | None = "owner-1",
        extra: Mapping[str, object] | None = None,
        query: str = "",
    ) -> httpx.Response:
        headers = (
            {"cookie": f"{self.settings.session_cookie_name}={self.sessions[actor]}"}
            if actor
            else {}
        )
        return await self.client.post(
            f"/v1/artifacts/{artifact}/author-rereview{query}",
            headers=headers,
            json={"idempotency_key": str(key or uuid.uuid4()), **(extra or {})},
        )

    async def transport(self, request: httpx.Request) -> httpx.Response:
        for segment in request.url.path.split("/"):
            if segment in self.origins:
                return await self.origins[segment].respond(request)
        raise AssertionError(request.url.path)


@asynccontextmanager
async def market(root: Path) -> AsyncIterator[Market]:
    m = Market()
    async with (
        isolated_database() as url,
        pg_connection(url) as db,
        asyncpg.create_pool(url, min_size=1, max_size=4, init=_configure_json_codec) as pool,
    ):
        m.db = db
        await _configure_json_codec(m.db)
        await seed_market(m.db)
        m.store = PgRedisMarketStore(url, "redis://unused", 3600)
        m.store.pool = pool
        m.settings = load_settings(
            {
                "APP_ENV_FILE": "/dev/null",
                "OAUTH_CREDENTIAL_KEY": secrets.token_hex(32),
                "ARTIFACT_AUTHORIZATION_TOKEN": secrets.token_hex(32),
                "WEB_URL": "https://market.example.test",
                "EMAIL_PROVIDER": "smtp",
                "SMTP_HOST": "smtp.example.test",
                "SMTP_FROM": "market@example.test",
            }
        )
        m.sessions = {
            uid: (await m.store.create_session(uid))["token"] for uid in ("owner-1", "reviewer-1")
        }
        # Only the optional Redis credential cache misses; OAuth is resolved from PostgreSQL.
        m.store.get_github_authorization = AsyncMock(return_value=None)
        for provider in ("github", "gitea"):
            credential = await CredentialStore(
                m.store, m.settings.oauth_credential_key
            ).save_token_set(
                user_id="owner-1",
                token_set=OAuthTokenSet(provider, secrets.token_hex(20), provider_user_id="100"),
            )
            await m.store.upsert_oauth_identity(
                "owner-1",
                provider=provider,
                instance_url=f"https://{provider}.com",
                provider_user_id="100",
                provider_login="alice",
                credential_ref=credential,
            )
        m.origins = {}
        transport = httpx.MockTransport(m.transport)
        m.repo = PgArtifactRepository(m.store)
        m.storage = LocalArtifactStorage(root, "https://market.example.test/packages")
        m.checker = ArchivePrechecker(m.settings.artifacts)
        app = create_app(m.settings, store=m.store)
        m.app = app
        app.state.github_access_factory = partial(GithubRepositoryAccess, transport=transport)
        app.state.git_provider_adapter_factory = partial(get_provider_adapter, transport=transport)
        async with (
            httpx.AsyncClient(transport=transport) as api,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url=m.settings.web_url,
            ) as m.client,
        ):
            github = GithubSourceClient(client=api)
            await github.archive_client.aclose()
            github.archive_client = httpx.AsyncClient(transport=transport)
            m.service = ArtifactService(
                repository=m.repo, storage=m.storage, github=github, max_upload_bytes=65536
            )
            app.state.artifact_runtime = SimpleNamespace(
                available=True,
                service=m.service,
                repository=m.repo,
                config=m.settings.artifacts,
                storage=m.storage,
            )
            try:
                yield m
            finally:
                await m.service.close()


def test_rereview_accepts_case_only_difference_and_rejects_another_name(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add()
            await m.db.execute(
                "UPDATE market_plugins SET name='astrbot_plugin_other' WHERE repo=$1", origin.repo
            )
            mismatch = await m.call(old)
            assert mismatch.status_code == 400, mismatch.text
            assert mismatch.json()["code"] == "plugin_name_changed"

            legacy_name = origin.name.replace("source", "Source")
            await m.db.execute(
                "UPDATE market_plugins SET name=$1 WHERE repo=$2", legacy_name, origin.repo
            )
            response = await m.call(old)
            assert response.status_code == 202, response.text
            assert (
                await m.db.fetchval("SELECT name FROM market_plugins WHERE repo=$1", origin.repo)
                == legacy_name
            )

    asyncio.run(run())


@pytest.mark.parametrize(
    "provider,version,admin,token_free_context",
    [
        ("github", "v2.0.0", False, False),
        ("gitea", "v1.0.0", True, False),
        ("gitea", "v1.0.0", False, True),
    ],
)
def test_default_branch_zip_replaces_only_the_target(
    tmp_path, monkeypatch, provider, version, admin, token_free_context
):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add(provider, bind=provider != "github")
            if token_free_context:
                from app.cdn import verify_subscription

                async def verify(*args, **kwargs):
                    actor, context = await verify_subscription(*args, **kwargs)
                    return actor, {k: context[k] for k in ("adapter", "ref", "proof")}

                monkeypatch.setattr("app.artifacts.author_rereview.verify_subscription", verify)
            await m.db.execute(
                "UPDATE market_plugins SET status='pending' WHERE repo=$1", origin.repo
            )
            await m.db.execute(
                "UPDATE plugin_cdn_subscriptions SET state='blocked',last_error_code='invalid_zip'"
            )
            if admin:
                await m.db.execute("UPDATE market_users SET role='admin' WHERE id='owner-1'")
                await m.db.execute(
                    "UPDATE market_plugins SET metadata=metadata || '{\"cdn_whitelist\":true}'::jsonb"
                )
            else:
                await m.db.execute(
                    "UPDATE market_plugins SET repo_external_id='' WHERE repo=$1", origin.repo
                )
            origin.archive = origin.zip(version, source="NEW = 2\n")
            old_run = await m.repo.create_review_run(
                {"artifact_id": old, "type": "static", "status": "running"}
            )
            await m.repo.enqueue_job(
                {"artifact_id": old, "type": "diff_graph", "idempotency_key": "old-job"}
            )
            (leased,) = await m.repo.claim_jobs("late", 1, 60)
            key = uuid.uuid4()
            response = await m.call(old, key=key)
            assert response.status_code == 202, response.text
            assert response.headers["cache-control"] == "private, no-store"
            result = response.json()
            assert (
                result["outcome"] == "new_candidate"
                and result["previous_normalized_version"] == "1.0.0"
            )
            assert (
                result["normalized_version"] == version[1:]
                and result["source_commit_sha"] == origin.head
            )
            candidate = await m.require_artifact(result["artifact_id"])
            plugin = await m.require_plugin(candidate["plugin_id"])
            assert (
                plugin["repo_version"] == plugin["version"] == version
                and plugin["status"] == "pending"
            )
            subscription = await m.db.fetchrow(
                "SELECT * FROM plugin_cdn_subscriptions WHERE plugin_id=$1", candidate["plugin_id"]
            )
            assert subscription is not None
            assert (
                subscription["requested_version"],
                subscription["state"],
                subscription["artifact_id"],
            ) == (version[1:], "submitted", candidate["id"])
            snapshot = candidate["submitted_by_snapshot"]["review_snapshot"]
            assert snapshot["package_version"] == snapshot["observed_version"] == version
            assert (
                snapshot["source_target"]["kind"] == "default_branch"
                and snapshot["source_target"]["ref"] == "trunk"
            )
            assert snapshot["source_target"]["commit_sha"] == origin.head
            assert snapshot["source_target"]["repo_external_id"] == str(origin.repository_id)
            assert (
                snapshot["archive_sha256"]
                == hashlib.sha256(origin.archive).hexdigest()
                == candidate["archive_sha256"]
            )
            path = tmp_path / "received.zip"
            await m.storage.download_quarantine(candidate["quarantine_key"], path)
            assert path.read_bytes() == origin.archive
            assert (
                candidate["supersedes_artifact_id"] == old and candidate["base_artifact_id"] is None
            )
            assert candidate["review_coverage"] == {} and not await m.repo.list_review_runs(
                candidate["id"]
            )
            assert (await m.require_artifact(old))["review_status"] == "withdrawn"
            assert not await m.repo.complete_job(leased["id"], "late")
            assert not await m.repo.complete_review_run(old_run["id"], {"status": "succeeded"})
            with pytest.raises(ValueError, match="artifact_not_reviewable"):
                await m.repo.create_review_run({"artifact_id": old, "type": "static"})
            with pytest.raises(ValueError, match="artifact_not_reviewable"):
                await m.repo.enqueue_job(
                    {"artifact_id": old, "type": "diff_graph", "idempotency_key": "late"}
                )
            with pytest.raises(ValueError, match="artifact_not_reviewable"):
                await m.repo.review_action(
                    old,
                    action="manual_approve",
                    actor={"id": "reviewer-1", "role": "admin"},
                    reason="late",
                    archive_sha256=(await m.require_artifact(old))["archive_sha256"],
                    confirmed=True,
                    idempotency_key="late-approval",
                )
            assert [j["type"] for j in await m.repo.list_artifact_jobs(candidate["id"])] == [
                "precheck"
            ]
            assert (await m.call(old, key=key)).json() == result and origin.downloads == 1
            assert all("releases" not in p for p in origin.requests)
            assert (
                await m.db.fetchval(
                    "SELECT count(*) FROM review_decisions WHERE action='author_rereview'"
                )
                == 2
            )
            await _activate_compatible_policy(m.repo)
            runner = ArtifactJobRunner(
                repository=m.repo,
                storage=m.storage,
                prechecker=m.checker,
                worker_id="author-test",
                lease_seconds=60,
                poll_seconds=1,
            )
            assert await runner.run_once() == 1
            assert (await m.require_artifact(candidate["id"]))["review_status"] == "scanning"
            assert (await m.repo.list_review_runs(candidate["id"]))[0]["type"] == "precheck"

    asyncio.run(run())


def test_same_tree_is_not_a_zip_or_commit_identity(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add()

            async def submit(target, outcome):
                response = await m.call(target)
                assert response.status_code == 202, response.text
                assert response.json()["outcome"] == outcome
                return await m.require_artifact(response.json()["artifact_id"])

            a = await submit(old, "new_candidate")
            merged = await submit(a["id"], "merged")
            assert merged["id"] == a["id"] and len(await m.repo.list_artifact_jobs(a["id"])) == 1
            origin.archive = origin.zip("v1.0.0", comment=b"different ZIP; same source tree")
            b = await submit(a["id"], "new_candidate")
            assert (
                b["archive_sha256"] != a["archive_sha256"]
                and b["quarantine_key"] != a["quarantine_key"]
            )
            assert (
                b["submitted_by_snapshot"]["author_rereview"]["tree_sha256"]
                == a["submitted_by_snapshot"]["author_rereview"]["tree_sha256"]
            )
            origin.head = "b" * 40
            c = await submit(b["id"], "rescanned")
            assert c["id"] != b["id"] and c["archive_root_id"] == b["id"]
            assert (
                c["archive_sha256"] == b["archive_sha256"]
                and c["quarantine_key"] == b["quarantine_key"]
            )
            assert c["source_commit_sha"] == origin.head != b["source_commit_sha"]
            assert c["submitted_by_snapshot"]["review_snapshot"]["source_commit_sha"] == origin.head
            await m.db.execute(
                "UPDATE plugin_artifacts SET review_status='changes_requested' WHERE id=$1", c["id"]
            )
            d = await submit(c["id"], "rescanned")
            assert d["archive_root_id"] == b["id"] and not await m.repo.list_review_runs(d["id"])
            assert (await m.require_artifact_by_sha(d["plugin_id"], d["archive_sha256"]))[
                "id"
            ] == b["id"]
            assert (
                await m.db.fetchval("SELECT count(DISTINCT quarantine_key) FROM plugin_artifacts")
                == 3
            )
            assert len(list(m.storage.quarantine_root.rglob("source.zip"))) == 3
            # Ordinary submissions resolve a review by provenance, not merely the shared ZIP hash.
            plugin = await m.require_plugin(d["plugin_id"])
            user = await m.require_user("owner-1")
            user["_repository_authorization"] = d["submitted_by_snapshot"][
                "repository_authorization"
            ]

            async def ordinary(commit):
                source = ResolvedGithubSource(origin.repo, "alice", origin.name, "trunk", commit)
                return await m.service.submit_github(
                    plugin=plugin, user=user, source_ref="trunk", resolved_source=source
                )

            assert (await ordinary(origin.head))["id"] == d["id"]
            origin.head = "c" * 40
            with pytest.raises(ArtifactServiceError, match="相同 ZIP"):
                await ordinary(origin.head)
            assert len(list(m.storage.quarantine_root.rglob("source.zip"))) == 3

    asyncio.run(run())


def test_concurrent_owner_quota_is_shared_and_spans_the_hour(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            plugins = [await m.add() for _ in range(6)]
            responses = await asyncio.gather(*(m.call(target) for _, target in plugins))
            assert sorted(r.status_code for r in responses) == [202] * 5 + [429]
            assert sum(origin.downloads for origin, _ in plugins) == 5
            idx = next(i for i, r in enumerate(responses) if r.status_code == 429)
            origin, target = plugins[idx]
            assert 1 <= int(responses[idx].headers["Retry-After"]) <= 3600
            await m.db.execute(
                "UPDATE author_rereview_requests SET started_at='2026-12-09 09:59:59+00'"
            )
            at = await m.db.fetchval("SELECT '2026-12-09 10:00:01+00'::timestamptz")
            assert await quota_retry_after(m.db, "owner-1", at) == 3598
            at = await m.db.fetchval("SELECT '2026-12-09 10:59:59+00'::timestamptz")
            assert await quota_retry_after(m.db, "owner-1", at) is None
            await m.db.execute("UPDATE author_rereview_requests SET started_at=now()")
            await m.db.execute(
                "UPDATE author_rereview_requests SET started_at=now()-interval '3600 seconds' WHERE id=(SELECT min(id) FROM author_rereview_requests)"
            )
            assert (await m.call(target)).status_code == 202 and origin.downloads == 1

    asyncio.run(run())


def test_inflight_collision_and_manual_approval_during_download(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add()
            previous = await m.require_artifact(old)
            entered, release = asyncio.Event(), asyncio.Event()

            async def barrier():
                entered.set()
                await release.wait()

            origin.on_download = barrier
            key = uuid.uuid4()
            request = asyncio.create_task(m.call(old, key=key))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                for replay in (key, uuid.uuid4()):
                    other = await m.call(old, key=replay)
                    assert (
                        other.status_code == 409 and other.json()["code"] == "rereview_in_progress"
                    )
                await m.db.execute(
                    "UPDATE plugin_artifacts SET tree_sha256=$2 WHERE id=$1", old, "d" * 64
                )
                await m.repo.review_action(
                    old,
                    action="manual_approve",
                    actor={"role": "admin", "id": "reviewer-1"},
                    archive_sha256=previous["archive_sha256"],
                    confirmed=True,
                    reason="reviewed before replacement",
                    idempotency_key="first-approval",
                )
            finally:
                release.set()
                response = await request
            assert (
                response.status_code == 409 and response.json()["code"] == "rereview_target_changed"
            )
            assert (await m.require_artifact(old))["review_status"] == "approved"
            assert [job["type"] for job in await m.repo.list_artifact_jobs(old)] == ["publish"]
            assert len(list(m.storage.quarantine_root.rglob("source.zip"))) == 1
            assert await m.db.fetchval("SELECT state FROM author_rereview_requests") == "failed"

    asyncio.run(run())


def test_failed_download_and_revoked_consent_preserve_target(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add()
            before = await m.require_artifact(old)
            origin.archive = b"invalid ZIP"
            failed = await m.call(old)
            assert failed.status_code == 400 and failed.json()["code"] == "invalid_zip"
            assert await m.require_artifact(old) == before
            origin.archive = origin.zip("v2")

            async def revoke():
                await m.db.execute("UPDATE market_git_repository_bindings SET revoked_at=now()")

            origin.on_download = revoke
            revoked = await m.call(old)
            assert revoked.status_code == 403 and revoked.json()["code"] == "git_binding_changed"
            assert (await m.require_artifact(old))["review_status"] == before["review_status"]
            assert not await m.repo.list_review_decisions(old)
            assert await m.db.fetchval("SELECT count(*) FROM outbox_events") == 0
            assert len(list(m.storage.quarantine_root.rglob("source.zip"))) == 1

    asyncio.run(run())


def test_quarantine_readback_must_match_observed_zip(tmp_path, monkeypatch):
    async def run():
        async with market(tmp_path) as m:
            _, target = await m.add()
            download = m.storage.download_quarantine

            async def corrupt(key, path):
                stored = await download(key, path)
                with path.open("r+b") as stream:
                    stream.write(b"!")
                return stored

            monkeypatch.setattr(m.storage, "download_quarantine", corrupt)
            response = await m.call(target)
            assert response.json()["code"] == "sha256_mismatch"
            assert (await m.require_artifact(target))["review_status"] == "processing_failed"
            assert len(list(m.storage.quarantine_root.rglob("source.zip"))) == 1

    asyncio.run(run())


def test_role_oauth_input_and_published_boundaries(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, target = await m.add()
            assert (await m.call(target, actor=None)).status_code == 401
            await m.db.execute("UPDATE market_users SET role='core_admin' WHERE id='reviewer-1'")
            await m.db.execute(
                "UPDATE plugin_artifacts SET submitted_by='reviewer-1' WHERE id=$1", target
            )
            reviewer = await m.call(target, actor="reviewer-1")
            assert reviewer.status_code == 403
            assert reviewer.json()["code"] == "plugin_owner_required"
            for field in ("source_ref", "repo", "action", "supersedes_artifact_id"):
                assert (await m.call(target, extra={field: "forbidden"})).status_code == 422
            assert (await m.call(target, query="?ref=other")).status_code == 422
            await m.db.execute(
                "UPDATE market_plugins SET metadata=jsonb_set(metadata,'{cdn_enabled}','false')"
            )
            assert (await m.call(target)).status_code == 409
            await m.db.execute(
                "UPDATE market_plugins SET metadata=jsonb_set(metadata,'{cdn_enabled}','true')"
            )
            origin.owner_id = 123456
            assert (await m.call(target)).status_code == 403
            origin.owner_id = 100
            await m.db.execute(
                "UPDATE plugin_artifacts SET review_status='approved', publication_status='published', published_key='immutable.zip' WHERE id=$1",
                target,
            )
            assert (await m.call(target)).status_code == 409
            await m.db.execute("UPDATE market_users SET role='admin' WHERE id='owner-1'")
            await m.db.execute(
                "UPDATE market_oauth_identities SET revoked_at=now() WHERE provider='github'"
            )
            revoked = await m.call(target)
            assert revoked.status_code == 403
            assert revoked.json()["code"] == "oauth_binding_required"
            assert (
                origin.downloads == 0
                and await m.db.fetchval("SELECT count(*) FROM author_rereview_requests") == 0
            )
            assert (await m.require_artifact(target))["published_key"] == "immutable.zip"
            await m.db.execute("UPDATE market_users SET role='user' WHERE id='owner-1'")
            await m.db.execute("UPDATE market_plugins SET status='unlisted'")
            await m.db.execute("UPDATE market_oauth_identities SET revoked_at=now()")
            assert (await m.call(target)).json()["code"] == "developer_required"

    asyncio.run(run())


def test_claimed_and_future_outbox_keep_station_notices_but_skip_unapproved_mail(
    tmp_path, monkeypatch
):
    async def run():
        async with market(tmp_path) as m:
            _, old = await m.add()
            _, other = await m.add()
            await m.db.execute(
                "UPDATE market_users SET notification_email=github_login || '@example.test'"
            )
            dispatcher = ArtifactNotificationDispatcher(
                repository=m.repo,
                store=m.store,
                settings=m.settings,
                worker_id="mail",
                lease_seconds=120,
            )
            sent = AsyncMock()
            monkeypatch.setattr("app.artifacts.notifications.send_artifact_status_email", sent)

            async def enqueue(artifact, event, suffix=""):
                await m.repo.enqueue_outbox(
                    {
                        "aggregate_type": "artifact",
                        "aggregate_id": artifact,
                        "recipient_user_id": "owner-1",
                        "event_type": event,
                        "dedupe_key": f"{artifact}:{event}:{suffix}",
                        "payload": {
                            "artifact_id": artifact,
                            "emergency": event
                            in {
                                "artifact_stable_risk_revoking",
                                "artifact_revoked",
                                "artifact_revoke_failed",
                            },
                        },
                    }
                )

            await enqueue(old, "artifact_pending_review")
            claimed, release = asyncio.Event(), asyncio.Event()
            notify = dispatcher._notify_user

            async def hold_delivery(*args, **kwargs):
                claimed.set()
                await release.wait()
                await notify(*args, **kwargs)

            monkeypatch.setattr(dispatcher, "_notify_user", hold_delivery)
            delivery = asyncio.create_task(dispatcher.run_once())
            try:
                await asyncio.wait_for(claimed.wait(), 10)
                response = await m.call(old)
                assert response.status_code == 202, response.text
                new = response.json()["artifact_id"]
            finally:
                release.set()
                await delivery
            sent.assert_not_awaited()
            for event in (
                "artifact_precheck_failed",
                "artifact_rejected",
                "artifact_changes_requested",
                "artifact_malware_critical",
                "artifact_processing_failed",
                "artifact_approved",
                "artifact_published",
                "artifact_stable_risk_revoking",
                "artifact_revoked",
                "artifact_revoke_failed",
            ):
                await enqueue(new, event)
            await enqueue(other, "artifact_rejected")
            await dispatcher.run_once(limit=30)
            emails = [(c.kwargs["receiver"], c.kwargs["subject"]) for c in sent.await_args_list]
            assert len(emails) == 9
            assert sum("已下架" in s for _, s in emails) == 2
            assert sum("撤回失败" in s for _, s in emails) == 2
            assert sum("已批准" in s for _, s in emails) == 1
            assert sum("已发布" in s for _, s in emails) == 1
            assert sum("紧急撤回" in s for _, s in emails) == 2
            assert sum("版本未通过" in s for _, s in emails) == 1
            station = await m.store.list_notifications("owner-1", 50)
            events = {(n["metadata"]["artifact_id"], n["metadata"]["event_type"]) for n in station}
            assert {
                (old, "artifact_pending_review"),
                (new, "artifact_changes_requested"),
                (new, "artifact_rejected"),
                (new, "artifact_author_rereview"),
                (other, "artifact_rejected"),
            } <= events
            assert (
                await m.db.fetchval(
                    "SELECT count(*) FROM outbox_events WHERE status <> 'delivered'"
                )
                == 0
            )
            await m.db.execute(
                "UPDATE market_users SET email_notify_plugin_review=false WHERE id='owner-1'"
            )
            await enqueue(new, "artifact_published", "preference-disabled")
            await dispatcher.run_once()
            assert sent.await_count == 9

    asyncio.run(run())


def test_transaction_failure_rolls_back_candidate_withdrawal_and_quiet_flag(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            _, old = await m.add()
            await m.db.execute(
                "ALTER TABLE outbox_events ADD CHECK (event_type <> 'artifact_author_rereview')"
            )
            response = await m.call(old)
            assert response.status_code == 500
            assert await m.db.fetchval("SELECT count(*) FROM plugin_artifacts") == 1
            assert await m.db.fetchval("SELECT count(*) FROM review_decisions") == 0
            assert await m.db.fetchval("SELECT count(*) FROM artifact_jobs") == 0
            assert await m.db.fetchval("SELECT state FROM author_rereview_requests") == "failed"
            row = await m.require_artifact(old)
            assert row["review_status"] == "processing_failed" and not row["quiet_review_email"]
            assert len(list(m.storage.quarantine_root.rglob("source.zip"))) == 1

    asyncio.run(run())


def test_only_current_approved_publication_is_a_trusted_diff_base(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add()
            plugin_id = (await m.require_artifact(old))["plugin_id"]
            stable_id = new_domain_id("artifact")
            data = origin.zip("v0.9.0")
            stored = await m.storage.put_quarantine(
                byte_stream(data), build_quarantine_key(stable_id), 65536
            )
            await m.repo.create_artifact(
                {
                    "id": stable_id,
                    "plugin_id": plugin_id,
                    "source_type": "upload",
                    "source_repo": origin.repo,
                    "version": "v0.9.0",
                    "normalized_version": "0.9.0",
                    "archive_sha256": stored.sha256,
                    "size_bytes": stored.size_bytes,
                    "quarantine_key": stored.key,
                }
            )
            publication = "alice/demo/0.9.0/demo-0.9.0-abcdabcd.zip"
            await m.storage.publish_if_absent(stored.key, publication, stored.sha256)
            await m.db.execute(
                "UPDATE plugin_artifacts SET review_status='approved', publication_status='published', published_key=$2 WHERE id=$1",
                stable_id,
                publication,
            )
            await m.db.execute(
                "UPDATE market_plugins SET current_artifact_id=$2 WHERE id=$1", plugin_id, stable_id
            )
            origin.archive = data
            rejected = await m.call(old)
            assert (
                rejected.status_code == 409
                and rejected.json()["code"] == "version_already_approved"
            )
            origin.archive = origin.zip("v1.0.0", source="NEW = 1\n")
            response = await m.call(old)
            assert response.status_code == 202, response.text
            candidate = await m.require_artifact(response.json()["artifact_id"])
            assert candidate["base_artifact_id"] == candidate["current_artifact_id"] == stable_id
            assert candidate["supersedes_artifact_id"] == old
            published = await m.storage.stat_published(publication)
            assert published is not None
            assert published.sha256 == stored.sha256
            assert (await m.require_plugin(plugin_id))["status"] == "listed"

    asyncio.run(run())


@pytest.mark.parametrize("sync_change", ["new_version", "new_observation", "version_aba"])
def test_author_observation_cannot_roll_back_a_concurrent_sync(tmp_path, sync_change):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add()
            plugin_id = (await m.require_artifact(old))["plugin_id"]
            origin.archive = origin.zip("v2.0.0")

            async def sync():
                if sync_change == "new_observation":
                    fetched_at = await m.db.fetchval("SELECT clock_timestamp()")
                    assert fetched_at is not None
                    patch = {"github_sync_fetched_at": fetched_at.isoformat()}
                else:
                    patch = {"repo_version": "v3.0.0", "version": "v3.0.0"}
                await m.store.update_plugin_metadata(plugin_id, patch)
                if sync_change == "version_aba":
                    await m.store.update_plugin_metadata(
                        plugin_id, {"repo_version": "v1.0.0", "version": "v1.0.0"}
                    )

            origin.on_download = sync
            response = await m.call(old)
            assert (
                response.status_code == 409
                and response.json()["code"] == "rereview_observation_changed"
            )
            expected = "v3.0.0" if sync_change == "new_version" else "v1.0.0"
            assert (await m.require_plugin(plugin_id))["repo_version"] == expected
            assert (await m.require_artifact(old))["review_status"] == "processing_failed"
            assert await m.db.fetchval("SELECT count(*) FROM artifact_jobs") == 0

    asyncio.run(run())


def test_author_supersedes_earlier_sync_and_links_versioned_request(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add()
            plugin_id = (await m.require_artifact(old))["plugin_id"]
            await m.db.execute(
                """INSERT INTO plugin_cdn_review_requests
                (plugin_id,generation,requested_version,observed_version,artifact_id,state)
                VALUES ($1,7,'1.0.0','v1.0.0',$2,'submitted')""",
                plugin_id,
                old,
            )
            origin.archive = origin.zip("v2.0.0")
            before_timestamp = await m.db.fetchval("SELECT clock_timestamp()")
            assert before_timestamp is not None
            before = before_timestamp.isoformat()
            response = await m.call(old)
            assert response.status_code == 202, response.text
            first = response.json()["artifact_id"]
            await m.store.update_plugin_metadata(
                plugin_id,
                {"repo_version": "v1.0.0", "version": "v1.0.0", "github_sync_fetched_at": before},
            )
            assert (await m.require_plugin(plugin_id))["repo_version"] == "v2.0.0"
            origin.head = "f" * 40
            origin.archive = origin.zip("v2.0.0", source="REVISION = 2\n")
            second = await m.call(first)
            assert second.status_code == 202, second.text
            rows = await m.db.fetch(
                "SELECT * FROM plugin_cdn_review_requests WHERE plugin_id=$1 ORDER BY requested_version",
                plugin_id,
            )
            assert [(r["state"], r["artifact_id"]) for r in rows] == [
                ("blocked", old),
                ("submitted", second.json()["artifact_id"]),
            ]
            assert rows[1]["source_target"]["commit_sha"] == origin.head
            assert not rows[1]["lease_id"] and rows[1]["lease_until"] is None

    asyncio.run(run())


def test_upload_target_requires_explicit_mode_and_reuses_existing_quarantine(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, target = await m.add(source_type="upload")
            missing_mode = await m.call(target)
            assert missing_mode.status_code == 400
            assert missing_mode.json()["code"] == "invalid_rereview_mode"
            assert origin.downloads == 0
            assert await m.db.fetchval("SELECT count(*) FROM author_rereview_requests") == 0

            reused = await m.call(target, extra={"mode": "reuse_existing"})
            assert reused.status_code == 202, reused.text
            result = reused.json()
            assert result["outcome"] == "rescanned"
            assert result["mode"] == "reuse_existing"
            assert result["previous_artifact_id"] == target
            assert result["normalized_version"] == "1.0.0"
            assert result["source_commit_sha"] == ""

            old_artifact = await m.require_artifact(target)
            candidate = await m.require_artifact(result["artifact_id"])
            assert old_artifact["review_status"] == "withdrawn"
            assert candidate["source_type"] == "upload"
            assert candidate["archive_root_id"] == target
            assert candidate["quarantine_key"] == old_artifact["quarantine_key"]
            assert candidate["archive_sha256"] == old_artifact["archive_sha256"]
            assert origin.downloads == 0
            assert [j["type"] for j in await m.repo.list_artifact_jobs(candidate["id"])] == [
                "precheck"
            ]
            assert len(list(m.storage.quarantine_root.rglob("source.zip"))) == 1

    asyncio.run(run())


def test_git_hosting_upload_relists_same_archive_after_generation_change(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add(source_type="upload")
            old_row = await m.require_artifact(old)
            plugin_id = old_row["plugin_id"]
            await m.db.execute(
                """UPDATE market_plugins
                      SET status='listed',
                          metadata='{"cdn_enabled":true,"cdn_generation":7}'::jsonb
                    WHERE id=$1""",
                plugin_id,
            )
            await m.repo.unlist_plugin(plugin_id, "reviewer-1", "下架后重新审查")
            withdrawn = await m.require_artifact(old)
            assert withdrawn["review_status"] == "withdrawn"

            authorization = {
                "id": str(origin.repository_id),
                "owner_id": "100",
                "user_id": "owner-1",
                "plugin_owner_user_id": "owner-1",
                "repo": origin.repo,
                "normalized_repo": origin.repo,
                "provider": "github",
                "github_user_id": "100",
                "binding_generation": 2,
            }
            await m.db.execute(
                """UPDATE market_plugins
                      SET status='listed',
                          metadata='{"cdn_enabled":true,"cdn_generation":8}'::jsonb
                    WHERE id=$1""",
                plugin_id,
            )
            await m.db.execute(
                """UPDATE plugin_cdn_subscriptions
                      SET generation=8, state='submitted', "authorization"=$2::jsonb
                    WHERE plugin_id=$1""",
                plugin_id,
                authorization,
            )
            await m.db.execute(
                "UPDATE market_git_repository_bindings SET binding_generation=2 "
                "WHERE normalized_repo=$1",
                origin.repo,
            )
            plugin = await m.require_plugin(plugin_id)
            user = await m.require_user("owner-1")
            user["_repository_authorization"] = authorization
            archive_path = tmp_path / "same-upload.zip"
            await m.storage.download_quarantine(withdrawn["quarantine_key"], archive_path)

            submitted = await m.service.submit_upload(
                precheck_config=m.settings.artifacts,
                plugin=plugin,
                user=user,
                stream=byte_stream(archive_path.read_bytes()),
            )
            candidate = await m.require_artifact(submitted["id"])
            snapshot = candidate["submitted_by_snapshot"]["review_snapshot"]
            assert candidate["id"] != old
            assert candidate["source_type"] == "upload"
            assert candidate["source_repo"] == origin.repo
            assert candidate["review_status"] == "quarantined"
            assert candidate["archive_root_id"] == old
            assert candidate["quarantine_key"] == withdrawn["quarantine_key"]
            assert candidate["archive_sha256"] == withdrawn["archive_sha256"]
            assert snapshot["package_version"] == snapshot["observed_version"] == "v1.0.0"
            assert snapshot["normalized_package_version"] == "1.0.0"
            assert snapshot["source_repo"] == origin.repo
            assert snapshot["cdn_generation"] == 8
            assert (
                candidate["submitted_by_snapshot"]["repository_authorization"]["binding_generation"]
                == 2
            )
            assert [job["type"] for job in await m.repo.list_artifact_jobs(candidate["id"])] == [
                "precheck"
            ]
            assert (await m.require_artifact(old))["review_status"] == "withdrawn"

            origin.head = "b" * 40
            origin.archive = archive_path.read_bytes()
            source = ResolvedGithubSource(origin.repo, "alice", origin.name, "trunk", origin.head)
            with pytest.raises(ArtifactServiceError, match="相同 ZIP") as exc_info:
                await m.service.submit_github(
                    plugin=plugin,
                    user=user,
                    source_ref="trunk",
                    resolved_source=source,
                )
            assert exc_info.value.code == "review_source_conflict"

    asyncio.run(run())


def test_git_refresh_allows_current_tag_limit_during_sync(tmp_path):
    async def run():
        async with market(tmp_path) as m:
            origin, old = await m.add()
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w") as archive:
                archive.writestr(
                    "source/metadata.yaml",
                    f"name: {origin.name}\nversion: v2.0.0\nrepo: {origin.repo}\nauthor: alice\ndesc: demo\ntags: [one, two]\n",
                )
                archive.writestr("source/main.py", "VALUE = 2\n")
            origin.archive = output.getvalue()
            m.settings = m.settings.with_updates(max_plugin_tags=1)
            m.app.state.settings = m.settings

            response = await m.call(old)

            assert response.status_code == 202, response.text
            result = response.json()
            assert result["outcome"] == "new_candidate"
            assert result["normalized_version"] == "2.0.0"
            assert origin.downloads == 1
            assert await m.db.fetchval("SELECT count(*) FROM plugin_artifacts") == 2

    asyncio.run(run())
