import asyncio
from collections.abc import AsyncIterable, AsyncIterator
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from app import main
from app.artifacts.github_source import GithubSourceClient
from app.artifacts.service import ArtifactService
from app.artifacts.storage import (
    ArtifactStorage,
    COPY_CHUNK_SIZE,
    StoredObject,
    StoredObjectRange,
)
from app.cdn import CdnSubscriptions
from app.github_authorization import verify_publication_access
from app.main import create_app
from app.store import InMemoryMarketStore
from test_github_authorization import authorized, repo, settings
from test_publication_authorization import setup_runner
from tests.support.http import mock_http

pytestmark = pytest.mark.unit


def _error_detail(exc: HTTPException) -> dict[str, Any]:
    detail = exc.detail
    if not isinstance(detail, dict):
        raise AssertionError("HTTPException detail must be a dict")
    return detail


class _PublicationRepositoryStub:
    get_artifact: AsyncMock
    list_review_decisions: AsyncMock

    def __init__(self, artifact: dict[str, Any], decision: dict[str, Any]) -> None:
        async def get_artifact(_: str) -> dict[str, Any]:
            return deepcopy(artifact)

        async def list_review_decisions(_: str) -> list[dict[str, Any]]:
            return [deepcopy(decision)]

        self.get_artifact = AsyncMock(side_effect=get_artifact)
        self.list_review_decisions = AsyncMock(side_effect=list_review_decisions)


class _ArtifactStorageAdapter(ArtifactStorage):
    def __init__(self, delegate: Any) -> None:
        self.delegate = delegate

    async def publish_if_absent(
        self,
        source_key: str,
        published_key: str,
        expected_sha256: str,
        expected_size_bytes: int | None = None,
    ) -> StoredObject:
        result = await self.delegate.publish_if_absent(
            source_key,
            published_key,
            expected_sha256,
            expected_size_bytes=expected_size_bytes,
        )
        if isinstance(result, StoredObject):
            return result
        return StoredObject(
            key=published_key,
            size_bytes=int(result.size_bytes),
            sha256=str(result.sha256),
        )

    async def put_quarantine(
        self,
        stream: AsyncIterable[bytes],
        key: str,
        max_bytes: int,
        expected_sha256: str = "",
    ) -> StoredObject:
        return await self.delegate.put_quarantine(stream, key, max_bytes, expected_sha256)

    async def download_quarantine(self, key: str, destination: Path) -> StoredObject:
        return await self.delegate.download_quarantine(key, destination)

    async def stream_quarantine(
        self,
        key: str,
        *,
        expected_size_bytes: int | None = None,
        expected_sha256: str = "",
        chunk_size: int = COPY_CHUNK_SIZE,
    ) -> tuple[StoredObject, AsyncIterator[bytes]]:
        return await self.delegate.stream_quarantine(
            key,
            expected_size_bytes=expected_size_bytes,
            expected_sha256=expected_sha256,
            chunk_size=chunk_size,
        )

    async def put_text_content(self, key: str, content: bytes) -> StoredObject:
        return await self.delegate.put_text_content(key, content)

    async def stat_text_content(self, key: str) -> StoredObject | None:
        return await self.delegate.stat_text_content(key)

    async def read_text_content_range(
        self,
        key: str,
        *,
        start_byte: int,
        max_bytes: int,
        max_object_bytes: int,
        expected_size_bytes: int | None = None,
        expected_sha256: str = "",
    ) -> StoredObjectRange:
        return await self.delegate.read_text_content_range(
            key,
            start_byte=start_byte,
            max_bytes=max_bytes,
            max_object_bytes=max_object_bytes,
            expected_size_bytes=expected_size_bytes,
            expected_sha256=expected_sha256,
        )

    async def read_text_content(self, key: str, max_bytes: int, expected_sha256: str = "") -> bytes:
        return await self.delegate.read_text_content(key, max_bytes, expected_sha256)

    async def publish_verified_file(
        self,
        path: Path,
        published_key: str,
        expected_sha256: str,
        size_bytes: int,
        *,
        content_type: str = "application/zip",
    ) -> StoredObject:
        return await self.delegate.publish_verified_file(
            path,
            published_key,
            expected_sha256,
            size_bytes,
            content_type=content_type,
        )

    async def stat_published(self, key: str) -> StoredObject | None:
        return await self.delegate.stat_published(key)

    async def read_published(self, key: str, max_bytes: int, expected_sha256: str = "") -> bytes:
        return await self.delegate.read_published(key, max_bytes, expected_sha256)

    async def delete_quarantine(self, key: str) -> None:
        await self.delegate.delete_quarantine(key)

    async def revoke_published(self, key: str) -> None:
        await self.delegate.revoke_published(key)

    def public_url(self, key: str) -> str:
        return self.delegate.public_url(key)


