"""CDN whitelist transactions against PostgreSQL and a local quarantine store."""

import asyncio
import io
import zipfile
from contextlib import asynccontextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import asyncpg
import pytest
import httpx
from fastapi import HTTPException, Request

from app.artifacts.archive import ArchivePrechecker
from app.artifacts.external_review import ExternalReviewClient
from app.artifacts.github_source import GithubSourceClient
from app.artifacts.jobs import ArtifactJobRunner
from app.artifacts.models import new_domain_id
from app.artifacts.notifications import ArtifactNotificationDispatcher
from app.artifacts.publication_authorization import (
    PublicationAuthorizationClient,
    PublicationAuthorizationError,
)
from app.artifacts.repository import PgArtifactRepository
from app.artifacts.service import ArtifactService
from app.artifacts.storage import LocalArtifactStorage, StoredObject, build_quarantine_key
from app.artifacts.whitelist import inspect_whitelist_archive
from app.cdn import CdnSubscriptions
from app.config import load_settings
from app.github_authorization import verify_publication_access
from app.main import create_app
from app.store import PgRedisMarketStore
from test_advanced_artifact_postgres import _configure_json_codec, pg_connection, seed_market
from test_artifact_pipeline import (
    _MemoryRedis,
    _activate_compatible_policy,
    _external_settings,
    _make_external_transport,
    _pem_pair,
    byte_stream,
    plugin_zip,
)
from test_git_providers import _make_plugin_zip
from tests.support.network import registered_loopback_port
from tests.support.services import isolated_database

pytestmark = pytest.mark.integration


REPO = "https://github.com/alice/astrbot_plugin_demo"
HISTORICAL_REPO = "https://github.com/piexian/astrbot_plugin_devin_web_search"
REPOSITORY_ID = 1411538007
REPOSITORY_OWNER_ID = 64474352


@asynccontextmanager
async def whitelist_market(
    root: Path,
    *,
    max_files: int = 100,
    repo_url: str = REPO,
    legacy_github: bool = False,
    remote_repository_id: int = REPOSITORY_ID,
    remote_owner_id: int = REPOSITORY_OWNER_ID,
    remote_full_name: str | None = None,
):
    async with (
        isolated_database() as url,
        pg_connection(url) as db,
        asyncpg.create_pool(url, min_size=1, max_size=4, init=_configure_json_codec) as pool,
    ):
        await _configure_json_codec(db)
        await seed_market(db)
        await db.execute(
            "UPDATE market_users SET role='admin', github_id=$1 WHERE id='owner-1'",
            str(REPOSITORY_OWNER_ID),
        )
        await db.execute(
            """UPDATE market_plugins SET name=$3, repo=$1, normalized_repo=lower($1),
                      repo_external_id=$2, repo_version='v1.0.0',
                      metadata='{"cdn_enabled":true,"cdn_generation":7,"cdn_whitelist":true}'
                WHERE id='plugin-1'""",
            repo_url,
            str(REPOSITORY_ID),
            repo_url.rsplit("/", 1)[-1],
        )
        store = PgRedisMarketStore(url, "redis://unused", 60)
        store.pool = pool
        proof = {
            "id": str(REPOSITORY_ID),
            "owner_id": str(REPOSITORY_OWNER_ID),
            "repo": repo_url,
            "user_id": "owner-1",
            "plugin_owner_user_id": "owner-1",
            "github_user_id": str(REPOSITORY_OWNER_ID),
            "mode": None,
        }
        if not legacy_github:
            binding = await store.upsert_git_repository_binding(
                "owner-1",
                normalized_repo=repo_url.lower(),
                repo_url=repo_url,
                provider="github",
                instance_url="https://github.com",
                repo_external_id=str(REPOSITORY_ID),
                owner_id=str(REPOSITORY_OWNER_ID),
            )
            proof.update(provider="github", binding_generation=binding["binding_generation"])
        await db.execute(
            """INSERT INTO plugin_cdn_subscriptions
                   (plugin_id, "authorization", generation, requested_version, state)
               VALUES ('plugin-1', $1::jsonb, 7, '1.0.0', 'submitted')""",
            proof,
        )
        repo = PgArtifactRepository(store)
        storage = LocalArtifactStorage(root, "https://market.example.test/packages")
        settings = load_settings(
            {"APP_ENV_FILE": str(root / "no.env"), "ARTIFACT_MAX_FILES": str(max_files)}
        )
        prechecker = ArchivePrechecker(settings.artifacts)
        state = SimpleNamespace(
            store=store, artifact_runtime=SimpleNamespace(repository=repo), settings=settings
        )
        request = Request({"type": "http", "app": SimpleNamespace(state=state)})

        async def load_repository(requested_repo):
            assert requested_repo == repo_url.lower()
            return {
                "id": remote_repository_id,
                "owner": {"id": remote_owner_id},
                "full_name": remote_full_name or repo_url.removeprefix("https://github.com/"),
                "private": False,
                "archived": False,
            }

        async def authorize(artifact):
            try:
                return await verify_publication_access(
                    request, artifact["id"], site_repository_loader=load_repository
                )
            except HTTPException as exc:
                detail = exc.detail
                if not isinstance(detail, dict):
                    raise TypeError("HTTPException detail must be a mapping") from exc
                code = detail.get("code")
                message = detail.get("error")
                if not isinstance(code, str) or not isinstance(message, str):
                    raise TypeError("HTTPException detail fields must be strings") from exc
                raise PublicationAuthorizationError(code, message) from exc

        publication_authorizer = PublicationAuthorizationClient("", "")
        with patch.object(publication_authorizer, "verify", new=authorize):
            worker = ArtifactJobRunner(
                repository=repo,
                storage=storage,
                prechecker=prechecker,
                worker_id="test-whitelist",
                lease_seconds=60,
                poll_seconds=1,
                publication_authorizer=publication_authorizer,
            )
            try:
                yield db, repo, storage, worker
            finally:
                await worker.close()


