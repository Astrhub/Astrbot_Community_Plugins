"""Exercise pinned publication against PostgreSQL and immutable quarantine/published ZIPs."""

import asyncio
import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypeVar
from unittest.mock import patch

import asyncpg
import pytest

from app.artifacts.jobs import ArtifactJobRunner
from app.artifacts.github_source import GithubSourceClient
from app.artifacts.publication import retry_publish_job
from app.artifacts.repository import PgArtifactRepository
from app.artifacts.service import ArtifactService, ArtifactServiceError
from app.artifacts.storage import LocalArtifactStorage, StoredObject
from app.cdn import CdnPublicationError
from test_artifact_whitelist_postgres import (
    REPO,
    drive_to_pending_review,
    enable_single_track,
    queue_package,
    whitelist_market,
)
from test_git_providers import _make_plugin_zip

pytestmark = pytest.mark.integration

REVIEWER = {"id": "reviewer-1", "role": "admin"}
T = TypeVar("T")


def _require_present(value: T | None) -> T:
    assert value is not None
    return value


async def register(
    db: asyncpg.Connection,
    repo: PgArtifactRepository,
    storage: LocalArtifactStorage,
    worker: ArtifactJobRunner,
    version: str,
    route: str,
    *,
    desc: str = "Demo",
) -> dict[str, Any]:
    await db.execute("UPDATE market_plugins SET repo_version=$1 WHERE id='plugin-1'", version)
    archive = _make_plugin_zip(repo=REPO, version=version, desc=desc)
    artifact = await queue_package(repo, storage, release_tag=version, archive=archive)
    if route == "whitelist":
        await db.execute(
            "UPDATE artifact_jobs SET available_at=now()+interval '1 day' WHERE artifact_id=$1",
            artifact["id"],
        )
    else:
        await drive_to_pending_review(db, worker, artifact["id"])
        assert (
            _require_present(await repo.get_artifact(artifact["id"]))["review_status"]
            == "pending_review"
        )
    assert artifact["archive_sha256"] == hashlib.sha256(archive).hexdigest()
    return artifact


async def approve(repo: PgArtifactRepository, artifact: Mapping[str, Any], route: str) -> None:
    if route == "manual":
        await repo.review_action(
            artifact["id"],
            actor=REVIEWER,
            action="manual_approve",
            reason="Checked original ZIP",
            archive_sha256=artifact["archive_sha256"],
            confirmed=True,
            idempotency_key=f"manual:{artifact['id']}",
        )
    elif route == "ordinary":
        await repo.approve_artifact(
            artifact["id"],
            reviewer=REVIEWER,
            reason="Reviewed precheck and scan",
            expected_version=artifact["source_ref"],
            expected_archive_sha256=artifact["archive_sha256"],
            idempotency_key=f"approve:{artifact['id']}",
        )


async def ordinary_market(
    db: asyncpg.Connection,
    repo: PgArtifactRepository | None = None,
    worker: ArtifactJobRunner | None = None,
    root: Path | None = None,
) -> None:
    await db.execute("""UPDATE market_plugins SET metadata=metadata || '{"cdn_whitelist":false}'::jsonb
                        WHERE id='plugin-1'""")
    if repo is not None and worker is not None and root is not None:
        await enable_single_track(db, repo, worker, root)


