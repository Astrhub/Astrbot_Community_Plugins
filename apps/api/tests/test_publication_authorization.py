import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Mapping
from types import SimpleNamespace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
import httpx

from app.artifacts import publication_authorization
from app.artifacts.archive import ArchivePrechecker
from app.artifacts.jobs import ArtifactJobRunner, JobExecutionError
from app.artifacts.publication_authorization import (
    PublicationAuthorizationError,
    PublicationAuthorizationClient,
)
from app.artifacts.storage import ArtifactStorage, COPY_CHUNK_SIZE, StoredObject, StoredObjectRange
from app.artifacts.repository import InMemoryArtifactRepository
from app.config import load_settings
from app.store import InMemoryMarketStore
from tests.support.http import mock_http

pytestmark = pytest.mark.unit


class _PublicationStorage(ArtifactStorage):
    def __init__(self) -> None:
        self.publish_if_absent_mock = AsyncMock()

    async def put_quarantine(
        self,
        stream: AsyncIterable[bytes],
        key: str,
        max_bytes: int,
        expected_sha256: str = "",
    ) -> StoredObject:
        raise NotImplementedError

    async def download_quarantine(self, key: str, destination: Path) -> StoredObject:
        raise NotImplementedError

    async def stream_quarantine(
        self,
        key: str,
        *,
        expected_size_bytes: int | None = None,
        expected_sha256: str = "",
        chunk_size: int = COPY_CHUNK_SIZE,
    ) -> tuple[StoredObject, AsyncIterator[bytes]]:
        raise NotImplementedError

    async def put_text_content(self, key: str, content: bytes) -> StoredObject:
        raise NotImplementedError

    async def stat_text_content(self, key: str) -> StoredObject | None:
        raise NotImplementedError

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
        raise NotImplementedError

    async def read_text_content(self, key: str, max_bytes: int, expected_sha256: str = "") -> bytes:
        raise NotImplementedError

    async def publish_if_absent(
        self,
        source_key: str,
        published_key: str,
        expected_sha256: str,
        expected_size_bytes: int | None = None,
    ) -> StoredObject:
        result = await self.publish_if_absent_mock(
            source_key,
            published_key,
            expected_sha256,
            expected_size_bytes=expected_size_bytes,
        )
        if isinstance(result, StoredObject):
            return result
        return StoredObject(
            key=published_key,
            size_bytes=int(getattr(result, "size_bytes")),
            sha256=str(getattr(result, "sha256")),
        )

    async def publish_verified_file(
        self,
        path: Path,
        published_key: str,
        expected_sha256: str,
        size_bytes: int,
        *,
        content_type: str = "application/zip",
    ) -> StoredObject:
        raise NotImplementedError

    async def stat_published(self, key: str) -> StoredObject | None:
        raise NotImplementedError

    async def read_published(self, key: str, max_bytes: int, expected_sha256: str = "") -> bytes:
        raise NotImplementedError

    async def delete_quarantine(self, key: str) -> None:
        raise NotImplementedError

    async def revoke_published(self, key: str) -> None:
        raise NotImplementedError

    def public_url(self, key: str) -> str:
        return "https://cdn.example/plugin.zip"


class _PublicationChecker(PublicationAuthorizationClient):
    def __init__(self) -> None:
        super().__init__("http://api.example.test", "internal-worker-key")
        self.verify_mock = AsyncMock()

    async def verify(self, artifact: Mapping[str, Any]) -> dict[str, str]:
        result = await self.verify_mock(artifact)
        if not isinstance(result, Mapping):
            raise AssertionError("authorization checker mock must return a mapping")
        return {str(key): str(value) for key, value in result.items()}


