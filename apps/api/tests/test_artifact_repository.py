from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.artifacts.archive import PrecheckError
from app.artifacts.models import (
    ArtifactStateError,
    JobStatus,
    PublicationStatus,
    ReviewRunStatus,
    ReviewStatus,
    RuntimeDispatchStatus,
)
from app.cdn import CdnSubscriptions
from app.artifacts.repository import InMemoryArtifactRepository
from app.store import InMemoryMarketStore

pytestmark = pytest.mark.unit


def make_repository() -> tuple[InMemoryArtifactRepository, dict[str, Any], dict[str, Any]]:
    store = InMemoryMarketStore()
    user = store.upsert_github_user({"id": "100", "login": "alice", "name": "Alice"})
    plugin = store.submit_plugin(
        user,
        {
            "name": "astrbot_plugin_demo",
            "display_name": "Demo",
            "desc": "Demo plugin",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_demo",
            "tags": [],
        },
    )
    updated_plugin = store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.0.0"})
    assert updated_plugin is not None
    plugin = updated_plugin
    return InMemoryArtifactRepository(store), user, plugin


def artifact_payload(
    plugin: Mapping[str, Any], user: Mapping[str, Any], digest: str = "a"
) -> dict[str, Any]:
    return {
        "plugin_id": plugin["id"],
        "version": "v1.0.0",
        "normalized_version": "1.0.0",
        "source_type": "upload",
        "source_repo": plugin["repo"],
        "archive_sha256": digest * 64,
        "size_bytes": 128,
        "quarantine_key": f"quarantine/{digest * 8}.zip",
        "submitted_by": user["id"],
        "submitted_by_snapshot": {"github_login": user["github_login"]},
    }


async def move_to_pending_review(repo: InMemoryArtifactRepository, artifact_id: str) -> None:
    await repo.transition_review_status(artifact_id, ReviewStatus.PRECHECKING.value)
    await repo.transition_review_status(artifact_id, ReviewStatus.SCANNING.value)
    await repo.transition_review_status(artifact_id, ReviewStatus.PENDING_REVIEW.value)


def test_create_artifact_is_idempotent_by_plugin_and_sha256() -> None:
    repo, user, plugin = make_repository()
    payload = artifact_payload(plugin, user)

    first = asyncio.run(repo.create_artifact(payload))
    second = asyncio.run(repo.create_artifact(payload))

    assert first["id"] == second["id"]
    assert first["path_suffix"] == second["path_suffix"]
    assert len(repo.artifacts) == 1