async def manual_fixture(
    tmp_path: Path,
) -> tuple[Request, InMemoryMarketStore, dict[str, Any], dict[str, Any], dict[str, Any]]:
    store, cfg, user, session, access = await authorized(
        tmp_path, lambda _: httpx.Response(200, json=repo())
    )
    proof = await access.verify("https://github.com/my-org/astrbot_plugin_demo")
    proof["plugin_owner_user_id"] = user["id"]
    store.state["plugins"].append(
        {"id": "plugin-1", "repo": proof["repo"], "owner_user_id": user["id"]}
    )
    reviewer = store.upsert_github_user({"id": "2", "login": "reviewer"})
    store.update_user_role(reviewer["id"], "admin")
    store.revoke_session(session["token"])
    artifact: dict[str, Any] = {
        "id": "a1",
        "plugin_id": "plugin-1",
        "submitted_by": user["id"],
        "source_repo": proof["repo"],
        "review_status": "approved",
        "archive_sha256": "a" * 64,
        "submitted_by_snapshot": {"repository_authorization": proof},
    }
    decision: dict[str, Any] = {
        "id": "d1",
        "source": "admin",
        "action": "manual_approve",
        "to_status": "approved",
        "reviewer_user_id": reviewer["id"],
        "metadata": {"archive_sha256": "a" * 64},
    }
    repository = _PublicationRepositoryStub(artifact, decision)
    app = FastAPI()
    app.state.store = store
    app.state.settings = cfg
    app.state.artifact_runtime = SimpleNamespace(repository=repository)
    return Request({"type": "http", "app": app}), store, artifact, decision, proof


def test_expired_author_session_does_not_block_active_admin_approval(tmp_path):
    async def run():
        request, store, artifact, decision, _ = await manual_fixture(tmp_path)
        identity = store.list_oauth_identities(artifact["submitted_by"])[0]
        assert store.delete_oauth_credential(identity["credential_ref"])
        loader = AsyncMock(return_value=repo(full_name="My-Org/AstrBot_Plugin_Demo"))
        result = await verify_publication_access(request, "a1", site_repository_loader=loader)
        assert result == {
            "artifact_id": "a1",
            "archive_sha256": "a" * 64,
            "repo": artifact["source_repo"],
            "owner_user_id": artifact["submitted_by"],
        }
        loader.assert_awaited_once_with(artifact["source_repo"])
        reference = store.get_latest_github_authorization(artifact["submitted_by"])
        assert reference and not store.get_github_authorization(reference)
        decision.update(action="auto_approve", source="policy")
        with pytest.raises(HTTPException) as denied:
            await verify_publication_access(request, "a1", site_repository_loader=loader)
        assert denied.value.status_code == 409
        detail = _error_detail(denied.value)
        assert detail["code"] == "github_authorization_required"
        assert loader.await_count == 1

    asyncio.run(run())


def test_approved_unbound_git_package_rechecks_repository_after_cdn_disabled(tmp_path):
    async def run():
        request, store, artifact, _, _ = await manual_fixture(tmp_path)
        store.state["plugins"][0]["cdn_enabled"] = False
        loader = AsyncMock(return_value=repo())

        result = await verify_publication_access(request, "a1", site_repository_loader=loader)

        assert result == {
            "artifact_id": "a1",
            "archive_sha256": "a" * 64,
            "repo": artifact["source_repo"],
            "owner_user_id": artifact["submitted_by"],
        }
        loader.assert_awaited_once_with(artifact["source_repo"])

    asyncio.run(run())