def setup_runner() -> tuple[
    InMemoryMarketStore,
    InMemoryArtifactRepository,
    _PublicationStorage,
    _PublicationChecker,
    ArtifactJobRunner,
    dict[str, Any],
]:
    store = InMemoryMarketStore()
    store.state["plugins"].append(
        {
            "id": "astrbot_plugin_demo",
            "name": "astrbot_plugin_demo",
            "repo": "https://github.com/org/astrbot_plugin_demo",
            "repo_version": "v1.0.0",
            "owner_user_id": "owner",
            "owner_github_login": "alice",
            "current_artifact_id": None,
        }
    )
    repository = InMemoryArtifactRepository(store)
    repository.artifacts["a1"] = {
        "id": "a1",
        "plugin_id": "astrbot_plugin_demo",
        "review_status": "approved",
        "publication_status": "unpublished",
        "source_repo": "https://github.com/org/astrbot_plugin_demo",
        "version": "v1.0.0",
        "normalized_version": "1.0.0",
        "path_suffix": "0123456789",
        "archive_sha256": "a" * 64,
        "tree_sha256": "b" * 64,
        "size_bytes": 10,
        "quarantine_key": "a1/source.zip",
        "submitted_by": "owner",
        "submitted_by_snapshot": {
            "repository_authorization": {
                "auth_reference": "test",
                "user_id": "owner",
                "plugin_owner_user_id": "owner",
            },
        },
    }
    storage = _PublicationStorage()
    checker = _PublicationChecker()
    runner = ArtifactJobRunner(
        repository=repository,
        storage=storage,
        prechecker=ArchivePrechecker(load_settings().artifacts),
        scanner=None,
        worker_id="test",
        lease_seconds=30,
        poll_seconds=1,
        publication_authorizer=checker,
    )
    job: dict[str, Any] = {
        "id": "publish-a1",
        "artifact_id": "a1",
        "payload": {"expected_repo_version": "v1.0.0"},
    }
    return store, repository, storage, checker, runner, job


@pytest.mark.parametrize("retryable", [False, True])
def test_failed_or_unavailable_permission_check_never_copies_public_bytes(retryable):
    _, repository, storage, checker, runner, job = setup_runner()
    checker.verify_mock.side_effect = PublicationAuthorizationError(
        "access_denied", "权限无效", retryable=retryable
    )
    with pytest.raises(JobExecutionError) as failure:
        asyncio.run(runner._run_publish(job))
    assert failure.value.retryable is retryable
    storage.publish_if_absent_mock.assert_not_awaited()
    assert repository.artifacts["a1"]["publication_status"] == "publish_failed"


def test_repository_change_during_storage_copy_cannot_publish_to_the_new_repository():
    store, repository, storage, checker, runner, job = setup_runner()
    checker.verify_mock.return_value = {
        "repo": "https://github.com/org/astrbot_plugin_demo",
        "owner_user_id": "owner",
    }

    async def copy(*_args, **kwargs):
        assert kwargs.get("expected_size_bytes") == 10
        store.state["plugins"][0]["repo"] = "https://github.com/org/other"
        return SimpleNamespace(size_bytes=10, sha256="a" * 64)

    storage.publish_if_absent_mock.side_effect = copy
    with pytest.raises(JobExecutionError, match="repository_authorization_changed"):
        asyncio.run(runner._run_publish(job))
    assert store.state["plugins"][0]["current_artifact_id"] is None
    assert repository.artifacts["a1"]["publication_status"] == "publish_failed"
    assert any(item["type"] == "cleanup_orphan" for item in repository.jobs.values())


def test_worker_receives_only_scoped_api_receipt_and_handles_invalid_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response_mode = "valid"
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["authorization"] == "Bearer internal-worker-key"
        if response_mode == "invalid":
            return httpx.Response(
                200, content=b"broken json", headers={"content-type": "application/json"}
            )
        return httpx.Response(
            200,
            json={
                "artifact_id": "a1" if response_mode == "valid" else "other",
                "archive_sha256": "a" * 64,
                "repo": "https://github.com/org/repo",
                "owner_user_id": "owner",
            },
        )

    mock_http(monkeypatch, publication_authorization, handler)

    async def run() -> None:
        nonlocal response_mode
        client = PublicationAuthorizationClient("http://api:8787", "internal-worker-key")
        artifact = {"id": "a1", "archive_sha256": "a" * 64}
        assert (await client.verify(artifact))["owner_user_id"] == "owner"
        response_mode = "invalid"
        with pytest.raises(PublicationAuthorizationError) as invalid:
            await client.verify(artifact)
        assert invalid.value.retryable is True
        response_mode = "other"
        with pytest.raises(PublicationAuthorizationError):
            await client.verify(artifact)

    asyncio.run(run())
    assert all(request.url.host == "api" for request in requests)