def test_resubmitting_withdrawn_archive_after_relisting_creates_new_review_batch() -> None:
    async def scenario() -> None:
        repo, user, plugin = make_repository()
        repo.store.update_plugin_metadata(plugin["id"], {"cdn_enabled": True, "cdn_generation": 1})
        original_payload = artifact_payload(plugin, user)
        original_payload["submitted_by_snapshot"] = {
            "github_login": user["github_login"],
            "repository_authorization": {"binding_generation": 1},
            "review_snapshot": {"package_version": "1.0.0", "cdn_generation": 1},
        }
        original = await repo.create_artifact(original_payload)
        await repo.unlist_plugin(plugin["id"], "admin", "下架后重新审查")
        assert repo.artifacts[original["id"]]["review_status"] == ReviewStatus.WITHDRAWN.value
        assert (
            repo.artifacts[original["id"]]["submitted_by_snapshot"]["withdrawal"]["reason"]
            == "plugin_unlisted"
        )
        with pytest.raises(PrecheckError) as exc_info:
            await repo.create_artifact(
                {
                    **original_payload,
                    "id": "artifact-unlisted",
                    "quarantine_key": "quarantine/unlisted.zip",
                },
                submission_generation=2,
            )
        assert exc_info.value.code == "plugin_unlisted"
        repo.store.update_plugin_metadata(plugin["id"], {"cdn_generation": 2})
        repo.store.update_plugin_status(plugin["id"], "listed", "admin")

        with pytest.raises(PrecheckError) as exc_info:
            await repo.create_artifact(
                {
                    **original_payload,
                    "id": "artifact-git-no-package-version",
                    "source_type": "github",
                    "source_ref": "trunk",
                    "source_commit_sha": "a" * 40,
                    "submitted_by_snapshot": {
                        **original_payload["submitted_by_snapshot"],
                        "repository_authorization": {"binding_generation": 2},
                        "review_snapshot": {
                            **original_payload["submitted_by_snapshot"]["review_snapshot"],
                            "package_version": "",
                            "cdn_generation": 2,
                        },
                    },
                },
                submission_generation=2,
            )
        assert exc_info.value.code == "review_source_conflict"

        with pytest.raises(PrecheckError) as exc_info:
            await repo.create_artifact(
                {
                    **original_payload,
                    "id": "artifact-git-reuse",
                    "source_type": "github",
                    "source_ref": "trunk",
                    "source_commit_sha": "a" * 40,
                    "submitted_by_snapshot": {
                        **original_payload["submitted_by_snapshot"],
                        "review_snapshot": {
                            **original_payload["submitted_by_snapshot"]["review_snapshot"],
                            "cdn_generation": 2,
                        },
                    },
                },
                submission_generation=2,
            )
        assert exc_info.value.code == "review_source_conflict"
        assert "相同 ZIP" in str(exc_info.value)

        resubmitted = await repo.create_artifact(
            {
                **original_payload,
                "id": "artifact-resubmitted",
                "quarantine_key": "quarantine/resubmitted.zip",
                "submitted_by_snapshot": {
                    **original_payload["submitted_by_snapshot"],
                    "repository_authorization": {"binding_generation": 2},
                    "review_snapshot": {"package_version": "1.0.0", "cdn_generation": 2},
                },
            },
            submission_generation=2,
        )
        assert repo.artifacts[original["id"]]["review_status"] == ReviewStatus.WITHDRAWN.value
        assert resubmitted["review_status"] == ReviewStatus.QUARANTINED.value
        assert resubmitted["archive_sha256"] == original["archive_sha256"]
        assert resubmitted["archive_root_id"] == original["id"]
        assert resubmitted["quarantine_key"] == original["quarantine_key"]
        jobs = await repo.list_artifact_jobs(resubmitted["id"])
        assert len(jobs) == 1
        assert (jobs[0]["type"], jobs[0]["status"]) == ("precheck", JobStatus.QUEUED.value)
        assert [job["artifact_id"] for job in repo.jobs.values()] == [resubmitted["id"]]

        terminal_payload = artifact_payload(plugin, user, "b")
        terminal = await repo.create_artifact(terminal_payload)
        repo.artifacts[terminal["id"]]["review_status"] = ReviewStatus.REJECTED.value
        repeated = await repo.create_artifact(
            {
                **terminal_payload,
                "id": "artifact-rejected-repeat",
                "quarantine_key": "quarantine/rejected-repeat.zip",
            },
            submission_generation=1,
        )
        assert repeated["id"] == terminal["id"]
        assert len(repo.artifacts) == 3
        assert len(repo.jobs) == 1

    asyncio.run(scenario())