@pytest.mark.parametrize(
    ("route", "order"),
    [
        ("manual", "old_first"),
        ("manual", "new_first"),
        ("ordinary", "approved_before_update"),
        ("whitelist", "old_first"),
        ("whitelist", "new_first"),
    ],
)
def test_publish_pinned_versions(tmp_path: Path, route: str, order: str):
    async def run() -> None:
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            if route != "whitelist":
                await ordinary_market(db, repo, worker, tmp_path)
            await db.execute("UPDATE market_plugins SET status='unlisted' WHERE id='plugin-1'")
            old = await register(db, repo, storage, worker, "v1.0.0", route)
            if order == "approved_before_update":
                await approve(repo, old, route)
                # Hold the approved job while the next ZIP completes precheck.
                await db.execute(
                    "UPDATE artifact_jobs SET available_at=now()+interval '1 day' WHERE artifact_id=$1 AND type='publish'",
                    old["id"],
                )
            new = await register(db, repo, storage, worker, "v2.0.0", route)
            for item in (new, old) if order == "new_first" else (old, new):
                if item != old or order != "approved_before_update":
                    await approve(repo, item, route)
                await db.execute(
                    "UPDATE artifact_jobs SET available_at=now() WHERE artifact_id=$1 AND type='publish'",
                    item["id"],
                )
                assert await worker.run_once() == 1
                result = _require_present(await repo.get_artifact(item["id"]))
                assert (result["review_status"], result["publication_status"]) == (
                    "approved",
                    "published",
                )
                stored = _require_present(await storage.stat_published(result["published_key"]))
                assert (
                    stored.sha256 == item["archive_sha256"]
                    and stored.size_bytes == item["size_bytes"]
                )
                plugin = _require_present(await repo.store.get_plugin("plugin-1"))
                if item == old and order != "new_first":
                    assert (plugin["current_artifact_id"], plugin["status"]) == (None, "unlisted")
                else:
                    assert (plugin["current_artifact_id"], plugin["status"]) == (
                        new["id"],
                        "listed",
                    )
            assert {a["id"] for a in await repo.list_published_artifacts("plugin-1")} == {
                new["id"],
                old["id"],
            }
            # Redelivery of an already published historical ZIP never promotes it.
            await db.execute("UPDATE market_plugins SET repo_version='v1.0.0' WHERE id='plugin-1'")
            (job,) = [j for j in await repo.list_artifact_jobs(old["id"]) if j["type"] == "publish"]
            await worker._run_publish(job)
            assert (await repo.list_current_publications(["plugin-1"]))["plugin-1"]["id"] == new[
                "id"
            ]
            assert (
                await db.fetchval(
                    "SELECT count(*) FROM outbox_events WHERE aggregate_id=$1 AND event_type='artifact_published'",
                    old["id"],
                )
                == 1
            )

    asyncio.run(run())


def test_publish_retry_cannot_acquire_new_cdn_consent_at_enqueue(tmp_path: Path):
    async def run() -> None:
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            await ordinary_market(db, repo, worker, tmp_path)
            candidate = await register(db, repo, storage, worker, "v1.0.0", "manual")
            artifact_id = candidate["id"]
            await approve(repo, candidate, "manual")
            await db.execute(
                "UPDATE artifact_jobs SET status='failed' WHERE artifact_id=$1 AND type='publish'",
                artifact_id,
            )
            job = retry_publish_job(
                _require_present(await repo.get_publication_artifact(artifact_id)),
                await repo.list_artifact_jobs(artifact_id),
                suppress_email=False,
            )
            assert job["payload"]["cdn_generation"] == 7
            await db.execute(
                "UPDATE market_plugins SET metadata=jsonb_set(metadata,'{cdn_generation}','8') "
                "WHERE id='plugin-1'"
            )
            with pytest.raises(CdnPublicationError):
                await repo.enqueue_job(job)
            assert not await db.fetchval(
                "SELECT EXISTS(SELECT 1 FROM artifact_jobs WHERE idempotency_key=$1)",
                job["idempotency_key"],
            )

    asyncio.run(run())