async def queue_package(
    repo, storage, *, release_tag="v1.0.0", source_repo=REPO, archive=None, proof_patch=None
):
    subscription = await CdnSubscriptions(repo.store).get("plugin-1")
    assert subscription is not None
    plugin = await repo.store.get_plugin("plugin-1")
    assert plugin is not None
    artifact_id = new_domain_id("artifact")
    stored = await storage.put_quarantine(
        byte_stream(archive if archive is not None else plugin_zip()),
        build_quarantine_key(artifact_id),
        65536,
    )
    return await repo.create_artifact(
        {
            "id": artifact_id,
            "plugin_id": "plugin-1",
            "source_type": "github",
            "source_repo": source_repo,
            "source_ref": release_tag,
            "source_commit_sha": "b" * 40,
            "archive_sha256": stored.sha256,
            "size_bytes": stored.size_bytes,
            "quarantine_key": stored.key,
            "submitted_by": "owner-1",
            "submitted_by_snapshot": {
                "repository_authorization": {
                    **subscription["authorization"],
                    "mode": "cdn_subscription",
                    **(proof_patch or {}),
                },
                "github_release": {"tag_name": release_tag},
            },
        },
        submission_generation=plugin["cdn_generation"],
    )


def plugin_zip_with_tags(count: int) -> bytes:
    source = io.BytesIO(plugin_zip())
    output = io.BytesIO()
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(output, "w") as rewritten:
        for member in original.infolist():
            content = original.read(member)
            if member.filename == "metadata.yaml":
                content += f"tags: [{', '.join(f'tag{i}' for i in range(count))}]\n".encode()
            rewritten.writestr(member, content)
    return output.getvalue()


async def assert_publication_delivery(db, repo, artifact_id, event_type, status):
    messages = []

    async def receive_smtp(reader, writer):
        writer.write(b"220 localhost ready\r\n")
        try:
            while line := await reader.readline():
                command = line.split()[0].upper()
                if command == b"DATA":
                    writer.write(b"354 send message\r\n")
                    await writer.drain()
                    message = await reader.readuntil(b"\r\n.\r\n")
                    messages.append(BytesParser(policy=policy.default).parsebytes(message[:-3]))
                elif command == b"QUIT":
                    writer.write(b"221 goodbye\r\n")
                    break
                elif command not in {b"EHLO", b"HELO", b"MAIL", b"RCPT"}:
                    writer.write(b"502 unsupported\r\n")
                    continue
                writer.write(b"250 OK\r\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    await db.execute(
        "UPDATE market_users SET notification_email='owner@example.test' WHERE id='owner-1'"
    )
    async with await asyncio.start_server(receive_smtp, "127.0.0.1", 0) as smtp:
        smtp_port = int(smtp.sockets[0].getsockname()[1])
        with registered_loopback_port(smtp_port):
            settings = load_settings(
                {
                    "APP_ENV_FILE": "/dev/null",
                    "EMAIL_PROVIDER": "smtp",
                    "SMTP_HOST": "127.0.0.1",
                    "SMTP_PORT": str(smtp_port),
                    "SMTP_ENCRYPTION": "none",
                    "SMTP_FROM": "market@example.test",
                }
            )
            dispatcher = ArtifactNotificationDispatcher(
                repository=repo,
                store=repo.store,
                settings=settings,
                worker_id="test-mail",
                lease_seconds=60,
            )
            assert await dispatcher.run_once() == 1
            assert await dispatcher.run_once() == 0

    (station,) = await db.fetch("SELECT * FROM market_notifications")
    assert station["metadata"]["event_type"] == event_type
    assert station["metadata"]["artifact_id"] == artifact_id
    assert station["user_id"] == "owner-1"
    (email,) = messages
    assert email["To"] == "owner@example.test" and station["title"] in email["Subject"]
    body = email.get_body(preferencelist=("plain",)).get_content()
    assert f"状态：{status}" in body
    for content in (body, station["body"]):
        assert "过审" not in content and "通过审查" not in content