def test_legacy_plugin_unlisted_closeout_allows_same_archive_relist() -> None:
    async def scenario() -> None:
        repo, user, plugin = make_repository()
        repo.store.update_plugin_metadata(plugin["id"], {"cdn_enabled": True, "cdn_generation": 1})
        original_payload = artifact_payload(plugin, user)
        original_payload["submitted_by_snapshot"] = {
            "github_login": user["github_login"],
            "repository_authorization": {"binding_generation": 1},
            "review_snapshot": {"package_version": "1.0.0", "cdn_generation": 1},
        }
        original = await repo.create_artifact(original_payload, submission_generation=1)

        await repo.unlist_plugin(plugin["id"], "admin", "下架后重新审查")
        snapshot = dict(repo.artifacts[original["id"]]["submitted_by_snapshot"])
        assert snapshot["withdrawal"]["reason"] == "plugin_unlisted"
        snapshot.pop("withdrawal")
        repo.artifacts[original["id"]]["submitted_by_snapshot"] = snapshot
        assert any(
            job["artifact_id"] == original["id"]
            and job["status"] == JobStatus.CANCELLED.value
            and job["last_error_code"] == "plugin_unlisted"
            for job in repo.jobs.values()
        )

        repo.store.update_plugin_metadata(plugin["id"], {"cdn_generation": 2})
        repo.store.update_plugin_status(plugin["id"], "listed", "admin")
        resubmitted = await repo.create_artifact(
            {
                **original_payload,
                "id": "artifact-legacy-relist",
                "quarantine_key": "quarantine/legacy-relist.zip",
                "submitted_by_snapshot": {
                    **original_payload["submitted_by_snapshot"],
                    "repository_authorization": {"binding_generation": 2},
                    "review_snapshot": {"package_version": "1.0.0", "cdn_generation": 2},
                },
            },
            submission_generation=2,
        )
        assert resubmitted["id"] != original["id"]
        assert resubmitted["archive_root_id"] == original["id"]

    asyncio.run(scenario())


def test_author_rereview_closeout_cannot_relist_same_git_archive() -> None:
    async def scenario() -> None:
        repo, user, plugin = make_repository()
        repo.store.update_plugin_metadata(plugin["id"], {"cdn_enabled": True, "cdn_generation": 1})
        source_target = {
            "repo": plugin["repo"],
            "kind": "git_ref",
            "ref": "trunk",
            "commit_sha": "a" * 40,
            "asset_id": 0,
            "asset_name": "",
            "asset_sha256": "",
            "repo_external_id": "",
        }
        original_payload = {
            **artifact_payload(plugin, user),
            "source_type": "github",
            "source_ref": "trunk",
            "source_commit_sha": "a" * 40,
            "submitted_by_snapshot": {
                "github_login": user["github_login"],
                "repository_authorization": {"binding_generation": 1},
                "review_snapshot": {
                    "package_version": "1.0.0",
                    "cdn_generation": 1,
                    "source_target": source_target,
                },
            },
        }
        original = await repo.create_artifact(original_payload, submission_generation=1)
        await repo._withdraw_artifact_in_lock(
            original["id"],
            reason="作者重审",
            cancel_code="author_rereview",
            cancel_message="作者重审",
        )
        repo.runs["author-rereview-run"] = {
            "id": "author-rereview-run",
            "artifact_id": original["id"],
            "status": ReviewRunStatus.CANCELLED.value,
            "error_code": "author_rereview",
        }
        assert "withdrawal" not in repo.artifacts[original["id"]]["submitted_by_snapshot"]

        with pytest.raises(PrecheckError) as exc_info:
            await repo.create_artifact(
                {
                    **original_payload,
                    "id": "artifact-author-rereview-relist",
                    "quarantine_key": "quarantine/author-rereview-relist.zip",
                    "submitted_by_snapshot": {
                        **original_payload["submitted_by_snapshot"],
                        "review_snapshot": {
                            **original_payload["submitted_by_snapshot"]["review_snapshot"],
                            "cdn_generation": 2,
                        },
                    },
                },
                submission_generation=2,
            )
        assert exc_info.value.code == "review_source_conflict"

    asyncio.run(scenario())


def test_direct_unlisted_status_does_not_block_artifact_creation() -> None:
    async def scenario() -> None:
        repo, user, plugin = make_repository()
        updated = repo.store.update_plugin_status(plugin["id"], "unlisted", "admin")
        assert updated is not None
        assert updated.get("unlisted_at") is None

        created = await repo.create_artifact(
            {
                **artifact_payload(plugin, user, "b"),
                "id": "artifact-after-direct-unlist",
            }
        )
        assert created["id"] == "artifact-after-direct-unlist"
        assert created["review_status"] == ReviewStatus.QUARANTINED.value

    asyncio.run(scenario())


