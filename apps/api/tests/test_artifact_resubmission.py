from __future__ import annotations

from anyio.from_thread import BlockingPortal
from collections.abc import AsyncIterator, Mapping
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.artifacts.github_source import ResolvedGithubSource
from app.artifacts.review_source import pinned_review_version
from app.artifacts.service import ArtifactServiceError
from app.config import load_settings
from app.git_sources.models import ResolvedGitArchiveSource
from app.main import create_app
from app.store import InMemoryMarketStore
from test_artifact_pipeline import _activate_compatible_policy, byte_stream, plugin_zip
from tests.github_access_helpers import install_github_access_double

pytestmark = pytest.mark.unit


ValueT = TypeVar("ValueT")


def _require_value(value: ValueT | None) -> ValueT:
    assert value is not None
    return value


def _app(client: TestClient) -> FastAPI:
    app = client.app
    assert isinstance(app, FastAPI)
    return app


def _portal(client: TestClient) -> BlockingPortal:
    portal = client.portal
    assert portal is not None
    return portal


def test_upload_and_github_resubmission_create_new_artifacts_and_full_precheck(
    tmp_path: Path,
) -> None:
    settings = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "ARTIFACT_SUBMISSION_RPM": "0",
            "DATABASE_URL": "postgresql://example.invalid/market",
            "REDIS_URL": "redis://example.invalid/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
        }
    )
    store = InMemoryMarketStore()
    app = create_app(settings=settings, store=store)
    install_github_access_double(app)
    owner_headers = {"x-dev-github-login": "alice"}

    with TestClient(app) as client:
        app = _app(client)
        plugin: Mapping[str, Any] = client.post(
            "/v1/plugins/registrations",
            headers=owner_headers,
            json={
                "name": "astrbot_plugin_resubmit",
                "display_name": "Resubmit",
                "desc": "Resubmission fixture",
                "author": "Alice",
                "repo": "https://github.com/alice/astrbot_plugin_resubmit",
                "tags": [],
            },
        ).json()["plugin"]
        original_zip = plugin_zip(
            main_source="VALUE = 1\n",
            name="astrbot_plugin_resubmit",
            repo=plugin["repo"],
        )
        submitted = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            files={"file": ("plugin.zip", original_zip, "application/zip")},
        )
        assert submitted.status_code == 202
        original = submitted.json()["artifact"]
        repository = _require_value(app.state.artifact_runtime.repository)
        _portal(client).call(repository.transition_review_status, original["id"], "prechecking")
        _portal(client).call(repository.transition_review_status, original["id"], "scanning")
        _portal(client).call(repository.transition_review_status, original["id"], "pending_review")

        reviewer = store.upsert_github_user(
            {"id": "reviewer-1", "login": "reviewer", "name": "Reviewer"}
        )
        store.update_user_role(reviewer["id"], "admin")
        requested = client.post(
            f"/v1/admin/artifacts/{original['id']}/request-changes",
            headers={
                "x-dev-github-login": "reviewer",
                "idempotency-key": "resubmit-request-changes",
            },
            json={"reason": "Please revise"},
        )
        assert requested.status_code == 200

        duplicate = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            data={"supersedes_artifact_id": original["id"]},
            files={"file": ("plugin.zip", original_zip, "application/zip")},
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["code"] == "resubmission_content_unchanged"

        revised_zip = plugin_zip(
            main_source="VALUE = 2\n",
            name="astrbot_plugin_resubmit",
            repo=plugin["repo"],
        )
        upload = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            data={"supersedes_artifact_id": original["id"]},
            files={"file": ("plugin.zip", revised_zip, "application/zip")},
        )
        assert upload.status_code == 202
        upload_artifact = upload.json()["artifact"]
        assert upload_artifact["id"] != original["id"]
        assert upload_artifact["supersedes_artifact_id"] == original["id"]
        assert upload_artifact["base_artifact_id"] == plugin.get("current_artifact_id")
        repeated_upload = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            data={"supersedes_artifact_id": original["id"]},
            files={"file": ("plugin.zip", revised_zip, "application/zip")},
        )
        assert repeated_upload.status_code == 202
        assert repeated_upload.json()["artifact"]["id"] == upload_artifact["id"]

        github_zip = plugin_zip(
            main_source="VALUE = 3\n",
            name="astrbot_plugin_resubmit",
            repo=plugin["repo"],
        )
        service = _require_value(app.state.artifact_runtime.service)
        github = service.github

        async def resolve(
            repo_url: str,
            requested_ref: str = "",
            *,
            default_branch_only: bool = False,
            expected_identity: tuple[str, str] | None = None,
        ) -> ResolvedGithubSource:
            del repo_url, default_branch_only, expected_identity
            return ResolvedGithubSource(
                repo_url=plugin["repo"],
                owner="alice",
                repo_name="astrbot_plugin_resubmit",
                requested_ref=requested_ref or "main",
                commit_sha="a" * 40,
            )

        async def stream_archive(
            source: ResolvedGithubSource, *, chunk_size: int = 1024 * 1024
        ) -> AsyncIterator[bytes]:
            del source, chunk_size
            yield github_zip

        github.resolve = resolve
        github.stream_archive = stream_archive
        github_response = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/github",
            headers=owner_headers,
            json={
                "source_ref": "main",
                "supersedes_artifact_id": original["id"],
            },
        )
        assert github_response.status_code == 202
        github_artifact = github_response.json()["artifact"]
        assert github_artifact["id"] not in {original["id"], upload_artifact["id"]}
        assert github_artifact["supersedes_artifact_id"] == original["id"]

        new_ids = {upload_artifact["id"], github_artifact["id"]}
        precheck_ids = {
            job["artifact_id"] for job in repository.jobs.values() if job["type"] == "precheck"
        }
        assert new_ids <= precheck_ids
        stored_original = _portal(client).call(repository.get_artifact, original["id"])
        assert stored_original is not None
        assert stored_original["review_status"] == "changes_requested"
        assert stored_original["archive_sha256"] == original["archive_sha256"]

        invalid = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            data={"supersedes_artifact_id": upload_artifact["id"]},
            files={
                "file": (
                    "plugin.zip",
                    plugin_zip(
                        main_source="VALUE = 4\n",
                        name="astrbot_plugin_resubmit",
                        repo=plugin["repo"],
                    ),
                    "application/zip",
                )
            },
        )
        assert invalid.status_code == 409
        assert invalid.json()["code"] == "superseded_artifact_invalid"