def test_whitelist_publish_and_redelivery_against_postgres(tmp_path):
    async def run():
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            worker.configure_advanced_review(True)
            assert await repo.get_active_review_policy() is None
            service = ArtifactService(
                repository=repo,
                storage=storage,
                github=GithubSourceClient(),
                max_upload_bytes=65536,
            )
            plugin = await repo.store.get_plugin("plugin-1")
            user = await repo.store.get_user_by_id("owner-1")
            user["_repository_authorization"] = {
                "mode": "site_admin",
                "user_id": user["id"],
                "normalized_repo": REPO,
            }
            archive = plugin_zip()
            artifact = await service.submit_upload(
                precheck_config=worker.prechecker.settings,
                plugin=plugin,
                user=user,
                stream=byte_stream(archive),
            )
            duplicate = await service.submit_upload(
                precheck_config=worker.prechecker.settings,
                plugin=plugin,
                user=user,
                stream=byte_stream(archive),
            )
            await service.close()
            assert duplicate["id"] == artifact["id"]
            assert not await repo.list_pending_outbox(10)
            (job,) = await repo.list_artifact_jobs(artifact["id"])
            assert job["type"] == "publish" and artifact["review_status"] == "quarantined"
            assert not await repo.list_current_publications(["plugin-1"])
            assert await worker.run_once() == 1
            await worker._run_publish(job)
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert current["publication_status"] == "published"
            assert current["current_artifact_id"] == artifact["id"]
            published = await storage.stat_published(current["published_key"])
            assert published is not None
            assert (
                published.sha256 == artifact["archive_sha256"]
                and published.size_bytes == artifact["size_bytes"]
            )
            assert not await repo.list_review_runs(artifact["id"])
            assert not await repo.list_artifact_files(artifact["id"])
            assert not any(storage.content_root.rglob("*"))
            (decision,) = await repo.list_review_decisions(artifact["id"])
            assert decision["source"] == "system" and decision["input_run_ids"] == []
            assert decision["metadata"]["tree_sha256"] == current["tree_sha256"]
            (finished,) = await repo.list_artifact_jobs(artifact["id"])
            assert finished["id"] == job["id"] and finished["status"] == "succeeded"
            assert current["policy_version_id"] is None
            await assert_publication_delivery(
                db, repo, artifact["id"], "artifact_published", "已发布"
            )

    asyncio.run(run())


def test_whitelist_publish_allows_tags_above_site_limit(tmp_path):
    async def run():
        async with whitelist_market(tmp_path) as (_, repo, storage, worker):
            artifact = await queue_package(
                repo,
                storage,
                archive=plugin_zip_with_tags(12),
            )
            queued = await repo.get_artifact(artifact["id"])
            assert queued is not None
            path = tmp_path / "inspection.zip"
            await storage.download_quarantine(queued["quarantine_key"], path)
            inspection = inspect_whitelist_archive(
                worker.prechecker,
                path,
                queued,
                "v1.0.0",
                max_plugin_tags=10,
            )
            assert inspection.metadata["tags"] == [f"tag{i}" for i in range(12)]
            assert inspection.warnings == ("插件标签超过建议上限 10 个，不阻断发布",)

            assert await worker.run_once() == 1
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert current["publication_status"] == "published"

    asyncio.run(run())


@pytest.mark.parametrize("legacy_github", [False, True], ids=["bound-generation", "legacy-github"])
def test_empty_market_id_uses_current_server_subscription(tmp_path, legacy_github):
    async def run():
        async with whitelist_market(
            tmp_path, repo_url=HISTORICAL_REPO, legacy_github=legacy_github
        ) as market:
            db, repo, storage, worker = market
            await db.execute("UPDATE market_plugins SET repo_external_id='' WHERE id='plugin-1'")
            artifact = await queue_package(
                repo,
                storage,
                source_repo=HISTORICAL_REPO,
                archive=_make_plugin_zip(
                    name="astrbot_plugin_devin_web_search", repo=HISTORICAL_REPO
                ),
            )
            (job,) = await repo.list_artifact_jobs(artifact["id"])
            assert job["type"] == "publish" and artifact["review_status"] == "quarantined"
            assert await worker.run_once() == 1
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert (
                current["publication_status"] == "published" and current["repo_external_id"] == ""
            )
            published = await storage.stat_published(current["published_key"])
            assert published is not None
            assert published.sha256 == artifact["archive_sha256"]
            (decision,) = await repo.list_review_decisions(artifact["id"])
            assert decision["metadata"]["repo_external_id"] == str(REPOSITORY_ID)
            assert decision["metadata"]["repo_owner_id"] == str(REPOSITORY_OWNER_ID)
            assert decision["metadata"]["binding_generation"] == (None if legacy_github else 1)
            assert decision["input_run_ids"] == []
            assert not await repo.list_review_runs(artifact["id"])
            assert not await repo.list_artifact_files(artifact["id"])

    asyncio.run(run())