def test_concurrent_decisions_create_only_one_terminal_decision() -> None:
    repo, user, plugin = make_repository()

    async def scenario() -> tuple[
        dict[str, Any] | None | BaseException,
        dict[str, Any] | None | BaseException,
    ]:
        artifact = await repo.create_artifact(artifact_payload(plugin, user))
        await move_to_pending_review(repo, artifact["id"])
        return await asyncio.gather(
            repo.decide_artifact(
                artifact["id"],
                action="approve",
                target_status="approved",
                reason="pass",
                reviewer={"id": "admin-1", "internal_username": "admin1"},
                idempotency_key="decision-1",
            ),
            repo.decide_artifact(
                artifact["id"],
                action="approve",
                target_status="approved",
                reason="pass",
                reviewer={"id": "admin-2", "internal_username": "admin2"},
                idempotency_key="decision-2",
            ),
            return_exceptions=True,
        )

    results = asyncio.run(scenario())

    decisions: list[dict[str, Any]] = []
    errors: list[ArtifactStateError] = []
    for item in results:
        if isinstance(item, ArtifactStateError):
            errors.append(item)
        elif isinstance(item, dict):
            decisions.append(item)
        else:
            pytest.fail(f"Unexpected concurrent decision result: {item!r}")

    assert len(decisions) == 1
    assert len(errors) == 1
    assert errors[0].code == "artifact_already_decided"
    assert len(repo.decisions) == 1


def test_same_decision_idempotency_key_returns_existing_result() -> None:
    repo, user, plugin = make_repository()

    async def scenario() -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        artifact = await repo.create_artifact(artifact_payload(plugin, user))
        await move_to_pending_review(repo, artifact["id"])
        kwargs = {
            "action": "reject",
            "target_status": "rejected",
            "reason": "unsafe",
            "reviewer": {"id": "admin", "internal_username": "admin"},
            "idempotency_key": "same-decision",
        }
        return (
            await repo.decide_artifact(artifact["id"], **kwargs),
            await repo.decide_artifact(artifact["id"], **kwargs),
        )

    first, second = asyncio.run(scenario())

    assert first and second
    assert first["id"] == second["id"]
    assert len(repo.decisions) == 1


def test_workers_claim_distinct_jobs_and_reclaim_expired_lease() -> None:
    repo, user, plugin = make_repository()

    async def scenario() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        artifact = await repo.create_artifact(artifact_payload(plugin, user))
        for suffix in ("one", "two"):
            await repo.enqueue_job(
                {
                    "artifact_id": artifact["id"],
                    "type": "precheck",
                    "idempotency_key": f"precheck-{suffix}",
                }
            )
        first, second = await asyncio.gather(
            repo.claim_jobs("worker-a", 1, 60),
            repo.claim_jobs("worker-b", 1, 60),
        )
        expired_job = first[0]
        repo.jobs[expired_job["id"]]["lease_expires_at"] = (
            datetime.now(UTC) - timedelta(seconds=1)
        ).isoformat()
        reclaimed = await repo.claim_jobs("worker-c", 1, 60)
        return first, second, reclaimed

    first, second, reclaimed = asyncio.run(scenario())

    assert first[0]["id"] != second[0]["id"]
    assert reclaimed[0]["id"] == first[0]["id"]
    assert reclaimed[0]["lease_owner"] == "worker-c"
    assert reclaimed[0]["attempts"] == 2


def test_outbox_deduplicates_events() -> None:
    repo, _, _ = make_repository()
    payload = {
        "event_type": "artifact_pending_review",
        "aggregate_type": "artifact",
        "aggregate_id": "artifact-1",
        "dedupe_key": "artifact-1:pending",
    }

    first = asyncio.run(repo.enqueue_outbox(payload))
    second = asyncio.run(repo.enqueue_outbox(payload))

    assert first["id"] == second["id"]
    assert len(repo.outbox) == 1


