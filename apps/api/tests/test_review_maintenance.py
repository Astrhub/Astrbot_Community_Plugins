"""Review maintenance switch: reject new review batches, keep accepted work running."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import github_app as github
from app import main
from app.artifacts.external_review import ExternalReviewClient
from app.artifacts.jobs import ArtifactJobRunner
from app.artifacts.repository import InMemoryArtifactRepository
from app.artifacts.review_source import ReviewSource
from app.artifacts.runtime import ArtifactRuntime
from app.artifacts.service import ArtifactService
from app.cdn import CdnSubscriptions, process_cdn_reviews
from app.config import Settings, load_settings
from app.main import create_app
from app.store import InMemoryMarketStore
from test_artifact_pipeline import (
    _MemoryRedis,
    _activate_compatible_policy,
    _external_settings,
    _make_external_transport,
    _pem_pair,
    byte_stream,
    plugin_zip,
)
from tests.github_access_helpers import install_github_access_double

pytestmark = pytest.mark.unit

RecordT = TypeVar("RecordT")


def _require_record(value: RecordT | None) -> RecordT:
    if value is None:
        raise AssertionError("expected store record")
    return value


def _repository(runtime: ArtifactRuntime) -> InMemoryArtifactRepository:
    repository = runtime.repository
    if not isinstance(repository, InMemoryArtifactRepository):
        raise AssertionError("in-memory artifact repository is required")
    return repository


def _job_runner(runtime: ArtifactRuntime) -> ArtifactJobRunner:
    runner = runtime.job_runner
    if not isinstance(runner, ArtifactJobRunner):
        raise AssertionError("artifact job runner is required")
    return runner


def _service(runtime: ArtifactRuntime) -> ArtifactService:
    service = runtime.service
    if not isinstance(service, ArtifactService):
        raise AssertionError("artifact service is required")
    return service


REPO = "https://github.com/alice/astrbot_plugin_demo"
HOOK = "/v1/webhooks/github-app"


def _settings(tmp_path: Path, *, rpm: str = "1", maintenance: bool = False) -> Settings:
    return load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "ARTIFACT_SUBMISSION_RPM": rpm,
            "ARTIFACT_REVIEW_MAINTENANCE": "true" if maintenance else "false",
            "DATABASE_URL": "postgresql://example.invalid/market",
            "REDIS_URL": "redis://example.invalid/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "PLUGIN_AUTO_APPROVE_ENABLED": "true",
            "EMAIL_PROVIDER": "disabled",
            "WEB_URL": "https://plugins.example.test",
        }
    )


def _market(
    tmp_path: Path, *, rpm: str = "1", maintenance: bool = False
) -> tuple[FastAPI, InMemoryMarketStore]:
    store = InMemoryMarketStore()
    app = create_app(_settings(tmp_path, rpm=rpm, maintenance=maintenance), store)
    install_github_access_double(app)
    return app, store


def _set_maintenance(app: FastAPI, enabled: bool) -> None:
    runtime = app.state.artifact_runtime
    runtime.config = replace(runtime.config, review_maintenance=enabled)


def _register(
    client: TestClient, *, login: str = "alice", name: str = "astrbot_plugin_demo"
) -> dict[str, Any]:
    response = client.post(
        "/v1/plugins/registrations",
        headers={"x-dev-github-login": login},
        json={
            "name": name,
            "display_name": "Demo",
            "desc": "Maintenance fixture",
            "author": "Alice",
            "repo": REPO if login == "alice" else f"https://github.com/{login}/{name}",
            "tags": [],
            "category": "other",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["plugin"]


def _upload(client: TestClient, plugin_id: str, *, login: str = "alice") -> httpx.Response:
    return client.post(
        f"/v1/plugins/{plugin_id}/artifacts/upload",
        headers={"x-dev-github-login": login},
        files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
    )


def _assert_maintenance(response: httpx.Response) -> None:
    assert response.status_code == 503, response.text
    assert response.headers["retry-after"] == "300"
    cache_control = response.headers["cache-control"]
    assert "no-store" in cache_control and "private" in cache_control
    payload = response.json()
    assert payload["code"] == "artifact_review_maintenance"
    assert payload["message"]


def _storage_files(tmp_path: Path) -> list[str]:
    root = tmp_path / "storage"
    if not root.exists():
        return []
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


def test_review_maintenance_config_defaults_off_and_is_not_public(tmp_path: Path) -> None:
    default = load_settings({})
    assert default.artifacts.review_maintenance is False
    assert "review_maintenance" not in default.artifacts.public_status(default.database_url)

    enabled = load_settings({"ARTIFACT_REVIEW_MAINTENANCE": "true"})
    assert enabled.artifacts.review_maintenance is True
    assert "review_maintenance" not in enabled.artifacts.public_status(enabled.database_url)


def test_maintenance_rejects_manual_github_refresh_without_side_effects(tmp_path: Path) -> None:
    app, store = _market(tmp_path, rpm="0")
    with TestClient(app) as client:
        plugin = _register(client)
        reviewer = store.upsert_github_user({"id": "200", "login": "reviewer", "name": "R"})
        store.update_user_role(reviewer["id"], "admin")
        enabled = client.patch(
            f"/v1/plugins/{plugin['id']}/cdn",
            headers={"x-dev-github-login": "alice"},
            json={"enabled": True},
        )
        assert enabled.status_code == 200, enabled.text
        runtime = app.state.artifact_runtime
        repository = _repository(runtime)
        before_plugin = store.get_plugin(plugin["id"])
        before_user = store.get_user_by_github_login("alice")
        before_artifacts = deepcopy(repository.artifacts)
        before_jobs = deepcopy(repository.jobs)
        _set_maintenance(app, True)

        client.headers["Origin"] = "http://localhost:3000"
        cross_origin = client.post(
            f"/v1/plugins/{plugin['id']}/refresh-github",
            headers={"x-dev-github-login": "alice"},
        )
        _assert_maintenance(cross_origin)
        assert "retry-after" in cross_origin.headers["access-control-expose-headers"].lower()
        _assert_maintenance(
            client.post(
                f"/v1/plugins/{plugin['id']}/refresh-github",
                headers={"x-dev-github-login": "alice"},
                json={
                    "github_token": "ghp_fixture",
                    "save_token": True,
                    "refresh_interval_seconds": 900,
                },
            )
        )
        _assert_maintenance(
            client.post(
                f"/v1/admin/plugins/{plugin['id']}/refresh-github",
                headers={"x-dev-github-login": "reviewer"},
                json={
                    "github_token": "ghp_fixture",
                    "save_token": True,
                    "refresh_interval_seconds": 900,
                },
            )
        )
        assert store.get_plugin(plugin["id"]) == before_plugin
        assert store.get_user_by_github_login("alice") == before_user
        assert repository.artifacts == before_artifacts
        assert repository.jobs == before_jobs


def test_maintenance_rejects_new_intake_before_quota_storage_or_queue(tmp_path: Path) -> None:
    app, store = _market(tmp_path, rpm="1")
    with TestClient(app) as client:
        plugin = _register(client)
        reviewer = store.upsert_github_user({"id": "200", "login": "reviewer", "name": "R"})
        store.update_user_role(reviewer["id"], "admin")
        _set_maintenance(app, True)
        before = _storage_files(tmp_path)

        cdn_submission = client.post(
            "/v1/plugins/submissions",
            headers={"x-dev-github-login": "alice"},
            json={
                "name": "astrbot_plugin_cdn_new",
                "repo": "https://github.com/alice/astrbot_plugin_cdn_new",
                "desc": "CDN submission",
                "author": "Alice",
                "cdn_enabled": True,
            },
        )
        _assert_maintenance(cdn_submission)
        alice = _require_record(store.get_user_by_github_login("alice"))
        assert store.get_owned_plugin_by_name(alice["id"], "astrbot_plugin_cdn_new") is None

        plain_submission = client.post(
            "/v1/plugins/submissions",
            headers={"x-dev-github-login": "alice"},
            json={
                "name": "astrbot_plugin_plain",
                "repo": "https://github.com/alice/astrbot_plugin_plain",
                "desc": "Plain submission",
                "author": "Alice",
            },
        )
        assert plain_submission.status_code == 201, plain_submission.text
        assert plain_submission.json()["status"] == "listed"

        _assert_maintenance(_upload(client, plugin["id"]))
        _assert_maintenance(_upload(client, plugin["id"]))
        _assert_maintenance(
            client.post(
                f"/v1/plugins/{plugin['id']}/artifacts/github",
                headers={"x-dev-github-login": "alice"},
                json={},
            )
        )
        _assert_maintenance(
            client.post(
                "/v1/artifacts/artifact_missing/author-rereview",
                headers={"x-dev-github-login": "alice"},
                json={"idempotency_key": str(uuid.uuid4())},
            )
        )
        _assert_maintenance(
            client.post(
                "/v1/admin/artifacts/artifact_missing/review-action",
                headers={"x-dev-github-login": "reviewer"},
                json={
                    "action": "retry_review",
                    "reason": "maintenance retry",
                    "archive_sha256": "a" * 64,
                    "confirmed": True,
                    "idempotency_key": "maintenance-retry",
                },
            )
        )

        disabled = client.patch(
            f"/v1/plugins/{plugin['id']}/cdn",
            headers={"x-dev-github-login": "alice"},
            json={"enabled": False},
        )
        assert disabled.status_code == 200, disabled.text
        assert disabled.json()["cdn_enabled"] is False
        _assert_maintenance(
            client.patch(
                f"/v1/plugins/{plugin['id']}/cdn",
                headers={"x-dev-github-login": "alice"},
                json={"enabled": True},
            )
        )
        plugin_after = store.get_plugin(plugin["id"])
        assert plugin_after is not None
        assert plugin_after["cdn_enabled"] is False
        assert client.get("/plugins.json").status_code == 200
        assert client.get("/v1/plugins").status_code == 200

        assert store.get_user_by_github_login("alice") is not None
        runtime = app.state.artifact_runtime
        repository = _repository(runtime)
        assert repository.artifacts == {}
        assert repository.jobs == {}
        assert _storage_files(tmp_path) == before

        _set_maintenance(app, False)
        reenabled = client.patch(
            f"/v1/plugins/{plugin['id']}/cdn",
            headers={"x-dev-github-login": "alice"},
            json={"enabled": True},
        )
        assert reenabled.status_code == 200, reenabled.text
        first = _upload(client, plugin["id"])
        assert first.status_code == 202, first.text
        limited = _upload(client, plugin["id"])
        assert limited.status_code == 429
        assert limited.json()["code"] == "artifact_submission_rate_limited"


def test_accepted_jobs_and_manual_approval_publish_during_maintenance(tmp_path: Path) -> None:
    app, store = _market(tmp_path, rpm="0")
    with TestClient(app) as client:
        runtime = app.state.artifact_runtime
        repository = _repository(runtime)
        job_runner = _job_runner(runtime)
        asyncio.run(_activate_compatible_policy(repository))
        market_pem, peer_pub_pem, _, peer_priv = _pem_pair()
        ext_settings = _external_settings(
            tmp_path / "external",
            market_pem=market_pem,
            peer_pub_pem=peer_pub_pem,
        ).artifacts.external_review
        ext_client = ExternalReviewClient(
            ext_settings,
            transport=_make_external_transport(repository=repository, peer_priv=peer_priv),
        )
        job_runner.redis_client = _MemoryRedis()
        job_runner.configure_advanced_review(True)
        job_runner.update_external_review_settings(ext_settings, external_review_client=ext_client)

        plugin = _register(client)
        reviewer = store.upsert_github_user({"id": "200", "login": "reviewer", "name": "R"})
        store.update_user_role(reviewer["id"], "admin")
        uploaded = _upload(client, plugin["id"])
        assert uploaded.status_code == 202, uploaded.text
        artifact_id = uploaded.json()["artifact"]["id"]
        archive_sha256 = uploaded.json()["artifact"]["archive_sha256"]
        assert asyncio.run(job_runner.run_once()) == 1
        assert asyncio.run(job_runner.run_once()) == 1
        assert asyncio.run(job_runner.run_once()) == 1
        req = asyncio.run(repository.get_active_external_review_request(artifact_id))
        assert req is not None
        repository.external_review_requests[req["request_id"]]["next_reconcile_at"] = (
            datetime.now(UTC) - timedelta(seconds=1)
        ).isoformat()
        assert asyncio.run(job_runner.run_once()) == 1
        assert asyncio.run(job_runner.run_once()) == 1
        artifact = asyncio.run(repository.get_artifact(artifact_id))
        assert artifact is not None
        assert artifact["review_status"] == "pending_review"

        _set_maintenance(app, True)
        comment = client.post(
            f"/v1/admin/artifacts/{artifact_id}/review-action",
            headers={"x-dev-github-login": "reviewer"},
            json={
                "action": "comment",
                "reason": "maintenance comment",
                "archive_sha256": archive_sha256,
                "idempotency_key": "maintenance-comment",
            },
        )
        assert comment.status_code == 200, comment.text
        approve = client.post(
            f"/v1/admin/artifacts/{artifact_id}/review-action",
            headers={"x-dev-github-login": "reviewer"},
            json={
                "action": "manual_approve",
                "reason": "maintenance approval",
                "archive_sha256": archive_sha256,
                "confirmed": True,
                "idempotency_key": "maintenance-approve",
            },
        )
        assert approve.status_code == 200, approve.text
        assert approve.json()["artifact"]["review_status"] == "approved"
        assert any(
            job["type"] == "publish" and job["status"] == "queued"
            for job in repository.jobs.values()
        )
        assert asyncio.run(job_runner.run_once()) == 1
        detail = client.get(f"/v1/artifacts/{artifact_id}", headers={"x-dev-github-login": "alice"})
        assert detail.status_code == 200, detail.text
        assert detail.json()["artifact"]["publication_status"] == "published"
        assert (
            client.get("/v1/me/artifacts", headers={"x-dev-github-login": "alice"}).status_code
            == 200
        )


def test_cdn_worker_does_not_claim_during_maintenance_and_resumes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, store = _market(tmp_path, rpm="0")
    metadata = AsyncMock(
        return_value={
            "version": "v1.0.0",
            "_review_source": ReviewSource(
                "https://github.com/Alice/AstrBot_Plugin_Demo",
                "default_branch",
                "Main",
                "a" * 40,
                repo_external_id="repo-fixture",
            ),
        }
    )
    monkeypatch.setattr(main, "fetch_plugin_github_metadata", metadata)
    original_claim = CdnSubscriptions.claim
    claim_rows: list[list[dict[str, Any]]] = []

    async def tracked_claim(self: CdnSubscriptions, limit: int) -> list[dict[str, Any]]:
        rows = await original_claim(self, limit)
        claim_rows.append(
            [
                {
                    "requested_version": row["requested_version"],
                    "generation": row["generation"],
                    "source_target": deepcopy(row["source_target"]),
                    "authorization": deepcopy(row["authorization"]),
                }
                for row in rows
            ]
        )
        return rows

    monkeypatch.setattr(CdnSubscriptions, "claim", tracked_claim)

    with TestClient(app) as client:
        submitted = client.post(
            "/v1/plugins/submissions",
            headers={"x-dev-github-login": "alice"},
            json={
                "name": "astrbot_plugin_demo",
                "repo": REPO,
                "desc": "CDN fixture",
                "author": "Alice",
                "cdn_enabled": True,
            },
        )
        assert submitted.status_code == 201, submitted.text
        plugin = submitted.json()
        subscriptions = CdnSubscriptions(store)
        before = asyncio.run(subscriptions.get(plugin["id"]))
        assert before is not None
        assert before["state"] == "queued"
        proof = before["authorization"]
        loader = AsyncMock(
            return_value={
                "id": proof["id"],
                "owner": {"id": proof["owner_id"]},
                "full_name": "alice/astrbot_plugin_demo",
                "private": False,
                "archived": False,
                "default_branch": "main",
            }
        )
        runtime = app.state.artifact_runtime
        service = _service(runtime)
        repository = _repository(runtime)

        _set_maintenance(app, True)
        paused = asyncio.run(process_cdn_reviews(app, repository_loader=loader, limit=2))
        assert paused == 0
        assert claim_rows == []
        still = asyncio.run(subscriptions.get(plugin["id"]))
        assert still is not None
        assert still["state"] == "queued"
        assert not still.get("lease_id")
        assert repository.artifacts == {}
        assert repository.jobs == {}

        _set_maintenance(app, False)
        with patch.object(
            service.github,
            "stream_archive",
            return_value=byte_stream(plugin_zip()),
        ):
            resumed = asyncio.run(process_cdn_reviews(app, repository_loader=loader, limit=2))
        assert resumed == 1
        assert len(claim_rows) == 1 and len(claim_rows[0]) == 1
        claimed = claim_rows[0][0]
        assert claimed["requested_version"] == before["requested_version"]
        assert claimed["generation"] == before["generation"]
        assert claimed["source_target"] == before["source_target"]
        assert claimed["authorization"] == proof
        after = asyncio.run(subscriptions.get(plugin["id"]))
        assert after is not None
        assert after["state"] == "submitted"
        assert len(repository.artifacts) == 1
        assert len(repository.jobs) == 1

        repeated = asyncio.run(process_cdn_reviews(app, repository_loader=loader, limit=2))
        assert repeated == 0
        assert len(claim_rows) == 2 and claim_rows[1] == []
        assert len(repository.artifacts) == 1
        assert len(repository.jobs) == 1


def _webhook_app(
    tmp_path: Path, *, maintenance: bool = True
) -> tuple[FastAPI, InMemoryMarketStore]:
    settings = load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "absent.env"),
            "WEB_URL": "https://market.example",
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "ARTIFACT_REVIEW_MAINTENANCE": "true" if maintenance else "false",
            "DATABASE_URL": "postgresql://example.invalid/market",
            "REDIS_URL": "redis://example.invalid/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "GITHUB_APP_ENABLED": "true",
            "GITHUB_APP_ID": "9",
            "GITHUB_APP_SLUG": "test-market",
            "GITHUB_APP_CLIENT_ID": "test-client",
            "GITHUB_APP_CLIENT_SECRET": "test-secret",
            "GITHUB_APP_WEBHOOK_SECRET": "test-hook",
            "GITHUB_APP_PRIVATE_KEY": "dummy-test-key",
            "GITHUB_APP_CALLBACK_URL": "https://market.example/v1/auth/github-app/callback",
        }
    )
    github._credentials.cache_clear()
    store = InMemoryMarketStore()
    app = create_app(settings, store)
    return app, store


def _seed_installation(store: InMemoryMarketStore) -> dict[str, Any]:
    user = store.upsert_github_user({"id": "11", "login": "alice"})
    store.upsert_github_app_installation(
        {
            "installation_id": "17",
            "app_id": "9",
            "account_id": "21",
            "account_login": "Team",
            "account_type": "Organization",
            "linked_user_id": user["id"],
            "installed_by_github_id": "11",
            "installed_by_github_login": "alice",
            "repository_selection": "selected",
            "status": "active",
            "permissions": {"contents": "read"},
        },
        repos=[
            {
                "installation_id": "17",
                "repo_external_id": "81",
                "repo_url": "https://github.com/team/astrbot_plugin_demo",
                "owner_id": "21",
                "is_private": False,
                "is_archived": False,
                "active": True,
            }
        ],
    )
    store.upsert_git_repository_binding(
        user["id"],
        normalized_repo="https://github.com/team/astrbot_plugin_demo",
        repo_url="https://github.com/team/astrbot_plugin_demo",
        provider="github",
        repo_external_id="81",
        owner_id="21",
        verification_method="github_app",
        installation_id="17",
    )
    return user


def _post_hook(
    client: TestClient, event: str, action: str, *, delivery: str, **fields: Any
) -> httpx.Response:
    body = json.dumps(
        {"installation": {"id": 17, "app_id": 9}, "action": action, **fields}
    ).encode()
    signature = hmac.new(b"test-hook", body, hashlib.sha256).hexdigest()
    return client.post(
        HOOK,
        content=body,
        headers={
            "X-GitHub-Delivery": delivery,
            "X-GitHub-Event": event,
            "X-Hub-Signature-256": "sha256=" + signature,
        },
    )


def test_github_app_webhook_authorization_changes_work_during_maintenance(
    tmp_path: Path,
) -> None:
    app, store = _webhook_app(tmp_path, maintenance=True)
    _seed_installation(store)
    with TestClient(app) as client:
        suspended = _post_hook(client, "installation", "suspend", delivery="maintenance-suspend")
        assert suspended.status_code == 200, suspended.text
        assert suspended.json() == {"ok": True}
        assert suspended.headers["cache-control"] == "private, no-store"
        installation = store.get_github_app_installation("17")
        assert installation is not None
        assert installation["status"] == "suspended"
        binding = store.list_git_repository_bindings(include_revoked=True)[0]
        assert binding["revoked_at"] is not None

    app, store = _webhook_app(tmp_path / "removed", maintenance=True)
    user = _seed_installation(store)
    with TestClient(app) as client:
        removed = _post_hook(
            client,
            "installation_repositories",
            "removed",
            delivery="maintenance-removed",
            repositories_removed=[{"id": 81}],
        )
        assert removed.status_code == 200, removed.text
        assert removed.json() == {"ok": True}
        assert store.list_user_github_app_repos(user["id"]) == []
        binding = store.list_git_repository_bindings(include_revoked=True)[0]
        assert binding["revoked_at"] is not None
