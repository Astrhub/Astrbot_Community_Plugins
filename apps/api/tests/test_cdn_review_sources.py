from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, AsyncIterator, TypeVar
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main
from app.artifacts.archive import PrecheckError
from app.artifacts.github_source import GithubSourceClient, ResolvedGithubSource
from app.artifacts.review_source import (
    ReviewSource,
    artifact_review_snapshot,
    matches_review_source,
    pinned_review_version,
)
from app.artifacts.service import ArtifactService, ArtifactServiceError
from app.artifacts.storage import LocalArtifactStorage
from app.cdn import CdnObservation, CdnSubscriptions, process_cdn_reviews
from app.config import load_settings
from app.store import InMemoryMarketStore, PgRedisMarketStore
from github_access_helpers import install_github_access_double
from test_advanced_artifact_postgres import (
    SingleConnectionPool,
    begin_test_transaction,
    database_url,
    seed_market,
)
from test_artifact_pipeline import byte_stream
from test_github_release_source import _versioned_plugin_zip
from test_optional_cdn import submit
from tests.support.http import mock_http, mock_public_github


ValueT = TypeVar("ValueT")


def require_value(value: ValueT | None) -> ValueT:
    assert value is not None
    return value


REPO = "https://github.com/alice/astrbot_plugin_demo"