def test_site_notifications_are_idempotent_by_outbox_event() -> None:
    store = InMemoryMarketStore()
    user = store.upsert_github_user({"id": "100", "login": "alice", "name": "Alice"})
    metadata = {"outbox_event_id": "outbox-1"}

    first = store.create_notification_once(
        user["id"], "title", "body", "plugin_artifact", metadata, "outbox-1"
    )
    second = store.create_notification_once(
        user["id"], "title", "body", "plugin_artifact", metadata, "outbox-1"
    )

    assert first["id"] == second["id"]
    assert len(store.list_notifications(user["id"])) == 1


def test_legacy_package_cannot_publish_after_listing_transfer() -> None:
    repo, user, plugin = make_repository()

    async def scenario() -> None:
        item = await repo.create_artifact(
            {**artifact_payload(plugin, user), "tree_sha256": "b" * 64}
        )
        repo.artifacts[item["id"]].update(review_status="approved", publication_status="publishing")
        plugin_row = repo.store.get_plugin(plugin["id"])
        assert plugin_row is not None
        plugin_row["owner_user_id"] = "new-owner"
        with pytest.raises(ValueError, match="repository_authorization_changed"):
            await repo.publish_artifact(
                item["id"], expected_artifact=item, published_key="never.zip", download_url=""
            )
        current_plugin = repo.store.get_plugin(plugin["id"])
        assert current_plugin is not None
        assert not current_plugin.get("current_artifact_id")

    asyncio.run(scenario())


def test_only_one_artifact_can_publish_the_same_plugin_version() -> None:
    repo, user, plugin = make_repository()

    async def scenario() -> None:
        first = await repo.create_artifact(artifact_payload(plugin, user, "a"))
        second = await repo.create_artifact(artifact_payload(plugin, user, "b"))
        repo.artifacts[first["id"]].update(review_status="approved", tree_sha256="b" * 64)
        await repo.transition_publication_status(first["id"], PublicationStatus.PUBLISHING.value)
        first_for_publish = await repo.get_artifact(first["id"])
        assert first_for_publish is not None
        await repo.publish_artifact(
            first["id"],
            expected_artifact=first_for_publish,
            published_key="100/demo/v1/first.zip",
            download_url="https://cdn.example.com/first.zip",
        )
        repo.artifacts[second["id"]].update(review_status="approved", tree_sha256="b" * 64)
        await repo.transition_publication_status(second["id"], PublicationStatus.PUBLISHING.value)
        second_for_publish = await repo.get_artifact(second["id"])
        assert second_for_publish is not None
        with pytest.raises(ValueError, match="published_version_conflict"):
            await repo.publish_artifact(
                second["id"],
                expected_artifact=second_for_publish,
                published_key="100/demo/v1/second.zip",
                download_url="https://cdn.example.com/second.zip",
            )

    asyncio.run(scenario())

    current_plugin = repo.store.get_plugin(plugin["id"])
    assert current_plugin is not None
    assert current_plugin["current_artifact_id"] in repo.artifacts