def test_direct_submission_defers_version_to_precheck_and_reuses_same_zip(
    tmp_path: Path,
) -> None:
    settings = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "ARTIFACT_SUBMISSION_RPM": "0",
            "DATABASE_URL": "postgresql://example.invalid/market",
            "REDIS_URL": "redis://example.invalid/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
        }
    )
    store = InMemoryMarketStore()
    app = create_app(settings=settings, store=store)
    install_github_access_double(app)
    owner_headers = {"x-dev-github-login": "alice"}
    old_repo_version = "0.1.0b1"
    package_version = "0.1.0-beta.5"

    with TestClient(app) as client:
        app = _app(client)
        plugin: Mapping[str, Any] = client.post(
            "/v1/plugins/registrations",
            headers=owner_headers,
            json={
                "name": "astrbot_plugin_demo",
                "display_name": "Demo",
                "desc": "Direct submission fixture",
                "author": "Alice",
                "repo": "https://github.com/alice/astrbot_plugin_demo",
                "tags": [],
            },
        ).json()["plugin"]
        plugin = _require_value(
            store.update_plugin_metadata(plugin["id"], {"repo_version": old_repo_version})
        )
        archive = plugin_zip(version=package_version)
        resolved = ResolvedGithubSource(
            repo_url=plugin["repo"],
            owner="alice",
            repo_name="astrbot_plugin_demo",
            requested_ref="main",
            commit_sha="a" * 40,
        )
        service = _require_value(app.state.artifact_runtime.service)
        github = service.github

        async def resolve(
            repo_url: str,
            requested_ref: str = "",
            *,
            default_branch_only: bool = False,
            expected_identity: tuple[str, str] | None = None,
        ) -> ResolvedGithubSource:
            del repo_url, requested_ref, default_branch_only, expected_identity
            return resolved

        async def stream_archive(
            source: ResolvedGithubSource, *, chunk_size: int = 1024 * 1024
        ) -> AsyncIterator[bytes]:
            del source, chunk_size
            yield archive

        github.resolve = resolve
        github.stream_archive = stream_archive
        response = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/github",
            headers=owner_headers,
            json={"source_ref": "main"},
        )
        assert response.status_code == 202, response.text
        artifact_id = response.json()["artifact"]["id"]
        repository = _require_value(app.state.artifact_runtime.repository)
        _portal(client).call(_activate_compatible_policy, repository)
        submitted = _require_value(_portal(client).call(repository.get_artifact, artifact_id))
        snapshot = submitted["submitted_by_snapshot"]["review_snapshot"]
        assert snapshot["observed_version"] is None
        assert snapshot["package_version"] is None
        assert snapshot["normalized_package_version"] is None

        runner = _require_value(app.state.artifact_runtime.job_runner)
        assert _portal(client).call(runner.run_once) == 1
        prechecked = _require_value(_portal(client).call(repository.get_artifact, artifact_id))
        assert prechecked["version"] == package_version
        assert pinned_review_version(prechecked) == prechecked["normalized_version"]

        job_ids = set(repository.jobs)
        repeated = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/github",
            headers=owner_headers,
            json={"source_ref": "main"},
        )
        assert repeated.status_code == 202, repeated.text
        assert repeated.json()["artifact"]["id"] == artifact_id
        assert len(repository.artifacts) == 1
        assert set(repository.jobs) == job_ids

        owner: Mapping[str, Any] = _require_value(store.get_user_by_id(plugin["owner_user_id"]))
        with pytest.raises(ArtifactServiceError) as mismatch:
            _portal(client).call(
                partial(
                    service.submit_github,
                    plugin=plugin,
                    user=owner,
                    source_ref="main",
                    resolved_source=resolved,
                    observed_version=old_repo_version,
                )
            )
        assert mismatch.value.code == "review_version_mismatch"
        assert len(repository.artifacts) == 1

        uploaded = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            files={
                "file": (
                    "plugin.zip",
                    plugin_zip(version=package_version, main_source="VALUE = 2\n"),
                    "application/zip",
                )
            },
        )
        assert uploaded.status_code == 202, uploaded.text
        upload_id = uploaded.json()["artifact"]["id"]
        upload_artifact = _require_value(_portal(client).call(repository.get_artifact, upload_id))
        upload_snapshot = upload_artifact["submitted_by_snapshot"]["review_snapshot"]
        assert upload_snapshot["observed_version"] is None
        assert upload_snapshot["package_version"] is None

        git_source = ResolvedGitArchiveSource(
            provider="github",
            repo_url=plugin["repo"],
            normalized_repo=plugin["repo"],
            full_path="alice/astrbot_plugin_demo",
            repo_name="astrbot_plugin_demo",
            requested_ref="main",
            commit_sha="b" * 40,
            archive_url="https://github.com/alice/astrbot_plugin_demo/archive/main.zip",
            repo_external_id="repo-fixture",
        )
        git_submitted = _portal(client).call(
            partial(
                service.submit_git,
                plugin=plugin,
                user=owner,
                source=git_source,
                archive_chunks=byte_stream(
                    plugin_zip(version=package_version, main_source="VALUE = 3\n")
                ),
            )
        )
        git_artifact = _require_value(
            _portal(client).call(repository.get_artifact, git_submitted["id"])
        )
        git_snapshot = git_artifact["submitted_by_snapshot"]["review_snapshot"]
        assert git_snapshot["observed_version"] is None