@pytest.mark.parametrize(
    "case,code",
    [
        ("sha", "sha256_mismatch"),
        ("size", "size_mismatch"),
        ("limit", "too_many_files"),
        ("release", "release_version_mismatch"),
        ("repo", "metadata_repo_mismatch"),
    ],
)
def test_whitelist_worker_validates_quarantine_before_publish(tmp_path, case, code):
    async def run():
        async with whitelist_market(tmp_path, max_files=2 if case == "limit" else 100) as (
            db,
            repo,
            storage,
            worker,
        ):
            artifact = await queue_package(
                repo,
                storage,
                release_tag="v2" if case == "release" else "v1.0.0",
                archive=_make_plugin_zip(repo=REPO + "_other") if case == "repo" else None,
            )
            if case == "sha":
                await db.execute(
                    "UPDATE plugin_artifacts SET archive_sha256=$2 WHERE id=$1",
                    artifact["id"],
                    "0" * 64,
                )
            elif case == "size":
                await db.execute(
                    "UPDATE plugin_artifacts SET size_bytes=size_bytes+1 WHERE id=$1",
                    artifact["id"],
                )
            if case in {"sha", "size"}:
                expected = await repo.get_artifact(artifact["id"])
                assert expected is not None
                download = storage.download_quarantine

                async def download_with_recorded_metadata(key: str, path: Path) -> StoredObject:
                    stored = await download(key, path)
                    return StoredObject(
                        key=stored.key,
                        sha256=expected["archive_sha256"],
                        size_bytes=expected["size_bytes"],
                    )

                with patch.object(
                    storage, "download_quarantine", new=download_with_recorded_metadata
                ):
                    assert await worker.run_once() == 1
            else:
                assert await worker.run_once() == 1
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert (current["review_status"], current["rejection_code"]) == ("rejected", code)
            assert current["current_artifact_id"] is None and current["published_key"] is None
            assert not list(storage.published_root.rglob("*.zip"))
            assert not await repo.list_artifact_files(artifact["id"])
            assert not await repo.list_review_runs(artifact["id"])
            (decision,) = await repo.list_review_decisions(artifact["id"])
            assert decision["action"] == "auto_reject"
            (event,) = await repo.list_pending_outbox(10)
            assert (
                event["event_type"] == "artifact_publish_failed"
                and event["payload"]["code"] == code
            )
            if case == "sha":
                await assert_publication_delivery(
                    db, repo, artifact["id"], "artifact_publish_failed", "发布失败"
                )

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        "whitelist",
        "role",
        "repo_id",
        "owner",
        "cdn_generation",
        "binding",
        "subscription_id",
        "subscription_owner",
        "subscription_generation",
        "binding_owner",
        "binding_generation",
    ],
)
def test_whitelist_publish_transaction_rechecks_after_storage_write(tmp_path, change):
    async def run():
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            await db.execute("UPDATE market_plugins SET repo_external_id='' WHERE id='plugin-1'")
            artifact = await queue_package(repo, storage)
            publish = storage.publish_verified_file
            subscriptions = CdnSubscriptions(repo.store)
            owner = await repo.store.get_user_by_id("owner-1")

            async def change_after_copy(
                path: Path,
                published_key: str,
                expected_sha256: str,
                size_bytes: int,
                *,
                content_type: str = "application/zip",
            ) -> StoredObject:
                stored = await publish(
                    path, published_key, expected_sha256, size_bytes, content_type=content_type
                )
                if change == "whitelist":
                    for flag in (False, True):
                        updated = await subscriptions.configure(
                            "plugin-1", enabled=True, actor=owner, whitelist=flag
                        )
                        assert updated["cdn_whitelist"] is flag
                elif change == "role":
                    await db.execute("UPDATE market_users SET role='user' WHERE id='owner-1'")
                elif change == "repo_id":
                    await db.execute(
                        "UPDATE market_plugins SET repo_external_id='910' WHERE id='plugin-1'"
                    )
                elif change == "owner":
                    await db.execute(
                        "UPDATE market_plugins SET owner_user_id='reviewer-1' WHERE id='plugin-1'"
                    )
                elif change == "cdn_generation":
                    await db.execute(
                        "UPDATE market_plugins SET metadata=metadata || $1::jsonb WHERE id='plugin-1'",
                        {"cdn_generation": 8},
                    )
                elif change in {"subscription_id", "subscription_owner"}:
                    key = "id" if change == "subscription_id" else "owner_id"
                    await db.execute(
                        """UPDATE plugin_cdn_subscriptions SET "authorization"="authorization" || $1::jsonb
                           WHERE plugin_id='plugin-1' """,
                        {key: "910"},
                    )
                elif change == "subscription_generation":
                    await db.execute(
                        "UPDATE plugin_cdn_subscriptions SET generation=generation+1 WHERE plugin_id='plugin-1'"
                    )
                elif change == "binding_owner":
                    await db.execute(
                        "UPDATE market_git_repository_bindings SET owner_id='910' WHERE user_id='owner-1'"
                    )
                elif change == "binding_generation":
                    await db.execute(
                        "UPDATE market_git_repository_bindings SET binding_generation=binding_generation+1 WHERE user_id='owner-1'"
                    )
                else:
                    await db.execute(
                        "UPDATE market_git_repository_bindings SET revoked_at=now() WHERE user_id='owner-1'"
                    )
                return stored

            with patch.object(storage, "publish_verified_file", new=change_after_copy):
                assert await worker.run_once() == 1
            current = await repo.get_publication_artifact(artifact["id"])
            assert current is not None
            assert current["review_status"] == "approved" and current["whitelist_approval"]
            assert current["publication_status"] == "publish_failed"
            assert current["current_artifact_id"] is None and current["published_key"] is None
            assert not await repo.list_review_runs(artifact["id"])
            (decision,) = await repo.list_review_decisions(artifact["id"])
            assert (
                decision["input_run_ids"] == []
                and decision["metadata"]["tree_sha256"] == current["tree_sha256"]
            )
            jobs = await repo.list_artifact_jobs(artifact["id"])
            assert sorted(j["type"] for j in jobs) == ["cleanup_orphan", "publish"]
            assert await worker.run_once() == 1
            assert not list(storage.published_root.rglob("*.zip"))
            retry = await repo.enqueue_job(
                {
                    "type": "publish",
                    "artifact_id": artifact["id"],
                    "payload": {"expected_repo_version": "v1.0.0"},
                    "idempotency_key": "ordinary-publish-retry",
                }
            )
            assert "inspect_whitelist_archive" not in retry["payload"]
            assert await worker.run_once() == 1
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert current["current_artifact_id"] is None
            assert not await repo.list_current_publications(["plugin-1"])
            assert not list(storage.published_root.rglob("*.zip"))

    asyncio.run(run())