def test_revoke_request_atomically_hides_release_and_supports_retry() -> None:
    repo, user, plugin = make_repository()

    async def scenario() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        artifact = await repo.create_artifact(artifact_payload(plugin, user))
        repo.artifacts[artifact["id"]].update(review_status="approved", tree_sha256="b" * 64)
        await repo.transition_publication_status(artifact["id"], PublicationStatus.PUBLISHING.value)
        artifact_for_publish = await repo.get_artifact(artifact["id"])
        assert artifact_for_publish is not None
        await repo.publish_artifact(
            artifact["id"],
            expected_artifact=artifact_for_publish,
            published_key="100/demo/v1/demo.zip",
            download_url="https://cdn.example.com/demo.zip",
        )
        first = await repo.request_revoke_artifact(
            artifact["id"],
            reason="critical finding",
            reviewer={"id": "admin", "internal_username": "admin"},
            idempotency_key="revoke-once",
        )
        repeated = await repo.request_revoke_artifact(
            artifact["id"],
            reason="critical finding",
            reviewer={"id": "admin", "internal_username": "admin"},
            idempotency_key="revoke-once",
        )
        await repo.transition_publication_status(
            artifact["id"], PublicationStatus.REVOKE_FAILED.value
        )
        retried = await repo.request_revoke_artifact(
            artifact["id"],
            reason="retry critical revocation",
            reviewer={"id": "admin", "internal_username": "admin"},
            idempotency_key="revoke-retry",
        )
        assert first is not None
        assert repeated is not None
        assert retried is not None
        return first, repeated, retried

    first, repeated, retried = asyncio.run(scenario())

    assert first["publication_status"] == PublicationStatus.REVOKING.value
    assert repeated["publication_status"] == PublicationStatus.REVOKING.value
    assert retried["publication_status"] == PublicationStatus.REVOKING.value
    unlisted_plugin = repo.store.get_plugin(plugin["id"])
    assert unlisted_plugin is not None
    assert unlisted_plugin["status"] == "unlisted"
    assert len([job for job in repo.jobs.values() if job["type"] == "revoke"]) == 2
    assert len([item for item in repo.decisions.values() if item["action"] == "revoke"]) == 2


def test_runtime_cancellation_without_withdrawal_allows_final_result() -> None:
    async def scenario() -> None:
        repo, user, plugin = make_repository()
        artifact = await repo.create_artifact(artifact_payload(plugin, user))
        run = await repo.create_review_run(
            {
                "artifact_id": artifact["id"],
                "type": "runtime",
                "status": "cancelled",
                "error_code": "runtime_cancelled",
            }
        )
        result = await repo.complete_review_run(
            run["id"], {"status": "failed", "error_code": "runtime_cancelled"}
        )
        assert result is not None and result["status"] == "failed"
        assert repo.runs[run["id"]] == result

    asyncio.run(scenario())