@pytest.mark.parametrize(
    "change,code",
    [
        ("reviewer", "reviewer_role_changed"),
        ("hash", "artifact_identity_changed"),
        ("market_owner", "plugin_owner_changed"),
        ("address", "github_repository_changed"),
        ("github_identity", "github_identity_changed"),
        ("proof", "github_authorization_required"),
    ],
)
def test_site_publication_keeps_approval_identity_and_repository_guards(tmp_path, change, code):
    async def run():
        request, store, artifact, decision, proof = await manual_fixture(tmp_path)
        if change == "reviewer":
            store.update_user_role(decision["reviewer_user_id"], "user")
        elif change == "hash":
            artifact["archive_sha256"] = "b" * 64
        elif change == "market_owner":
            store.state["plugins"][0]["owner_user_id"] = "other"
        elif change == "address":
            store.state["plugins"][0]["repo"] = "https://github.com/other/repo"
        elif change == "github_identity":
            proof["github_user_id"] = "other"
        elif change == "proof":
            proof.pop("verified_at")
        with pytest.raises(HTTPException) as denied:
            await verify_publication_access(
                request, "a1", site_repository_loader=AsyncMock(return_value=repo())
            )
        detail = _error_detail(denied.value)
        assert detail["code"] == code

    asyncio.run(run())


@pytest.mark.parametrize(
    ("patch", "reason"),
    [
        ({"id": 90}, "changed"),
        ({"owner": {"id": 90}}, "changed"),
        ({"full_name": "my-org/astrbot_plugin_renamed"}, "changed"),
        ({"full_name": "new-owner/astrbot_plugin_demo"}, "changed"),
        ({"full_name": ""}, "changed"),
        ({"full_name": "my-org//astrbot_plugin_demo"}, "changed"),
        ({"full_name": "my-org/astrbot_plugin_demo?ref=Main"}, "changed"),
        ({"full_name": "my-org/astrbot_plugin_demo/tree/Main"}, "changed"),
        ({"private": True}, "unavailable"),
        ({"archived": True}, "unavailable"),
        ({"disabled": True}, "unavailable"),
    ],
)
def test_site_and_subscription_rechecks_reject_repository_changes(tmp_path, patch, reason):
    async def run():
        request, store, artifact, _, proof = await manual_fixture(tmp_path)
        loader = AsyncMock(return_value=repo(**patch))
        with pytest.raises(HTTPException) as manual:
            await verify_publication_access(request, "a1", site_repository_loader=loader)
        assert manual.value.status_code == (409 if reason == "changed" else 403)
        detail = _error_detail(manual.value)
        assert detail["code"] == f"github_repository_{reason}"

        actor = store.get_user_by_id(artifact["submitted_by"])
        if actor is None:
            raise AssertionError("artifact submitter not found")
        await CdnSubscriptions(store).configure(
            artifact["plugin_id"],
            enabled=True,
            actor=actor,
            authorization=proof,
        )
        proof["mode"] = "cdn_subscription"
        with pytest.raises(HTTPException) as subscribed:
            await verify_publication_access(request, "a1", site_repository_loader=loader)
        assert subscribed.value.status_code == 403
        detail = _error_detail(subscribed.value)
        assert detail["code"] == f"cdn_repository_{reason}"

    asyncio.run(run())