@pytest.mark.unit
def test_sync_pins_release_and_branch_before_download_and_survives_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "artifacts"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "DATABASE_URL": "postgresql://unused/market",
            "REDIS_URL": "redis://unused/0",
            "GITHUB_METADATA_SYNC_ENABLED": "true",
            "GITHUB_API_TOKEN": "fixture-site-token",
            "EMAIL_PROVIDER": "disabled",
        }
    )
    store = InMemoryMarketStore()
    app = main.create_app(settings, store)
    install_github_access_double(app)
    repo_path = "/repos/alice/astrbot_plugin_demo"
    head = "a" * 40
    release_zip = _versioned_plugin_zip()
    branch_zip = _versioned_plugin_zip(version="v2.0.0")
    downloads = []

    async def github(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == repo_path:
            return httpx.Response(
                200,
                json={
                    "id": "repo-fixture",
                    "owner": {"id": require_value(store.get_user_by_github_login("alice"))["id"]},
                    "full_name": "alice/astrbot_plugin_demo",
                    "default_branch": "main",
                    "private": False,
                    "archived": False,
                },
            )
        if path == repo_path + "/commits/main":
            assert request.headers.get("authorization") == "Bearer fixture-site-token"
            return httpx.Response(200, json={"sha": head})
        if path == repo_path + "/commits" and request.url.params.get("path") == "metadata.yaml":
            return httpx.Response(
                200,
                json=[{"sha": head, "commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}}],
            )
        if path == repo_path + "/contents/metadata.yaml":
            if head == "b" * 40:
                assert request.headers.get("authorization") == "Bearer fixture-owner-token"
            commit = request.url.params["ref"]
            assert commit in {head, "1" * 40}
            version = "v1.0.0" if commit in {"a" * 40, "1" * 40} else "v2.0.0"
            content = base64.b64encode(f"version: {version}\n".encode()).decode()
            return httpx.Response(200, json={"content": content})
        if path == repo_path + "/contents":
            return httpx.Response(200, json=[])
        if path == repo_path + "/releases/latest":
            return httpx.Response(
                200,
                json={
                    "tag_name": "v1.0.0",
                    "assets": [
                        {
                            "id": 41,
                            "name": "demo.zip",
                            "state": "uploaded",
                            "browser_download_url": REPO + "/releases/download/v1.0.0/demo.zip",
                            "digest": "sha256:" + sha256(release_zip).hexdigest(),
                        }
                    ],
                },
            )
        if path == repo_path + "/commits/v1.0.0":
            return httpx.Response(200, json={"sha": "1" * 40})
        if path == repo_path + "/releases/assets/41":
            assert request.headers["accept"] == "application/octet-stream"
            assert "authorization" not in request.headers
            downloads.append("asset:41")
            if len(downloads) == 1:
                raise httpx.ReadTimeout("temporary interruption", request=request)
            return httpx.Response(200, content=release_zip)
        if path.endswith("/zip/" + "b" * 40):
            downloads.append("b" * 40)
            return httpx.Response(200, content=branch_zip)
        raise AssertionError(f"Unexpected GitHub URL: {request.url}")

    mock_public_github(monkeypatch, github)
    with TestClient(app) as client:
        response = submit(client, cdn_enabled=True)
        assert response.status_code == 201, response.text
        plugin = response.json()

        async def run():
            nonlocal head
            subscriptions = CdnSubscriptions(store)
            first = require_value(await subscriptions.get(plugin["id"]))
            assert first["source_target"]["asset_id"] == 41
            assert first["source_target"]["commit_sha"] == "1" * 40

            async def process(limit: int) -> int:
                return await process_cdn_reviews(
                    app,
                    repository_loader=lambda repo: main.fetch_publication_repository(app, repo),
                    limit=limit,
                )

            assert await process(1) == 1
            failed = require_value(await subscriptions.get(plugin["id"]))
            assert failed["state"] == "error"
            head = "b" * 40
            updated = require_value(
                await main.refresh_plugin_github_metadata_for_plugin(
                    app, plugin, token="fixture-owner-token"
                )
            )
            second = require_value(await subscriptions.get(plugin["id"]))
            assert second["source_target"]["kind"] == "default_branch"
            assert second["source_target"]["commit_sha"] == head
            head = "c" * 40
            await main.refresh_plugin_github_metadata_for_plugin(app, updated)
            current = require_value(await subscriptions.get(plugin["id"]))
            assert current["source_target"] == second["source_target"]
            subscriptions.requests[subscriptions.key(first)]["available_at"] = datetime.now(
                UTC
            ) - timedelta(seconds=1)
            assert await process(2) == 2
            assert await process(2) == 0
            assert sorted(downloads) == sorted(["asset:41", "asset:41", "b" * 40])
            repo = app.state.artifact_runtime.repository
            assert repo is not None
            for row, data in ((first, release_zip), (second, branch_zip)):
                completed = subscriptions.requests[subscriptions.key(row)]
                assert completed["state"] == "submitted", completed["last_error_code"]
                artifact = require_value(await repo.get_artifact(completed["artifact_id"]))
                assert artifact["version"] == "" and artifact["repo_version"] == "v2.0.0"
                snapshot = artifact_review_snapshot(artifact)
                assert (
                    snapshot["package_version"]
                    == snapshot["observed_version"]
                    == row["observed_version"]
                )
                assert snapshot["source_target"] == row["source_target"]
                assert snapshot["archive_sha256"] == sha256(data).hexdigest()
                assert pinned_review_version(artifact) == row["requested_version"]
                for field, changed in (
                    ("source_repo", REPO + "_other"),
                    ("source_ref", "other"),
                    ("source_commit_sha", "f" * 40),
                ):
                    with pytest.raises(PrecheckError) as conflict:
                        pinned_review_version({**artifact, field: changed})
                    assert conflict.value.code == "review_source_conflict"
            assert len(repo.artifacts) == len(repo.jobs) == 2

        portal = client.portal
        assert portal is not None
        portal.call(run)


@pytest.mark.parametrize("provider", ["github", "gitea"])
@pytest.mark.parametrize("new_version", ["v1.0.0", "v2.0.0"])
@pytest.mark.unit
def test_failed_sha_requires_fresh_metadata_at_the_new_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, new_version: str
):
    from test_git_providers import _adapter_for, _base_env

    store = InMemoryMarketStore()
    settings = load_settings(_base_env(tmp_path, GITHUB_METADATA_SYNC_ENABLED="true"))
    app = main.create_app(settings, store)
    repo = REPO.replace("github.com", provider + ".com")
    owner = store.upsert_github_user({"login": "alice"})
    plugin = store.register_plugin(
        owner, {"name": "astrbot_plugin_demo", "repo": repo, "author": "Alice", "desc": "Test"}
    )
    head = ""
    release_available = False
    reads = []

    def upstream(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert "authorization" not in request.headers
        if path.endswith("/repos/alice/astrbot_plugin_demo"):
            return httpx.Response(
                200,
                json={
                    "id": 42,
                    "full_name": "alice/astrbot_plugin_demo",
                    "default_branch": "main",
                    "private": False,
                },
            )
        if path.endswith("/commits/main"):
            return httpx.Response(200, json={"sha": head}) if head else httpx.Response(503)
        if path.endswith("/commits") and request.url.params.get("path") == "metadata.yaml":
            return httpx.Response(200, json=[])
        if path.endswith("/metadata.yaml"):
            at = request.url.params.get("ref")
            reads.append(at)
            version = new_version if head else "v1.0.0"
            data = f"version: {version}\n".encode()
            return (
                httpx.Response(200, json={"content": base64.b64encode(data).decode()})
                if provider == "github"
                else httpx.Response(200, content=data)
            )
        if path.endswith("/contents"):
            return httpx.Response(200, json=[])
        if path.endswith("/releases/latest"):
            return (
                httpx.Response(200, json={"tag_name": new_version, "assets": []})
                if release_available
                else httpx.Response(503)
            )
        if path.endswith("/commits/" + new_version):
            return httpx.Response(200, json={"sha": "d" * 40})
        raise AssertionError(str(request.url))

    mock_http(monkeypatch, main, upstream)
    app.state.git_provider_adapter_factory = lambda cfg, name: _adapter_for(name, cfg, upstream)

    async def run():
        nonlocal head, release_available
        subs = CdnSubscriptions(store)
        configured = await subs.configure(
            plugin["id"],
            enabled=True,
            actor=owner,
            authorization={"repo": repo, "id": "42", "user_id": owner["id"]},
        )
        first = require_value(await main.refresh_plugin_github_metadata_for_plugin(app, configured))
        waiting = require_value(await subs.get(plugin["id"]))
        assert waiting["state"] == "awaiting_observation" and waiting["source_target"] == {}
        head = "b" * 40
        assert not await subs.claim(1)
        second = require_value(await main.refresh_plugin_github_metadata_for_plugin(app, first))
        assert reads == ["main", head]
        assert second["repo_version"] == new_version
        pinned = require_value(await subs.get(plugin["id"]))
        assert pinned["state"] == "queued" and pinned["observed_at"] > waiting["observed_at"]
        assert pinned["source_target"]["commit_sha"] == head
        release_available = True
        await main.refresh_plugin_github_metadata_for_plugin(app, second)
        claims = await subs.claim(2)
        assert len(claims) == 1 and claims[0]["source_target"] == pinned["source_target"]
        assert claims[0]["observed_version"] == new_version
        if new_version != waiting["observed_version"]:
            assert subs.requests[subs.key(waiting)]["state"] == "awaiting_observation"

    asyncio.run(run())


@pytest.mark.unit
def test_fresh_default_branch_lookup_never_selects_a_release():
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/commits/stable"):
            return httpx.Response(200, json={"sha": "e" * 40})
        return httpx.Response(200, json={"private": False, "default_branch": "stable"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            github = GithubSourceClient(client=http)
            try:
                source = await github.resolve(REPO, default_branch_only=True)
                assert (source.requested_ref, source.commit_sha, source.release_tag) == (
                    "stable",
                    "e" * 40,
                    "",
                )
            finally:
                await github.close()

    asyncio.run(run())
    assert paths == [
        "/repos/alice/astrbot_plugin_demo",
        "/repos/alice/astrbot_plugin_demo/commits/stable",
    ]


@pytest.mark.unit
def test_legacy_snapshot_uses_only_the_artifacts_own_evidence():
    legacy = {
        "version": "v1.0.0",
        "normalized_version": "1.0.0",
        "repo_version": "v9.0.0",
        "archive_sha256": "a" * 64,
        "source_type": "github",
        "source_commit_sha": "b" * 40,
    }
    assert artifact_review_snapshot(legacy)["observed_version"] is None
    assert pinned_review_version(legacy) == "1.0.0"
    with pytest.raises(PrecheckError, match="缺少"):
        pinned_review_version({**legacy, "version": ""})
    with pytest.raises(PrecheckError, match="不一致"):
        pinned_review_version({**legacy, "normalized_version": "9.0.0"})


@pytest.mark.unit
def test_matches_review_source_allows_same_commit_tag_archive_release_and_rejects_mismatches():
    commit = "c" * 40
    repo_id = "1458506983"
    tag_release = ReviewSource(
        REPO,
        "release_tag_archive",
        "v1.1.8",
        commit,
        repo_external_id=repo_id,
    )
    legacy_tag = {
        "source_type": "github",
        "source_repo": REPO,
        "source_ref": "v1.1.8",
        "source_commit_sha": commit,
        "archive_sha256": "a" * 64,
        "submitted_by_snapshot": {"repository_authorization": {"id": repo_id}},
    }
    git_ref_tag = {
        **legacy_tag,
        "submitted_by_snapshot": {
            "repository_authorization": {"id": repo_id},
            "review_snapshot": {
                "source_target": {
                    "repo": REPO,
                    "kind": "git_ref",
                    "ref": "v1.1.8",
                    "commit_sha": commit,
                    "asset_id": 0,
                    "asset_name": "",
                    "asset_sha256": "",
                    "repo_external_id": repo_id,
                }
            },
        },
    }

    assert matches_review_source(legacy_tag, tag_release) is True
    assert matches_review_source(git_ref_tag, tag_release) is True

    assert (
        matches_review_source({**legacy_tag, "source_commit_sha": "d" * 40}, tag_release) is False
    )
    assert matches_review_source({**legacy_tag, "source_ref": "main"}, tag_release) is False
    assert matches_review_source({**legacy_tag, "source_type": "upload"}, tag_release) is False
    assert matches_review_source({**legacy_tag, "source_type": "git"}, tag_release) is False
    assert (
        matches_review_source(
            {
                **legacy_tag,
                "submitted_by_snapshot": {"repository_authorization": {"id": "9999999999"}},
            },
            tag_release,
        )
        is False
    )
    assert (
        matches_review_source(
            {
                **legacy_tag,
                "submitted_by_snapshot": {
                    "repository_authorization": {"id": repo_id},
                    "github_release": {
                        "tag_name": "v1.1.8",
                        "asset_id": 41,
                        "asset_name": "demo.zip",
                    },
                },
            },
            tag_release,
        )
        is False
    )
    assert (
        matches_review_source(
            {
                **legacy_tag,
                "submitted_by_snapshot": {
                    "review_snapshot": {
                        "source_target": {
                            **git_ref_tag["submitted_by_snapshot"]["review_snapshot"][
                                "source_target"
                            ],
                            "kind": "default_branch",
                        }
                    }
                },
            },
            tag_release,
        )
        is False
    )
    assert (
        matches_review_source(
            {
                **legacy_tag,
                "submitted_by_snapshot": {
                    "review_snapshot": {
                        "source_target": {
                            **git_ref_tag["submitted_by_snapshot"]["review_snapshot"][
                                "source_target"
                            ],
                            "repo_external_id": "9999999999",
                        }
                    }
                },
            },
            tag_release,
        )
        is False
    )
    assert (
        matches_review_source(
            legacy_tag,
            ReviewSource(
                REPO,
                "release_asset",
                "v1.1.8",
                commit,
                asset_id=41,
                asset_name="demo.zip",
                repo_external_id=repo_id,
            ),
        )
        is False
    )


@pytest.mark.parametrize("legacy_snapshot", [True, False])
@pytest.mark.unit
def test_cdn_release_tag_archive_reuses_tag_artifact_and_allows_manual_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_snapshot: bool
):
    settings = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "artifacts"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "DATABASE_URL": "postgresql://unused/market",
            "REDIS_URL": "redis://unused/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "GITHUB_API_TOKEN": "fixture-site-token",
            "EMAIL_PROVIDER": "disabled",
        }
    )
    store = InMemoryMarketStore()
    app = main.create_app(settings, store)
    install_github_access_double(app)
    commit = "c" * 40
    archive = _versioned_plugin_zip(version="1.1.8")

    async def github(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/alice/astrbot_plugin_demo":
            return httpx.Response(
                200,
                json={
                    "id": "repo-fixture",
                    "owner": {"id": require_value(store.get_user_by_github_login("alice"))["id"]},
                    "full_name": "alice/astrbot_plugin_demo",
                    "default_branch": "main",
                    "private": False,
                    "archived": False,
                },
            )
        raise AssertionError(f"Unexpected GitHub URL: {request.url}")

    mock_public_github(monkeypatch, github)
    with TestClient(app) as client:
        response = submit(client, cdn_enabled=True)
        assert response.status_code == 201, response.text
        plugin = response.json()

        async def run():
            subs = CdnSubscriptions(store)
            sub = require_value(await subs.get(plugin["id"]))
            owner = require_value(store.get_user_by_id(plugin["owner_user_id"]))
            actor = {**owner, "_repository_authorization": sub["authorization"]}
            service = app.state.artifact_runtime.service
            repo = app.state.artifact_runtime.repository
            assert repo is not None

            async def stream_archive(
                source: ResolvedGithubSource, *, chunk_size: int = 1024 * 1024
            ) -> AsyncIterator[bytes]:
                del source, chunk_size
                async for chunk in byte_stream(archive):
                    yield chunk

            with patch.object(service.github, "stream_archive", new=stream_archive):
                saved = await service.submit_github(
                    plugin=plugin,
                    user=actor,
                    source_ref="v1.1.8",
                    resolved_source=ResolvedGithubSource(
                        REPO,
                        "alice",
                        "astrbot_plugin_demo",
                        "v1.1.8",
                        commit,
                        ref_kind="git_ref",
                        repo_external_id=str(sub["authorization"]["id"]),
                    ),
                    observed_version="1.1.8",
                )
                existing = repo.artifacts[saved["id"]]
                existing["version"] = "1.1.8"
                existing["normalized_version"] = "1.1.8"
                existing["tree_sha256"] = "b" * 64
                existing["review_status"] = "pending_review"
                if legacy_snapshot:
                    existing["submitted_by_snapshot"] = {
                        "repository_authorization": existing["submitted_by_snapshot"][
                            "repository_authorization"
                        ],
                        "github_login": existing["submitted_by_snapshot"].get("github_login", ""),
                        "nickname": existing["submitted_by_snapshot"].get("nickname", ""),
                    }

                updated_plugin = require_value(
                    store.update_plugin_metadata(plugin["id"], {"repo_version": "1.1.8"})
                )
                target = ReviewSource(
                    REPO,
                    "release_tag_archive",
                    "v1.1.8",
                    commit,
                    repo_external_id=str(sub["authorization"]["id"]),
                )
                await subs.queue_version(updated_plugin, target)

                processed = await process_cdn_reviews(
                    app,
                    repository_loader=lambda repo_url: main.fetch_publication_repository(
                        app, repo_url
                    ),
                    limit=1,
                )
                assert processed == 1
                assert len(repo.artifacts) == 1
                req = subs.requests[(plugin["id"], sub["generation"], "1.1.8")]
                assert req["state"] == "submitted", req["last_error_code"]
                assert req["artifact_id"] == existing["id"]
                assert req["last_error_code"] == ""

                approved = await repo.review_action(
                    existing["id"],
                    action="manual_approve",
                    actor={"id": "admin-1", "role": "admin"},
                    reason="Verified tag archive",
                    archive_sha256=existing["archive_sha256"],
                    confirmed=True,
                    idempotency_key=f"approve:{existing['id']}",
                )
                assert approved is not None
                assert approved["review_status"] == "approved"

        portal = client.portal
        assert portal is not None
        portal.call(run)


@pytest.mark.integration
def test_postgres_pinned_zip_admission_fences_versions_leases_and_consent(tmp_path: Path):
    from app.artifacts.repository import PgArtifactRepository

    async def run():
        connection, transaction = await begin_test_transaction(database_url())
        github = GithubSourceClient()
        store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
        store_pool = patch.object(store, "pool", SingleConnectionPool(connection))
        try:
            await seed_market(connection)
            store_pool.start()
            plugin = require_value(
                await store.update_plugin_metadata(
                    "plugin-1", {"repo": REPO, "repo_version": "v1.0.0"}
                )
            )
            owner = require_value(await store.get_user_by_id("owner-1"))
            proof = {
                "id": "123",
                "owner_id": "100",
                "user_id": owner["id"],
                "repo": REPO,
                "github_user_id": "100",
                "plugin_owner_user_id": owner["id"],
            }
            subs = CdnSubscriptions(store)
            v1 = ReviewSource(
                REPO, "default_branch", "main", "a" * 40, repo_external_id=proof["id"]
            )
            v2 = ReviewSource(
                REPO, "default_branch", "main", "b" * 40, repo_external_id=proof["id"]
            )
            plugin = await subs.configure(
                plugin["id"],
                enabled=True,
                actor=owner,
                authorization=proof,
                source_target=v1,
                observed_version="v1.0.0",
            )
            old = (await subs.claim(1))[0]
            await store.update_plugin_metadata(
                plugin["id"],
                {"repo_version": "v2.0.0"},
                cdn_observation=CdnObservation(REPO, old["generation"], "v2.0.0", v2),
            )
            current = (await CdnSubscriptions(store).claim(1))[0]
            repo = PgArtifactRepository(store)
            service = ArtifactService(
                repository=repo,
                github=github,
                storage=LocalArtifactStorage(tmp_path, "https://cdn.test"),
                max_upload_bytes=1024 * 1024,
            )
            actor = {**owner, "_repository_authorization": {**proof, "mode": "cdn_subscription"}}
            archive = _versioned_plugin_zip()

            async def stream_archive(
                source: ResolvedGithubSource, *, chunk_size: int = 1024 * 1024
            ) -> AsyncIterator[bytes]:
                del source, chunk_size
                async for chunk in byte_stream(archive):
                    yield chunk

            async def admit(claim: Mapping[str, Any], target: ReviewSource) -> dict[str, Any]:
                return await service.submit_review_source(
                    plugin=plugin,
                    user=actor,
                    target=target,
                    observed_version=claim["observed_version"],
                    review_claim=claim,
                )

            with patch.object(github, "stream_archive", new=stream_archive):
                artifact = await admit(old, v1)
            await subs.finish(old, artifact_id=artifact["id"])
            latest = require_value(await subs.get(plugin["id"]))
            assert latest["lease_id"] == current["lease_id"] and latest["artifact_id"] is None
            before = require_value(await repo.get_artifact(artifact["id"]))
            assert before["repo_version"] == "v2.0.0" and pinned_review_version(before) == "1.0.0"
            with pytest.raises(ArtifactServiceError) as mismatch:
                with patch.object(github, "stream_archive", new=stream_archive):
                    await admit(current, v2)
            assert mismatch.value.code == "review_version_mismatch"
            await connection.execute(
                "UPDATE plugin_cdn_review_requests SET lease_until='-infinity' WHERE lease_id=$1",
                current["lease_id"],
            )
            retry = (await subs.claim(1))[0]
            assert (
                retry["source_target"] == v2.as_dict() and retry["lease_id"] != current["lease_id"]
            )
            archive = _versioned_plugin_zip(version="v2.0.0")
            with pytest.raises(ArtifactServiceError) as expired:
                with patch.object(github, "stream_archive", new=stream_archive):
                    await admit(current, v2)
            assert expired.value.code == "cdn_disabled_or_changed"
            await subs.configure(plugin["id"], enabled=False, actor=owner)
            with pytest.raises(ArtifactServiceError) as disabled:
                with patch.object(github, "stream_archive", new=stream_archive):
                    await admit(retry, v2)
            assert disabled.value.code == "cdn_disabled"
            current_artifact = require_value(await repo.get_artifact(artifact["id"]))
            assert before["submitted_by_snapshot"] == current_artifact["submitted_by_snapshot"]
            assert await connection.fetchval("SELECT count(*) FROM plugin_artifacts") == 1
            assert await connection.fetchval("SELECT count(*) FROM artifact_jobs") == 1
            assert len(list(tmp_path.rglob("source.zip"))) == 1
        finally:
            store_pool.stop()
            await github.close()
            await transaction.rollback()
            await connection.close()

    asyncio.run(run())