@pytest.mark.parametrize(
    "legacy,remote_id,remote_owner,remote_name",
    [
        (False, 910, REPOSITORY_OWNER_ID, None),
        (True, 910, REPOSITORY_OWNER_ID, None),
        (True, REPOSITORY_ID, 910, None),
        (True, REPOSITORY_ID, REPOSITORY_OWNER_ID, "alice/renamed-demo"),
    ],
    ids=["bound-id", "legacy-id", "legacy-owner", "legacy-repo"],
)
def test_whitelist_remote_repository_id_change_stops_before_public_copy(
    tmp_path, legacy, remote_id, remote_owner, remote_name
):
    async def run():
        async with whitelist_market(
            tmp_path,
            legacy_github=legacy,
            remote_repository_id=remote_id,
            remote_owner_id=remote_owner,
            remote_full_name=remote_name,
        ) as market:
            db, repo, storage, worker = market
            await db.execute("UPDATE market_plugins SET repo_external_id='' WHERE id='plugin-1'")
            artifact = await queue_package(repo, storage)
            assert await worker.run_once() == 1
            (job,) = await repo.list_artifact_jobs(artifact["id"])
            assert job["last_error_code"] == "cdn_repository_changed"
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert current["publication_status"] == "publish_failed"
            assert current["current_artifact_id"] is None and current["published_key"] is None
            assert not list(storage.published_root.rglob("*.zip"))

    asyncio.run(run())


@pytest.mark.parametrize(
    "bound_patch,submitted_patch",
    [
        pytest.param(
            {"id": ""}, {"id": str(REPOSITORY_ID)}, id="submitted-id-cannot-supply-missing-consent"
        ),
        pytest.param(
            {"owner_id": ""}, {"owner_id": str(REPOSITORY_OWNER_ID)}, id="missing-consent-owner"
        ),
        pytest.param({}, {"id": "910"}, id="conflicting-submitted-id"),
        pytest.param({}, {"owner_id": "910"}, id="conflicting-submitted-owner"),
        pytest.param({}, {"binding_generation": None}, id="missing-submitted-generation"),
        pytest.param({"id": "910"}, {}, id="conflicting-binding-id"),
        pytest.param({"owner_id": "910"}, {}, id="conflicting-binding-owner"),
        pytest.param({"binding_generation": 2}, {}, id="conflicting-binding-generation"),
        pytest.param({"repo": REPO + "_other"}, {}, id="wrong-consent-repo"),
        pytest.param({"plugin_owner_user_id": "reviewer-1"}, {}, id="wrong-market-owner"),
    ],
)
def test_empty_market_id_cannot_override_conflicting_evidence(
    tmp_path, bound_patch, submitted_patch
):
    async def run():
        async with whitelist_market(tmp_path) as (db, repo, storage, _):
            await db.execute("UPDATE market_plugins SET repo_external_id='' WHERE id='plugin-1'")
            await db.execute(
                """UPDATE plugin_cdn_subscriptions SET "authorization"="authorization" || $1::jsonb
                   WHERE plugin_id='plugin-1' """,
                bound_patch,
            )
            artifact = await queue_package(repo, storage, proof_patch=submitted_patch)
            (job,) = await repo.list_artifact_jobs(artifact["id"])
            assert job["type"] == "precheck" and not await repo.list_review_decisions(
                artifact["id"]
            )
            assert not await repo.list_current_publications(["plugin-1"])

    asyncio.run(run())