@pytest.mark.parametrize("status", [200, 301, 401, 403, 404, 429, 500])
def test_site_loader_uses_runtime_token_pool_without_anonymous_fallback(
    tmp_path, monkeypatch, status
):
    store = InMemoryMarketStore()
    store.upsert_options(
        {
            "GITHUB_API_TOKEN": "disabled-site-token,active-site-token",
            "GITHUB_API_TOKEN_STATUS": __import__("json").dumps(
                {main.github_api_token_hash("disabled-site-token"): {"disabled": True}}
            ),
        }
    )
    app = create_app(settings(tmp_path), store)
    requests = []

    def handle(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer active-site-token"
        return httpx.Response(
            status, json=repo(), headers={"location": "https://outside.example/never-follow"}
        )

    mock_http(monkeypatch, main, handle)

    async def run():
        if status == 200:
            assert (
                await main.fetch_publication_repository(
                    app, "https://github.com/my-org/astrbot_plugin_demo"
                )
            )["id"] == 21
        else:
            with pytest.raises(HTTPException):
                await main.fetch_publication_repository(
                    app, "https://github.com/my-org/astrbot_plugin_demo"
                )
        assert len(requests) == 1

    asyncio.run(run())


def test_internal_endpoint_checks_worker_token_and_returns_scoped_site_receipt(
    tmp_path, monkeypatch
):
    from fastapi.testclient import TestClient

    request, store, _, _, _ = asyncio.run(manual_fixture(tmp_path))
    app = create_app(
        request.app.state.settings.with_updates(artifact_authorization_token="internal-only"), store
    )
    loader = AsyncMock(return_value=repo())
    monkeypatch.setattr(main, "fetch_publication_repository", loader)
    with TestClient(app) as client, monkeypatch.context() as patch:
        patch.setattr(app.state, "artifact_runtime", request.app.state.artifact_runtime)
        url = "/v1/internal/artifacts/a1/authorize-publication"
        assert client.post(url).status_code == 403
        loader.assert_not_awaited()
        response = client.post(url, headers={"Authorization": "Bearer internal-only"})
        assert response.status_code == 200
        assert set(response.json()) == {"artifact_id", "archive_sha256", "repo", "owner_user_id"}
        assert response.headers["cache-control"] == "private, no-store"
        assert "internal-only" not in response.text
        loader.assert_awaited_once()


def test_unconfigured_site_token_fails_closed(tmp_path):
    app = create_app(settings(tmp_path), InMemoryMarketStore())
    with pytest.raises(HTTPException) as denied:
        asyncio.run(
            main.fetch_publication_repository(app, "https://github.com/my-org/astrbot_plugin_demo")
        )
    detail = _error_detail(denied.value)
    assert detail["code"] == "site_github_authorization_unavailable"


@pytest.mark.parametrize("failure", [False, True])
def test_silent_publish_retry_carries_auditable_mail_suppression(failure):
    _, repository, storage, checker, runner, _ = setup_runner()
    repository.artifacts["a1"].update(publication_status="publish_failed", submitted_by="owner")
    checker.verify_mock.return_value = {
        "repo": "https://github.com/org/astrbot_plugin_demo",
        "owner_user_id": "owner",
    }
    if failure:
        from app.artifacts.publication_authorization import PublicationAuthorizationError

        checker.verify_mock.side_effect = PublicationAuthorizationError(
            "github_unavailable", "temporary", retryable=True
        )
    storage.publish_if_absent_mock.return_value = SimpleNamespace(size_bytes=10, sha256="a" * 64)
    github = GithubSourceClient()
    service = ArtifactService(
        repository=repository,
        storage=_ArtifactStorageAdapter(storage),
        github=github,
        max_upload_bytes=100,
    )

    async def run():
        try:
            failed = await repository.enqueue_job(
                {
                    "artifact_id": "a1",
                    "type": "publish",
                    "idempotency_key": "publish:a1",
                    "payload": {"expected_repo_version": "v1.0.0"},
                }
            )
            repository.jobs[failed["id"]]["status"] = "failed"
            result = await service.retry_publish(
                "a1", reviewer={"id": "admin", "role": "admin"}, suppress_email=True
            )
            job = repository.jobs[result["job_id"]]
            job["max_attempts"] = 1
            assert job["payload"]["suppress_email"] is True
            assert next(iter(repository.decisions.values()))["metadata"]["suppress_email"] is True
            if failure:
                from app.artifacts.jobs import JobExecutionError

                with pytest.raises(JobExecutionError):
                    await runner._run_publish(job)
            else:
                await runner._run_publish(job)
            assert next(iter(repository.outbox.values()))["payload"]["suppress_email"] is True
        finally:
            await github.close()

    asyncio.run(run())