def test_legacy_failed_unpublished_job_retries_once_with_original_consent(tmp_path: Path):
    async def run() -> None:
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            await ordinary_market(db, repo, worker, tmp_path)
            old = await register(db, repo, storage, worker, "v1.0.0", "manual")
            await approve(repo, old, "manual")
            await db.execute(
                """UPDATE artifact_jobs SET status='failed', last_error_code='repo_version_changed',
                               payload='{"expected_repo_version":"v1.0.0","cdn_generation":7}'::jsonb
                               WHERE artifact_id=$1 AND type='publish'""",
                old["id"],
            )
            await db.execute("UPDATE market_plugins SET repo_version='v2.0.0' WHERE id='plugin-1'")
            assert _require_present(await repo.get_artifact(old["id"]))["can_retry_publish"]
            retry = ArtifactService(
                repository=repo,
                storage=storage,
                github=GithubSourceClient(),
                max_upload_bytes=65536,
            ).retry_publish
            results = await asyncio.gather(
                *(retry(old["id"], reviewer=REVIEWER) for _ in range(2)), return_exceptions=True
            )
            assert sum(isinstance(r, dict) for r in results) == 1
            assert [r.code for r in results if isinstance(r, ArtifactServiceError)] == [
                "publish_not_failed"
            ]
            assert not _require_present(await repo.get_artifact(old["id"]))["can_retry_publish"]
            assert await worker.run_once() == 1
            published = _require_present(await repo.get_artifact(old["id"]))
            assert (
                published["publication_status"] == "published"
                and published["current_artifact_id"] is None
            )
            assert (
                _require_present(await storage.stat_published(published["published_key"])).sha256
                == old["archive_sha256"]
            )
            assert [d["action"] for d in await repo.list_review_decisions(old["id"])] == [
                "manual_approve",
                "retry_publish",
            ]
            assert (
                await db.fetchval(
                    "SELECT count(*) FROM outbox_events WHERE aggregate_id=$1 AND event_type='artifact_approved'",
                    old["id"],
                )
                == 1
            )

    asyncio.run(run())


@pytest.mark.parametrize(
    "change", ["selected_id", "source_commit", "withdrawn", "binding", "generation"]
)
def test_publication_rechecks_target_after_copy(tmp_path: Path, change: str):
    async def run() -> None:
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            await ordinary_market(db, repo, worker, tmp_path)
            old = await register(db, repo, storage, worker, "v1.0.0", "manual")
            other = await register(
                db, repo, storage, worker, "v1.0.0", "manual", desc="Different bytes"
            )
            await approve(repo, old, "manual")
            copy = storage.publish_if_absent

            async def copy_then_change(
                source_key: str,
                published_key: str,
                expected_sha256: str,
                expected_size_bytes: int | None = None,
            ) -> StoredObject:
                assert expected_size_bytes == old["size_bytes"]
                stored = await copy(source_key, published_key, expected_sha256, expected_size_bytes)
                if change in {"selected_id", "source_commit"}:
                    await db.execute(
                        """INSERT INTO plugin_cdn_review_requests
                        (plugin_id,generation,requested_version,observed_version,artifact_id,source_target,state)
                        VALUES ('plugin-1',7,'1.0.0','v1.0.0',$1,$2::jsonb,'submitted')""",
                        other["id"] if change == "selected_id" else old["id"],
                        {}
                        if change == "selected_id"
                        else {
                            "repo": REPO,
                            "kind": "default_branch",
                            "ref": "main",
                            "commit_sha": "e" * 40,
                        },
                    )
                elif change == "withdrawn":
                    await db.execute(
                        "UPDATE plugin_artifacts SET review_status='withdrawn' WHERE id=$1",
                        old["id"],
                    )
                elif change == "binding":
                    await db.execute(
                        "UPDATE market_git_repository_bindings SET revoked_at=now() WHERE user_id='owner-1'"
                    )
                else:
                    await db.execute(
                        """UPDATE market_plugins SET metadata=metadata || '{"cdn_generation":9}'::jsonb WHERE id='plugin-1'"""
                    )
                return stored

            with patch.object(storage, "publish_if_absent", new=copy_then_change):
                assert await worker.run_once() == 1
            current = _require_present(await repo.get_artifact(old["id"]))
            assert not current["published_key"] and current["current_artifact_id"] is None
            assert current["publication_status"] == "publish_failed"
            (job,) = [j for j in await repo.list_artifact_jobs(old["id"]) if j["type"] == "publish"]
            assert (job["status"], job["last_error_code"]) == (
                "failed",
                {
                    "selected_id": "review_target_changed",
                    "source_commit": "review_target_changed",
                    "withdrawn": "artifact_not_approved",
                    "binding": "repository_authorization_changed",
                    "generation": "cdn_disabled_or_changed",
                }[change],
            )
            if change == "withdrawn":
                assert current["review_status"] == "withdrawn" and not current["can_retry_publish"]
            (cleanup,) = [
                j for j in await repo.list_artifact_jobs(old["id"]) if j["type"] == "cleanup_orphan"
            ]
            assert cleanup["status"] == "queued"
            key = cleanup["payload"]["published_key"]
            assert (
                _require_present(await storage.stat_published(key)).sha256 == old["archive_sha256"]
            )
            handled = await worker.run_once()
            assert handled == 1, await db.fetchrow(
                "SELECT status, attempts, available_at, clock_timestamp() AS checked_at "
                "FROM artifact_jobs WHERE id=$1",
                cleanup["id"],
            )
            assert await storage.stat_published(key) is None
            if change == "selected_id":
                await approve(repo, other, "manual")
                assert await worker.run_once() == 1
                assert (
                    _require_present(await repo.get_artifact(other["id"]))["current_artifact_id"]
                    == other["id"]
                )
            if change == "generation":
                with pytest.raises(ValueError, match="cdn_disabled_or_changed"):
                    await repo.retry_publication(old["id"], reviewer=REVIEWER, suppress_email=False)

    asyncio.run(run())