@pytest.mark.parametrize(
    "missing", [True, False], ids=["missing-pinned-binding", "revoked-legacy-binding"]
)
def test_empty_market_id_requires_valid_binding_history(tmp_path, missing):
    async def run():
        async with whitelist_market(tmp_path, legacy_github=missing) as (db, repo, storage, _):
            await db.execute("UPDATE market_plugins SET repo_external_id='' WHERE id='plugin-1'")
            if missing:
                await db.execute(
                    """UPDATE plugin_cdn_subscriptions SET "authorization"="authorization" || $1::jsonb
                       WHERE plugin_id='plugin-1' """,
                    {"provider": "github", "binding_generation": 1},
                )
            else:
                await db.execute(
                    """UPDATE plugin_cdn_subscriptions SET "authorization"="authorization" - 'binding_generation'
                       WHERE plugin_id='plugin-1' """
                )
                await db.execute(
                    "UPDATE market_git_repository_bindings SET revoked_at=now() WHERE user_id='owner-1'"
                )
            artifact = await queue_package(repo, storage)
            (job,) = await repo.list_artifact_jobs(artifact["id"])
            assert job["type"] == "precheck" and not await repo.list_review_decisions(
                artifact["id"]
            )

    asyncio.run(run())


def test_whitelist_missing_quarantine_reports_publish_failure_after_last_attempt(tmp_path):
    async def run():
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            artifact = await queue_package(repo, storage)
            await storage.delete_quarantine(artifact["quarantine_key"])
            await db.execute(
                "UPDATE artifact_jobs SET max_attempts=1 WHERE artifact_id=$1", artifact["id"]
            )
            assert await worker.run_once() == 1
            jobs = await repo.list_artifact_jobs(artifact["id"])
            assert [(job["type"], job["status"]) for job in jobs] == [("publish", "failed")]
            (event,) = await repo.list_pending_outbox(10)
            assert event["event_type"] == "artifact_publish_failed"
            assert event["payload"]["code"] == "quarantine_object_missing"

    asyncio.run(run())


def test_demoted_owner_new_package_queues_only_precheck(tmp_path):
    async def run():
        async with whitelist_market(tmp_path) as (db, repo, storage, _):
            await db.execute("UPDATE market_users SET role='user' WHERE id='owner-1'")
            artifact = await queue_package(repo, storage)
            (job,) = await repo.list_artifact_jobs(artifact["id"])
            assert job["type"] == "precheck" and job["payload"] == {}
            assert artifact["review_status"] == "quarantined"
            (event,) = await repo.list_pending_outbox(10)
            assert event["event_type"] == "artifact_submitted"

    asyncio.run(run())


def test_whitelist_patch_and_owner_refresh_against_postgres(tmp_path):
    async def run():
        async with whitelist_market(tmp_path) as (db, repo, _, _):
            await db.execute("UPDATE market_plugins SET metadata=metadata-'cdn_whitelist'")
            settings = load_settings({"APP_ENV_FILE": "/dev/null"})
            app = create_app(settings, store=repo.store)
            session = await repo.store.create_session("owner-1")
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://market.test",
                cookies={settings.session_cookie_name: session["token"]},
            ) as client:

                async def refreshed():
                    response = await client.get("/v1/me/plugins")
                    assert response.status_code == 200
                    (plugin,) = response.json()["items"]
                    return plugin.get("cdn_whitelist", False)

                assert await refreshed() is False
                for enabled in (True, True, False):
                    response = await client.patch(
                        "/v1/plugins/plugin-1/cdn", json={"enabled": True, "whitelist": enabled}
                    )
                    assert (
                        response.status_code == 200 and response.json()["cdn_whitelist"] is enabled
                    )
                    assert await refreshed() is enabled
                await db.execute("UPDATE market_users SET role='core_admin' WHERE id='reviewer-1'")
                other = await repo.store.create_session("reviewer-1")
                core_headers = {"cookie": f"{settings.session_cookie_name}={other['token']}"}
                allowed = await client.patch(
                    "/v1/plugins/plugin-1/cdn",
                    json={"enabled": True, "whitelist": True},
                    headers=core_headers,
                )
                assert allowed.status_code == 200 and await refreshed() is True
                disabled = await client.patch(
                    "/v1/plugins/plugin-1/cdn", json={"enabled": True, "whitelist": False}
                )
                assert disabled.status_code == 200
                await db.execute("UPDATE market_users SET role='user' WHERE id='owner-1'")
                denied = await client.patch(
                    "/v1/plugins/plugin-1/cdn",
                    json={"enabled": True, "whitelist": True},
                    headers=core_headers,
                )
                assert denied.status_code == 403
                assert (await repo.store.get_plugin("plugin-1"))["cdn_whitelist"] is False

    asyncio.run(run())


async def enable_single_track(db, repo, worker, root: Path) -> dict:
    policy = await _activate_compatible_policy(repo)
    await db.execute("DELETE FROM outbox_events WHERE aggregate_type = 'review_policy'")
    market_pem, peer_pub_pem, _, peer_priv = _pem_pair()
    ext_settings = _external_settings(
        root / "external",
        market_pem=market_pem,
        peer_pub_pem=peer_pub_pem,
    ).artifacts.external_review
    ext_client = ExternalReviewClient(
        ext_settings,
        transport=_make_external_transport(repository=repo, peer_priv=peer_priv),
    )
    worker.redis_client = _MemoryRedis()
    worker.configure_advanced_review(True)
    worker.update_external_review_settings(ext_settings, external_review_client=ext_client)
    return policy