def test_unlist_plugin_closes_all_active_work_and_ignores_late_callback() -> None:
    async def scenario() -> None:
        repo, user, plugin = make_repository()
        active_states = [
            ReviewStatus.QUARANTINED.value,
            ReviewStatus.PRECHECKING.value,
            ReviewStatus.SCANNING.value,
            ReviewStatus.PENDING_REVIEW.value,
            ReviewStatus.PROCESSING_FAILED.value,
        ]
        active_ids: list[str] = []
        for index, state in enumerate(active_states, start=1):
            artifact = await repo.create_artifact(artifact_payload(plugin, user, str(index)))
            artifact_id = artifact["id"]
            repo.artifacts[artifact_id]["review_status"] = state
            active_ids.append(artifact_id)
            job = await repo.enqueue_job(
                {
                    "artifact_id": artifact_id,
                    "type": "precheck",
                    "idempotency_key": f"unlist-precheck-{index}",
                }
            )
            repo.jobs[job["id"]].update(
                status=JobStatus.RUNNING.value,
                lease_owner="worker-1",
                lease_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            )

        run = await repo.create_review_run(
            {
                "artifact_id": active_ids[0],
                "type": "runtime",
                "status": ReviewRunStatus.QUEUED.value,
            }
        )
        dispatch = await repo.create_runtime_dispatch(
            {
                "artifact_id": active_ids[0],
                "run_id": run["id"],
                "request": {"schema_version": "1", "artifact_sha256": "1" * 64},
                "request_sha256": "2" * 64,
            }
        )
        repo.dispatches[dispatch["id"]].update(
            status=RuntimeDispatchStatus.RUNNING.value,
            lease_owner="runner-1",
            lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        now = datetime.now(UTC)
        request = await repo.create_external_review_request(
            {
                "request_id": "unlist-external-1",
                "artifact_id": active_ids[0],
                "attempt": 1,
                "reviewer_id": "reviewer-1",
                "policy_version_id": "policy-1",
                "source_snapshot": {"archive_sha256": "1" * 64},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "3" * 64,
                "queue_deadline_at": now + timedelta(minutes=30),
                "deadline_at": now + timedelta(minutes=35),
            }
        )

        preserved: dict[str, dict[str, Any]] = {}
        for index, state in enumerate(
            (
                ReviewStatus.CHANGES_REQUESTED.value,
                ReviewStatus.APPROVED.value,
                ReviewStatus.REJECTED.value,
                ReviewStatus.WITHDRAWN.value,
            ),
            start=10,
        ):
            artifact = await repo.create_artifact(artifact_payload(plugin, user, str(index)))
            repo.artifacts[artifact["id"]]["review_status"] = state
            if state == ReviewStatus.APPROVED.value:
                repo.artifacts[artifact["id"]]["publication_status"] = (
                    PublicationStatus.PUBLISHED.value
                )
            preserved[artifact["id"]] = dict(repo.artifacts[artifact["id"]])
        published_id = next(
            artifact_id
            for artifact_id, before in preserved.items()
            if before["publication_status"] == PublicationStatus.PUBLISHED.value
        )
        revoke_job = await repo.enqueue_job(
            {
                "artifact_id": published_id,
                "type": "revoke",
                "idempotency_key": "published-revoke-preserved",
            }
        )
        cleanup_job = await repo.enqueue_job(
            {
                "artifact_id": published_id,
                "type": "cleanup_orphan",
                "payload": {"published_key": "published/preserved.zip"},
                "idempotency_key": "published-cleanup-preserved",
            }
        )
        repo.jobs[cleanup_job["id"]].update(
            status=JobStatus.RUNNING.value,
            lease_owner="cleanup-worker",
            lease_expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        )
        published_run = await repo.create_review_run(
            {
                "artifact_id": published_id,
                "type": "runtime",
                "status": ReviewRunStatus.RUNNING.value,
            }
        )
        published_dispatch = {
            "id": "published-dispatch-preserved",
            "artifact_id": published_id,
            "run_id": published_run["id"],
            "request": {"schema_version": "1", "artifact_sha256": "5" * 64},
            "request_sha256": "6" * 64,
            "status": RuntimeDispatchStatus.RUNNING.value,
            "lease_owner": "runtime-worker",
            "lease_expires_at": datetime.now(UTC) + timedelta(minutes=5),
        }
        repo.dispatches[published_dispatch["id"]] = published_dispatch
        published_request = await repo.create_external_review_request(
            {
                "request_id": "published-external-preserved",
                "artifact_id": published_id,
                "attempt": 1,
                "reviewer_id": "reviewer-1",
                "policy_version_id": "policy-1",
                "source_snapshot": {},
                "target_snapshot": {},
                "request_body": b"{}",
                "request_sha256": "7" * 64,
                "queue_deadline_at": datetime.now(UTC) + timedelta(minutes=30),
                "deadline_at": datetime.now(UTC) + timedelta(minutes=35),
            }
        )

        subscriptions = CdnSubscriptions(repo.store)
        subscription = {
            "plugin_id": plugin["id"],
            "generation": 1,
            "authorization": {},
            "requested_version": "1.0.0",
            "state": "running",
            "artifact_id": None,
            "lease_id": "subscription-lease",
            "lease_until": now + timedelta(minutes=5),
            "last_error_code": "",
        }
        subscriptions.rows[plugin["id"]] = subscription
        for index, state in enumerate(
            ("awaiting_observation", "queued", "running", "error"), start=1
        ):
            subscriptions.requests[(plugin["id"], 1, f"1.{index}")] = {
                "plugin_id": plugin["id"],
                "generation": 1,
                "requested_version": f"1.{index}",
                "observed_version": f"v1.{index}",
                "state": state,
                "lease_id": f"lease-{index}",
                "lease_until": now + timedelta(minutes=5),
                "last_error_code": "",
                "available_at": now,
            }

        result = await repo.unlist_plugin(plugin["id"], "admin-1", "下架测试")
        assert result is not None and result["status"] == "unlisted"
        for artifact_id in active_ids:
            assert repo.artifacts[artifact_id]["review_status"] == ReviewStatus.WITHDRAWN.value
            artifact_jobs = [job for job in repo.jobs.values() if job["artifact_id"] == artifact_id]
            assert artifact_jobs and all(
                job["status"] == JobStatus.CANCELLED.value for job in artifact_jobs
            )
        (cancelled,) = await repo.list_review_runs(active_ids[0])
        assert cancelled["status"] == ReviewRunStatus.CANCELLED.value
        assert cancelled["error_code"] == "plugin_unlisted"
        late_run = await repo.complete_review_run(
            run["id"], {"status": "succeeded", "summary": "迟到的审查结果"}
        )
        assert late_run == cancelled
        with pytest.raises(ValueError, match="artifact_not_reviewable"):
            await repo.create_review_run({"artifact_id": active_ids[0], "type": "static"})
        assert await repo.list_review_runs(active_ids[0]) == [cancelled]
        assert repo.dispatches[dispatch["id"]]["status"] == RuntimeDispatchStatus.CANCELLED.value
        closed = await repo.get_external_review_request(request["request_id"])
        assert closed is not None
        assert closed["request_state"] == "cancelled"
        assert closed["terminal_reason"] == "plugin_unlisted"
        assert closed["next_reconcile_at"] is None
        assert all(item["state"] == "blocked" for item in subscriptions.requests.values())
        assert all(
            item["last_error_code"] == "plugin_unlisted" for item in subscriptions.requests.values()
        )
        assert subscriptions.rows[plugin["id"]]["state"] == "blocked"
        assert subscriptions.rows[plugin["id"]]["lease_id"] == ""
        for artifact_id, before in preserved.items():
            assert repo.artifacts[artifact_id]["review_status"] == before["review_status"]
            assert repo.artifacts[artifact_id]["publication_status"] == before["publication_status"]
        assert repo.jobs[revoke_job["id"]]["status"] == JobStatus.QUEUED.value
        assert repo.jobs[cleanup_job["id"]]["status"] == JobStatus.RUNNING.value
        assert repo.runs[published_run["id"]]["status"] == ReviewRunStatus.RUNNING.value
        assert (
            repo.dispatches[published_dispatch["id"]]["status"]
            == RuntimeDispatchStatus.RUNNING.value
        )
        assert repo.dispatches[published_dispatch["id"]]["lease_owner"] == "runtime-worker"
        preserved_request = await repo.get_external_review_request(published_request["request_id"])
        assert preserved_request is not None
        assert preserved_request["request_state"] == "active"
        assert await repo.list_review_queue(review_status="", risk_level="") == []

        late = await repo.apply_external_review_report(
            request_id=request["request_id"],
            attempt=1,
            sequence=1,
            status="completed",
            raw_body=b"{}",
            body_sha256="4" * 64,
            report={"artifact_id": active_ids[0], "policy_version_id": "policy-1"},
        )
        assert late["applied"] is False and late["reason"] == "stale_request"
        with pytest.raises(ValueError, match="artifact_not_reviewable"):
            await repo.enqueue_job(
                {
                    "artifact_id": active_ids[0],
                    "type": "precheck",
                    "idempotency_key": "unlist-late-job",
                }
            )
        claimed_after_unlist = await repo.claim_jobs("worker-2", 10, 60)
        assert [job["id"] for job in claimed_after_unlist] == [revoke_job["id"]]

        repeated = await repo.unlist_plugin(plugin["id"], "admin-1", "重复下架")
        assert repeated is not None and repeated["status"] == "unlisted"
        assert all(item["state"] == "blocked" for item in subscriptions.requests.values())

    asyncio.run(scenario())