def test_review_snapshot_conflicts_leave_no_approval_or_publish_job(tmp_path: Path):
    async def run() -> None:
        async with whitelist_market(tmp_path) as (db, repo, storage, worker):
            await ordinary_market(db, repo, worker, tmp_path)
            item = await register(db, repo, storage, worker, "v1.0.0", "manual")
            original = {
                "observed_version": "v1.0.0",
                "package_version": "v1.0.0",
                "normalized_package_version": "1.0.0",
                "archive_sha256": item["archive_sha256"],
                "source_repo": item["source_repo"],
                "source_ref": item["source_ref"],
                "source_commit_sha": item["source_commit_sha"],
                "cdn_generation": 7,
            }
            for field, value, code in (
                ("archive_sha256", "e" * 64, "review_snapshot_incomplete"),
                ("source_commit_sha", "f" * 40, "review_source_conflict"),
                ("observed_version", "v2.0.0", "review_version_mismatch"),
                ("cdn_generation", 6, "cdn_disabled_or_changed"),
            ):
                await db.execute(
                    "UPDATE plugin_artifacts SET submitted_by_snapshot=submitted_by_snapshot || $2::jsonb WHERE id=$1",
                    item["id"],
                    {"review_snapshot": {**original, field: value}},
                )
                if field == "cdn_generation":
                    pending_run = await repo.create_review_run(
                        {"artifact_id": item["id"], "type": "runtime", "status": "running"}
                    )
                    await approve(repo, item, "manual")
                    current = _require_present(await repo.get_artifact(item["id"]))
                    assert current["review_status"] == "withdrawn"
                    runs = await repo.list_review_runs(item["id"])
                    cancelled = next(r for r in runs if r["id"] == pending_run["id"])
                    assert (cancelled["status"], cancelled["error_code"]) == ("cancelled", code)
                    late_run = await repo.complete_review_run(
                        pending_run["id"], {"status": "succeeded", "summary": "迟到的审查结果"}
                    )
                    assert late_run == cancelled
                    assert cancelled in await repo.list_review_runs(item["id"])
                    with pytest.raises(ValueError, match="artifact_not_reviewable"):
                        await repo.create_review_run({"artifact_id": item["id"], "type": "static"})
                    (decision,) = await repo.list_review_decisions(item["id"])
                    assert decision["metadata"]["withdrawn_reason"] == code
                else:
                    with pytest.raises(ValueError) as failure:
                        await approve(repo, item, "manual")
                    assert getattr(failure.value, "code", str(failure.value)) == code
                    assert (
                        _require_present(await repo.get_artifact(item["id"]))["review_status"]
                        == "pending_review"
                    )
                    assert not await repo.list_review_decisions(item["id"])
                assert not any(
                    j["type"] == "publish" for j in await repo.list_artifact_jobs(item["id"])
                )

    asyncio.run(run())