async def drive_to_pending_review(db, worker, artifact_id: str, *, initial_limit: int = 1) -> None:
    assert await worker.run_once(limit=initial_limit) == initial_limit
    assert await worker.run_once() == 1
    assert await worker.run_once() == 1
    await db.execute(
        """
        UPDATE external_review_requests
           SET next_reconcile_at = now() - interval '1 second'
         WHERE artifact_id = $1 AND request_state = 'active'
        """,
        artifact_id,
    )
    assert await worker.run_once() == 1
    assert await worker.run_once() == 1


def test_whitelist_revoked_before_approval_returns_to_ordinary_review(tmp_path):
    async def run():
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            await enable_single_track(db, repo, worker, tmp_path)
            artifact = await queue_package(repo, storage)
            queued = await repo.get_artifact(artifact["id"])
            assert queued is not None
            path = tmp_path / "inspection.zip"
            await storage.download_quarantine(artifact["quarantine_key"], path)
            inspection = inspect_whitelist_archive(worker.prechecker, path, queued, "v1.0.0")
            owner = await repo.store.get_user_by_id("owner-1")
            await CdnSubscriptions(repo.store).configure(
                "plugin-1", enabled=True, actor=owner, whitelist=False
            )
            for _ in range(2):
                assert not await repo.prepare_whitelist_publication(
                    queued, inspection, expected_repo_version="v1.0.0", expected_cdn_generation=7
                )
            assert not await repo.list_review_decisions(artifact["id"])
            await drive_to_pending_review(db, worker, artifact["id"], initial_limit=2)
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert current["review_status"] == "pending_review"
            events = await repo.list_pending_outbox(10)
            assert [e["event_type"] for e in events] == [
                "artifact_submitted",
                "artifact_pending_review",
            ]
            await repo.approve_artifact(
                artifact["id"],
                reviewer=await repo.store.get_user_by_id("reviewer-1"),
                reason="复核通过",
                expected_version="v1.0.0",
                expected_archive_sha256=artifact["archive_sha256"],
                idempotency_key="manual-review",
            )
            assert await worker.run_once() == 1
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert current["publication_status"] == "published"
            jobs = await repo.list_artifact_jobs(artifact["id"])
            assert {j["type"] for j in jobs} == {
                "publish",
                "precheck",
                "diff_graph",
                "external_review_dispatch",
                "external_review_reconcile",
                "route_review",
            }
            assert any(
                j["idempotency_key"] == f"cdn-whitelist-publish:{artifact['id']}" for j in jobs
            )
            assert any(j["idempotency_key"] == f"publish:{artifact['id']}" for j in jobs)

    asyncio.run(run())


def test_ordinary_approval_keeps_real_publish_policy_conflict(tmp_path):
    async def run():
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            policy = await enable_single_track(db, repo, worker, tmp_path)
            owner = await repo.store.get_user_by_id("owner-1")
            await CdnSubscriptions(repo.store).configure(
                "plugin-1", enabled=True, actor=owner, whitelist=False
            )
            artifact = await queue_package(repo, storage)
            await drive_to_pending_review(db, worker, artifact["id"])
            await db.execute("""INSERT INTO review_policies (id, version, schema_version, policy_sha256)
                                VALUES ('another-policy', 'p2', '1', repeat('a', 64))""")
            await db.execute(
                """INSERT INTO artifact_jobs (id, artifact_id, type, idempotency_key, policy_version_id)
                                VALUES ('reserved-job', $1, 'publish', $2, 'another-policy')""",
                artifact["id"],
                f"publish:{artifact['id']}",
            )
            with pytest.raises(ValueError, match="^idempotency_key_conflict$"):
                await repo.approve_artifact(
                    artifact["id"],
                    reviewer=await repo.store.get_user_by_id("reviewer-1"),
                    reason="复核通过",
                    expected_version="v1.0.0",
                    expected_archive_sha256=artifact["archive_sha256"],
                    idempotency_key="approve-with-conflict",
                )
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert (
                current["review_status"] == "pending_review"
                and current["policy_version_id"] == policy["id"]
            )
            assert not await repo.list_review_decisions(artifact["id"])
            assert (
                await db.fetchval(
                    "SELECT policy_version_id FROM artifact_jobs WHERE id='reserved-job'"
                )
                == "another-policy"
            )

    asyncio.run(run())


@pytest.mark.parametrize(
    "receipt",
    [
        {"repo_owner_id": str(REPOSITORY_OWNER_ID)},
        {"repo_external_id": str(REPOSITORY_ID), "repo_owner_id": "910"},
    ],
    ids=["missing-id", "wrong-owner"],
)
def test_whitelist_commit_requires_matching_platform_receipt(tmp_path, receipt):
    async def run():
        async with whitelist_market(tmp_path, legacy_github=True) as (db, repo, storage, worker):
            await db.execute("UPDATE market_plugins SET repo_external_id='' WHERE id='plugin-1'")
            artifact = await queue_package(repo, storage)
            candidate = await repo.get_publication_artifact(artifact["id"])
            assert candidate is not None
            path = tmp_path / "inspection.zip"
            await storage.download_quarantine(candidate["quarantine_key"], path)
            inspection = inspect_whitelist_archive(worker.prechecker, path, candidate, "v1.0.0")
            assert await repo.prepare_whitelist_publication(
                candidate, inspection, expected_repo_version="v1.0.0", expected_cdn_generation=7
            )
            expected_candidate = await repo.get_publication_artifact(artifact["id"])
            assert expected_candidate is not None
            with pytest.raises(ValueError, match="^cdn_whitelist_ineligible$"):
                await repo.publish_artifact(
                    artifact["id"],
                    expected_artifact=expected_candidate,
                    expected_cdn_generation=7,
                    published_key="uncommitted.zip",
                    download_url="",
                    expected_repo=REPO,
                    expected_owner_user_id="owner-1",
                    verified_archive_sha256=candidate["archive_sha256"],
                    verified_repository=receipt,
                )
            assert not await repo.list_current_publications(["plugin-1"])
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert current["published_key"] is None

    asyncio.run(run())


def test_concurrent_whitelist_approval_writes_one_decision_and_job(tmp_path):
    async def run():
        async with whitelist_market(tmp_path) as (_, repo, storage, worker):
            artifact = await queue_package(repo, storage)
            await repo.create_artifact(artifact, submission_generation=7)
            candidate = await repo.get_artifact(artifact["id"])
            assert candidate is not None
            path = tmp_path / "inspection.zip"
            await storage.download_quarantine(candidate["quarantine_key"], path)
            inspection = inspect_whitelist_archive(worker.prechecker, path, candidate, "v1.0.0")

            async def prepare():
                return await repo.prepare_whitelist_publication(
                    candidate, inspection, expected_repo_version="v1.0.0", expected_cdn_generation=7
                )

            assert await asyncio.gather(prepare(), prepare()) == [True, True]
            assert len(await repo.list_review_decisions(artifact["id"])) == 1
            assert len(await repo.list_artifact_jobs(artifact["id"])) == 1
            assert await worker.run_once() == 1
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert current["publication_status"] == "published"

    asyncio.run(run())


@pytest.mark.parametrize("terminal", ["rejected", "withdrawn"])
def test_stale_whitelist_job_preserves_terminal_decision(tmp_path, terminal):
    async def run():
        async with whitelist_market(tmp_path) as (_, repo, storage, worker):
            artifact = await queue_package(repo, storage)
            queued = await repo.get_artifact(artifact["id"])
            assert queued is not None
            path = tmp_path / "inspection.zip"
            await storage.download_quarantine(artifact["quarantine_key"], path)
            inspection = inspect_whitelist_archive(worker.prechecker, path, queued, "v1.0.0")
            await repo.transition_review_status(artifact["id"], terminal)
            assert not await repo.prepare_whitelist_publication(
                queued, inspection, expected_repo_version="v1.0.0", expected_cdn_generation=7
            )
            assert await worker.run_once() == 1
            current = await repo.get_artifact(artifact["id"])
            assert current is not None
            assert (
                current["review_status"] == terminal
                and current["publication_status"] == "unpublished"
            )
            assert not await repo.list_review_decisions(artifact["id"])

    asyncio.run(run())


def test_service_cleans_new_quarantine_when_duplicate_keeps_upload_id(tmp_path):
    async def run():
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            archive = plugin_zip()
            old_key = "artifacts/shared/source.zip"
            stored = await storage.put_quarantine(byte_stream(archive), old_key, 65536)
            old = await repo.create_artifact(
                {
                    "id": "artifact-collision",
                    "plugin_id": "plugin-1",
                    "source_type": "upload",
                    "source_repo": REPO,
                    "archive_sha256": stored.sha256,
                    "size_bytes": stored.size_bytes,
                    "quarantine_key": old_key,
                    "submitted_by": "owner-1",
                    "submitted_by_snapshot": {"github_login": "alice"},
                }
            )
            await db.execute(
                "UPDATE plugin_artifacts SET review_status='rejected' WHERE id=$1", old["id"]
            )
            plugin = await repo.store.get_plugin("plugin-1")
            user = await repo.store.get_user_by_id("owner-1")
            assert plugin is not None and user is not None
            user["_repository_authorization"] = {
                "mode": "site_admin",
                "user_id": user["id"],
                "normalized_repo": REPO,
            }
            service = ArtifactService(
                repository=repo,
                storage=storage,
                github=GithubSourceClient(),
                max_upload_bytes=65536,
            )
            new_key = build_quarantine_key(old["id"])
            try:
                with patch("app.artifacts.service.new_domain_id", return_value=old["id"]):
                    await service.submit_upload(
                        precheck_config=worker.prechecker.settings,
                        plugin=plugin,
                        user=user,
                        stream=byte_stream(archive),
                    )
            finally:
                await service.close()
            assert new_key != old_key
            assert not (storage.quarantine_root / new_key).exists()
            assert (storage.quarantine_root / old_key).exists()
            saved = await repo.get_artifact(old["id"])
            assert saved is not None and saved["quarantine_key"] == old_key

    asyncio.run(run())
