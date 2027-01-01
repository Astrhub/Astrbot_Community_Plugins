from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app import main
from app.artifacts.archive import PrecheckError
from app.artifacts.github_source import GithubSourceError, ResolvedGithubSource
from app.artifacts.jobs import JobExecutionError
from app.artifacts.review_source import ReviewSource, pinned_review_version
from app.artifacts.service import ArtifactServiceError
from app.artifacts.storage import ArtifactStorageError, LocalArtifactStorage, StoredObject
from app.cdn import CdnPublicationError, CdnSubscriptions, process_cdn_reviews
from app.config import load_settings
from app.github_authorization import verify_publication_access
from app.store import InMemoryMarketStore
from github_access_helpers import install_github_access_double
from test_artifact_pipeline import (
    _activate_compatible_policy,
    byte_stream,
    plugin_zip,
)
from test_github_authorization import repo as github_repo
from test_manual_publication_authorization import manual_fixture
from test_publication_authorization import setup_runner
from tests.support.http import mock_http


@pytest.fixture
def market(tmp_path, monkeypatch):
    cfg = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "artifacts"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "DATABASE_URL": "postgresql://unused/market",
            "REDIS_URL": "redis://unused/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "PLUGIN_AUTO_APPROVE_ENABLED": "true",
            "EMAIL_PROVIDER": "disabled",
            "WEB_URL": "https://plugins.example.test",
        }
    )
    store = InMemoryMarketStore()
    app = main.create_app(cfg, store)
    install_github_access_double(app)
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
    with TestClient(app) as client:
        yield client, app, store, metadata


def submit(client, **patch):
    return client.post(
        "/v1/plugins/submissions",
        headers={"x-dev-github-login": "alice"},
        json={
            "name": "astrbot_plugin_demo",
            "repo": "https://github.com/alice/astrbot_plugin_demo",
            "desc": "测试插件",
            "author": "Alice",
            **patch,
        },
    )


@pytest.mark.unit
def test_default_non_cdn_auto_lists_without_fetching_or_reviewing(market):
    client, app, store, _ = market
    service = app.state.artifact_runtime.service
    service.submit_github = AsyncMock(side_effect=AssertionError("No package review expected"))
    response = submit(client)
    assert response.status_code == 201
    plugin = response.json()
    assert plugin["cdn_enabled"] is False
    assert plugin["status"] == "listed"
    assert "artifact" not in plugin
    assert app.state.artifact_runtime.repository.artifacts == {}
    assert app.state.artifact_runtime.repository.jobs == {}
    service.submit_github.assert_not_awaited()
    source = client.get("/plugins.json")
    plugin_key = f"{plugin['author']}/{plugin['name']}"
    assert "download_url" not in source.json()[plugin_key]
    assert source.json()[plugin_key]["repo"] == plugin["repo"]
    assert source.headers["cache-control"] == "public, max-age=300"
    assert store.list_submissions() == []


@pytest.mark.unit
def test_non_cdn_respects_manual_listing_policy(market):
    client, app, _, _ = market
    app.state.settings = app.state.settings.with_updates(plugin_auto_approve_enabled=False)
    response = submit(client)
    assert response.status_code == 201
    assert response.json()["status"] == "pending"
    assert app.state.artifact_runtime.repository.artifacts == {}


@pytest.mark.unit
def test_cdn_submission_creates_durable_request_even_when_market_auto_approves(market):
    client, app, store, _ = market
    response = submit(client, cdn_enabled=True)
    assert response.status_code == 201
    plugin = response.json()
    assert plugin["status"] == "pending" and plugin["cdn_enabled"] is True
    assert plugin["cdn_review_pending"] is True
    subscription = client.portal.call(CdnSubscriptions(store).get, plugin["id"])
    assert subscription["state"] == "queued"
    assert subscription["requested_version"] == "1.0.0"
    assert "auth_reference" not in subscription["authorization"]
    assert "authorization" not in plugin
    assert not app.state.artifact_runtime.repository.artifacts


@pytest.mark.unit
def test_in_memory_due_github_sync_includes_submitted_cdn_request(market):
    client, _, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    store.update_plugin_metadata(plugin["id"], {"github_next_sync_at": "2000-01-01T00:00:00Z"})
    subscriptions = CdnSubscriptions(store)
    row = client.portal.call(subscriptions.get, plugin["id"])
    request = subscriptions.requests[subscriptions.key(row)]

    subscriptions.rows[plugin["id"]]["state"] = "submitted"
    request["state"] = "submitted"
    assert [item["id"] for item in store.list_due_github_sync_plugins(10)] == [plugin["id"]]

    subscriptions.rows[plugin["id"]]["state"] = "queued"
    request["state"] = "queued"
    assert [item["id"] for item in store.list_due_github_sync_plugins(10)] == [plugin["id"]]

    subscriptions.rows[plugin["id"]]["state"] = "error"
    request["state"] = "error"
    assert store.list_due_github_sync_plugins(10) == []
    subscriptions.rows[plugin["id"]]["state"] = "queued"
    request["state"] = "queued"
    plain = submit(
        client,
        name="astrbot_plugin_plain",
        repo="https://github.com/alice/astrbot_plugin_plain",
    ).json()
    store.update_plugin_metadata(plain["id"], {"github_next_sync_at": "2000-01-02T00:00:00Z"})
    assert [item["id"] for item in store.list_due_github_sync_plugins(1)] == [plugin["id"]]
    assert [item["id"] for item in store.list_due_github_sync_plugins(1, include_cdn=False)] == [
        plain["id"]
    ]


@pytest.mark.integration
def test_postgres_due_github_sync_includes_submitted_cdn_request():
    from app.store import PgRedisMarketStore
    from test_advanced_artifact_postgres import (
        SingleConnectionPool,
        begin_test_transaction,
        database_url,
        seed_market,
    )

    async def run():
        connection, transaction = await begin_test_transaction(database_url())
        try:
            await seed_market(connection)
            await connection.execute(
                "UPDATE market_plugins SET metadata=metadata || $2::jsonb WHERE id=$1",
                "plugin-1",
                {
                    "cdn_enabled": True,
                    "cdn_generation": 1,
                    "github_next_sync_at": "2000-01-01T00:00:00Z",
                },
            )
            await connection.execute(
                """INSERT INTO plugin_cdn_subscriptions
                   (plugin_id,generation,requested_version,state)
                   VALUES ('plugin-1',1,'1.0.0','submitted')"""
            )
            store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)

            with patch.object(store, "pool", SingleConnectionPool(connection)):
                due = await store.list_due_github_sync_plugins(10)
            assert [item["id"] for item in due] == ["plugin-1"]

            await connection.execute(
                "UPDATE plugin_cdn_subscriptions SET state='queued' WHERE plugin_id='plugin-1'"
            )
            with patch.object(store, "pool", SingleConnectionPool(connection)):
                due = await store.list_due_github_sync_plugins(10)
            assert [item["id"] for item in due] == ["plugin-1"]

            await connection.execute(
                """INSERT INTO market_plugins (
                    id, name, display_name, desc_text, author, repo,
                    owner_user_id, owner_github_login, status, metadata
                ) VALUES (
                    'plugin-2', 'astrbot_plugin_plain', 'Plain', 'Plain fixture', 'Alice',
                    'https://github.com/alice/astrbot_plugin_plain',
                    'owner-1', 'alice', 'listed',
                    '{"github_next_sync_at":"2000-01-02T00:00:00Z"}'::jsonb
                )"""
            )
            with patch.object(store, "pool", SingleConnectionPool(connection)):
                due = await store.list_due_github_sync_plugins(1)
            assert [item["id"] for item in due] == ["plugin-1"]
            with patch.object(store, "pool", SingleConnectionPool(connection)):
                due = await store.list_due_github_sync_plugins(1, include_cdn=False)
            assert [item["id"] for item in due] == ["plugin-2"]

            await connection.execute(
                "UPDATE plugin_cdn_subscriptions SET state='error' WHERE plugin_id='plugin-1'"
            )
            with patch.object(store, "pool", SingleConnectionPool(connection)):
                assert [item["id"] for item in await store.list_due_github_sync_plugins(10)] == [
                    "plugin-2"
                ]
        finally:
            await transaction.rollback()
            await connection.close()

    asyncio.run(run())


@pytest.mark.unit
def test_duplicate_submission_preserves_running_lease(market):
    client, _, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    first = client.portal.call(CdnSubscriptions(store).claim, 1)[0]
    assert submit(client, cdn_enabled=True).status_code == 201
    current = client.portal.call(CdnSubscriptions(store).get, plugin["id"])
    assert current["state"] == "running"
    assert current["lease_id"] == first["lease_id"]


@pytest.mark.unit
def test_unavailable_cdn_never_silently_approves_or_registers(market):
    client, app, store, _ = market
    app.state.artifact_runtime.service = None
    response = submit(client, cdn_enabled=True)
    assert response.status_code == 503
    assert response.json()["code"] == "cdn_unavailable"
    assert not store.state["plugins"]
    assert submit(client).json()["status"] == "listed"


@pytest.mark.unit
def test_cdn_toggle_checks_owner_but_disabling_does_not_require_oauth(market):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    store.update_plugin_status(plugin["id"], "listed", plugin["owner_user_id"])
    url = f"/v1/plugins/{plugin['id']}/cdn"
    assert client.patch(url, json={"enabled": False}).status_code == 401
    assert (
        client.patch(
            url, json={"enabled": False}, headers={"x-dev-github-login": "bob"}
        ).status_code
        == 403
    )

    def expired(*_):
        raise HTTPException(403, {"code": "github_authorization_required"})

    app.state.github_access_factory = expired
    response = client.patch(url, json={"enabled": False}, headers={"x-dev-github-login": "alice"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["cdn_enabled"] is False
    assert response.json()["status"] == "listed"
    again = client.patch(url, json={"enabled": False}, headers={"x-dev-github-login": "alice"})
    assert again.json()["cdn_generation"] == response.json()["cdn_generation"]
    assert (
        client.patch(
            url, json={"enabled": True}, headers={"x-dev-github-login": "alice"}
        ).status_code
        == 403
    )
    assert not client.portal.call(CdnSubscriptions(store).claim, 2)
    install_github_access_double(app)
    result = client.post(
        f"/v1/plugins/{plugin['id']}/artifacts/upload",
        headers={"x-dev-github-login": "alice"},
        files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
    )
    assert result.status_code == 409
    assert result.json()["code"] == "cdn_disabled"


@pytest.mark.unit
def test_cdn_preference_allows_owner_or_core_admin_not_other_admins(market):
    client, _, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    url = f"/v1/plugins/{plugin['id']}/cdn"
    subscriptions = CdnSubscriptions(store)
    before = client.portal.call(subscriptions.get, plugin["id"])

    admin = store.upsert_github_user({"login": "bob"})
    store.update_user_role(admin["id"], "admin")
    for enabled in (True, False):
        response = client.patch(
            url, json={"enabled": enabled}, headers={"x-dev-github-login": "bob"}
        )
        assert response.status_code == 403
    assert client.portal.call(subscriptions.get, plugin["id"]) == before
    with pytest.raises(HTTPException) as denied:
        client.portal.call(
            partial(subscriptions.configure, plugin["id"], enabled=False, actor=admin)
        )
    assert denied.value.status_code == 403
    assert client.portal.call(subscriptions.get, plugin["id"]) == before

    core_admin = store.upsert_github_user({"login": "core"})
    store.update_user_role(core_admin["id"], "core_admin")
    disabled = client.patch(url, json={"enabled": False}, headers={"x-dev-github-login": "core"})
    assert disabled.status_code == 200
    assert disabled.json()["cdn_enabled"] is False
    assert client.portal.call(subscriptions.get, plugin["id"])["state"] == "disabled"
    assert (
        client.patch(
            url, json={"enabled": True}, headers={"x-dev-github-login": "core"}
        ).status_code
        == 403
    )
    store.update_user_role(plugin["owner_user_id"], "admin")
    assert (
        client.patch(
            url, json={"enabled": True}, headers={"x-dev-github-login": "alice"}
        ).status_code
        == 200
    )


async def process(app, store, *, source_error=None, stream_archive=None):
    plugin = store.get_plugin("astrbot_plugin_demo")
    subscription = await CdnSubscriptions(store).get(plugin["id"])
    assert subscription is not None
    proof = subscription["authorization"]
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
    download = Mock(
        side_effect=source_error or stream_archive or (lambda _: byte_stream(plugin_zip()))
    )
    app.state.artifact_runtime.service.github.stream_archive = download
    count = await process_cdn_reviews(app, repository_loader=loader)
    return count, loader, download


@pytest.mark.unit
def test_release_asset_digest_must_match_before_admission(market):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    service = app.state.artifact_runtime.service
    package = plugin_zip()
    target = ReviewSource(
        plugin["repo"],
        "release_asset",
        "v1.0.0",
        "a" * 40,
        asset_id=41,
        asset_name="demo.zip",
        asset_sha256="f" * 64,
    )
    service.github.stream_archive = lambda _: byte_stream(package)

    async def run():
        with pytest.raises(ArtifactServiceError) as mismatch:
            await service.submit_review_source(
                plugin=plugin,
                user=store.get_user_by_id(plugin["owner_user_id"]),
                target=target,
                observed_version="v1.0.0",
            )
        assert mismatch.value.code == "sha256_mismatch"
        assert not service.repository.artifacts and not service.repository.jobs

    client.portal.call(run)


@pytest.mark.unit
def test_cdn_retry_uses_first_resolved_sha_and_rechecks_access(market):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    calls = []

    async def stream(source):
        calls.append(source.commit_sha)
        if len(calls) == 1:
            raise GithubSourceError("github_archive_timeout", "timeout", retryable=True)
        yield plugin_zip()

    async def run():
        await process(app, store, stream_archive=stream)
        subs = CdnSubscriptions(store)
        row = await subs.get(plugin["id"])
        assert row is not None
        assert row["state"] == "error" and row["source_target"]["commit_sha"] == "a" * 40
        subs.requests[subs.key(row)]["available_at"] = datetime.now(UTC)
        _, auth, download = await process(app, store, stream_archive=stream)
        auth.assert_awaited_once()
        download.assert_called_once()
        assert calls == ["a" * 40] * 2
        current = await subs.get(plugin["id"])
        assert current is not None
        assert current["state"] == "submitted"

    client.portal.call(run)


@pytest.mark.parametrize("same_bytes", [True, False])
@pytest.mark.unit
def test_automatic_review_cannot_replace_or_relabel_an_existing_version(market, same_bytes):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    service = app.state.artifact_runtime.service
    archive = plugin_zip()

    async def run():
        subs = CdnSubscriptions(store)
        row = await subs.get(plugin["id"])
        assert row is not None
        user = {
            **store.get_user_by_id(plugin["owner_user_id"]),
            "_repository_authorization": row["authorization"],
        }
        original = ResolvedGithubSource(plugin["repo"], "alice", plugin["name"], "main", "c" * 40)
        service.github.stream_archive = lambda _: byte_stream(archive)
        saved = await service.submit_github(
            plugin=plugin,
            user=user,
            source_ref="main",
            resolved_source=original,
            observed_version="v1.0.0",
        )
        before = await service.repository.get_artifact(saved["id"])
        assert before["version"] == ""
        data = archive if same_bytes else plugin_zip(main_source="NEW = True\n")
        await process(app, store, stream_archive=lambda _: byte_stream(data))
        result = await subs.get(plugin["id"])
        assert result is not None
        assert (
            result["state"] == "blocked" and result["last_error_code"] == "review_source_conflict"
        )
        assert result["artifact_id"] is None
        assert await service.repository.get_artifact(saved["id"]) == before
        assert len(service.repository.artifacts) == len(service.repository.jobs) == 1

    client.portal.call(run)


@pytest.mark.unit
def test_direct_github_precheck_sync_reuses_artifact_and_jobs(market):
    client, app, store, metadata = market
    plugin = client.post(
        "/v1/plugins/registrations",
        headers={"x-dev-github-login": "alice"},
        json={
            "name": "astrbot_plugin_demo",
            "repo": "https://github.com/alice/astrbot_plugin_demo",
            "desc": "Direct GitHub sync fixture",
            "author": "Alice",
        },
    ).json()["plugin"]
    package_version = "v2.0.0"
    plugin = store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.0.0"})
    package = plugin_zip(version=package_version)
    resolved = ResolvedGithubSource(
        plugin["repo"],
        "alice",
        "astrbot_plugin_demo",
        "main",
        "a" * 40,
        repo_external_id="repo-fixture",
    )
    service = app.state.artifact_runtime.service
    service.github.resolve = AsyncMock(return_value=resolved)
    service.github.stream_archive = lambda _: byte_stream(package)

    response = client.post(
        f"/v1/plugins/{plugin['id']}/artifacts/github",
        headers={"x-dev-github-login": "alice"},
        json={"source_ref": "main"},
    )
    assert response.status_code == 202
    artifact_id = response.json()["artifact"]["id"]
    repository = app.state.artifact_runtime.repository
    client.portal.call(_activate_compatible_policy, repository)
    submitted = client.portal.call(repository.get_artifact, artifact_id)
    snapshot = submitted["submitted_by_snapshot"]["review_snapshot"]
    assert snapshot["observed_version"] is None

    runner = app.state.artifact_runtime.job_runner
    assert client.portal.call(runner.run_once) == 1
    prechecked = client.portal.call(repository.get_artifact, artifact_id)
    assert prechecked["version"] == package_version
    assert pinned_review_version(prechecked) == prechecked["normalized_version"]
    artifact_count = len(repository.artifacts)
    job_count = len(repository.jobs)

    metadata.return_value = {
        "version": package_version,
        "_review_source": ReviewSource(
            plugin["repo"],
            "default_branch",
            "main",
            "a" * 40,
            repo_external_id="repo-fixture",
        ),
    }

    async def run():
        updated = await main.refresh_plugin_github_metadata_for_plugin(app, plugin)
        assert updated is not None
        assert updated["repo_version"] == package_version
        count, _, download = await process(
            app, store, stream_archive=lambda _: byte_stream(package)
        )
        assert count == 1
        download.assert_called_once()
        assert (await process(app, store))[0] == 0

    client.portal.call(run)

    subscription = client.portal.call(CdnSubscriptions(store).get, plugin["id"])
    assert subscription is not None
    assert subscription["state"] == "submitted"
    assert subscription["artifact_id"] == artifact_id
    assert subscription["requested_version"] == "2.0.0"
    assert store.get_plugin(plugin["id"])["repo_version"] == package_version
    assert len(repository.artifacts) == artifact_count
    assert len(repository.jobs) == job_count
    reviewed = client.portal.call(repository.get_artifact, artifact_id)
    assert pinned_review_version(reviewed) == reviewed["normalized_version"]


@pytest.mark.unit
def test_automatic_review_downloads_once_pins_commit_and_requeues_only_new_versions(market):
    client, app, store, metadata = market
    plugin = submit(
        client, cdn_enabled=True, repo="https://github.com/Alice/AstrBot_Plugin_Demo"
    ).json()

    async def run():
        count, _, download = await process(app, store)
        assert count == 1
        download.assert_called_once()
        repo = app.state.artifact_runtime.repository
        assert len(repo.artifacts) == 1
        artifact = next(iter(repo.artifacts.values()))
        assert artifact["source_commit_sha"] == "a" * 40
        snapshot = artifact["submitted_by_snapshot"]["review_snapshot"]
        saved_subscription = await CdnSubscriptions(store).get(plugin["id"])
        assert saved_subscription is not None
        assert snapshot["source_target"] == saved_subscription["source_target"]
        assert (
            snapshot["source_repo"] == snapshot["source_target"]["repo"] == plugin["repo"].lower()
        )
        proof = artifact["submitted_by_snapshot"]["repository_authorization"]
        assert proof["mode"] == "cdn_subscription"
        assert proof["origin"] == "automatic_cdn_update"
        assert "auth_reference" not in proof
        await CdnSubscriptions(store).queue_version(plugin)
        assert (await process(app, store))[0] == 0
        assert len(repo.artifacts) == 1
        metadata.return_value = {
            "version": "v2.0.0",
            "_review_source": ReviewSource(
                plugin["repo"], "default_branch", "Main", "b" * 40, repo_external_id="repo-fixture"
            ),
        }
        updated = await main.refresh_plugin_github_metadata_for_plugin(app, plugin)
        assert updated is not None
        row = await CdnSubscriptions(store).get(plugin["id"])
        assert row is not None
        assert row["requested_version"] == "2.0.0" and row["state"] == "queued"
        await CdnSubscriptions(store).queue_version(updated)
        claims = await CdnSubscriptions(store).claim(2)
        assert len(claims) == 1
        assert not await CdnSubscriptions(store).claim(2)
        await CdnSubscriptions(store).queue_version(plugin)
        latest = await CdnSubscriptions(store).get(plugin["id"])
        assert latest is not None
        assert latest["requested_version"] == "2.0.0"

    client.portal.call(run)


@pytest.mark.unit
def test_mixed_case_github_cdn_resolves_builds_and_reuses_publication(market, monkeypatch):
    client, app, store, _ = market
    canonical = "https://github.com/alice/astrbot_plugin_demo"
    response = submit(client, cdn_enabled=True, repo="https://github.com/ALICE/AstrBot_Plugin_Demo")
    assert response.status_code == 201
    plugin = response.json()
    subscriptions = CdnSubscriptions(store)
    owner = store.get_user_by_id(plugin["owner_user_id"])
    store.upsert_options({"GITHUB_API_TOKEN": "fixture-site-token"})
    bundle = plugin_zip()
    commit = "a" * 40
    api = "https://api.github.com/repos/alice/astrbot_plugin_demo"
    archive_url = f"https://codeload.github.com/alice/astrbot_plugin_demo/zip/{commit}"
    calls = []

    async def run():
        row = await subscriptions.get(plugin["id"])
        assert row is not None
        proof = {**row["authorization"], "repo": canonical}
        current = await subscriptions.configure(
            plugin["id"], enabled=True, actor=owner, authorization=proof
        )
        assert current["cdn_generation"] == plugin["cdn_generation"]

        async def github(request):
            url = str(request.url)
            calls.append(url)
            if url == api:
                return httpx.Response(
                    200,
                    json=github_repo(
                        id=proof["id"],
                        owner={"id": proof["owner_id"]},
                        full_name="Alice/AstrBot_Plugin_DEMO",
                        default_branch="Main",
                    ),
                )
            if url == archive_url:
                return httpx.Response(200, content=bundle)
            raise AssertionError(f"Unexpected URL: {url}")

        mock_http(monkeypatch, main, github)

        async def review():
            count = await process_cdn_reviews(
                app,
                repository_loader=lambda repo: main.fetch_publication_repository(app, repo),
            )
            assert count == 1
            result = await subscriptions.get(plugin["id"])
            assert result is not None
            assert result["state"] == "submitted", result["last_error_code"]
            return result["artifact_id"]

        artifacts = app.state.artifact_runtime.repository.artifacts
        artifacts["previous"] = {
            "id": "previous",
            "plugin_id": plugin["id"],
            "source_repo": "https://github.com/previous-owner/astrbot_plugin_demo",
            "archive_sha256": "b" * 64,
            "version": "v1.0.0",
            "publication_status": "published",
        }
        store.update_plugin_metadata(plugin["id"], {"current_artifact_id": "previous"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(github)) as archive:
            with monkeypatch.context() as patch:
                patch.setattr(app.state.artifact_runtime.service.github, "archive_client", archive)
                artifact_id = await review()
        assert artifact_id != "previous"
        artifact = artifacts[artifact_id]
        assert artifact["source_repo"] == canonical
        assert artifact["source_ref"] == "Main"
        assert artifact["source_commit_sha"] == commit
        assert artifact["archive_sha256"] == sha256(bundle).hexdigest()
        assert calls == [api, archive_url]

        artifact.update(publication_status="published", version="v1.0.0")
        store.update_plugin_metadata(plugin["id"], {"current_artifact_id": artifact_id})
        await subscriptions.configure(plugin["id"], enabled=False, actor=owner)
        await subscriptions.configure(
            plugin["id"],
            enabled=True,
            actor=owner,
            authorization=proof,
            source_target=ReviewSource(**row["source_target"]),
            observed_version="v1.0.0",
        )
        calls.clear()
        assert await review() == artifact_id
        assert calls == [api]

    client.portal.call(run)


@pytest.mark.parametrize(
    "repo_url",
    [
        "https://github.com/other/astrbot_plugin_demo",
        "https://github.com/alice/astrbot_plugin_demo/tree/Main",
        "https://github.com/alice/astrbot_plugin_demo?ref=Main",
    ],
)
@pytest.mark.unit
def test_submit_github_rejects_changed_or_invalid_resolved_repo(market, repo_url):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    service = app.state.artifact_runtime.service
    service.github.stream_archive = Mock(side_effect=AssertionError("Unexpected download"))
    source = ResolvedGithubSource(repo_url, "alice", "astrbot_plugin_demo", "Main", "a" * 40)

    with pytest.raises(ArtifactServiceError) as denied:
        client.portal.call(
            partial(
                service.submit_github,
                plugin=plugin,
                user=store.get_user_by_id(plugin["owner_user_id"]),
                source_ref=source.requested_ref,
                resolved_source=source,
            )
        )
    assert (denied.value.status_code, denied.value.code) == (409, "github_repository_changed")
    service.github.stream_archive.assert_not_called()


@pytest.mark.unit
def test_fetch_failure_is_durable_and_expired_leases_recover_without_stale_completion(market):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()

    async def run():
        subscriptions = CdnSubscriptions(store)
        unavailable = AsyncMock(side_effect=HTTPException(503, {"code": "github_unavailable"}))
        assert await process_cdn_reviews(app, repository_loader=unavailable) == 1
        row = await subscriptions.get(plugin["id"])
        assert row is not None
        assert row["state"] == "error" and row["last_error_code"] == "github_unavailable"
        assert not app.state.artifact_runtime.repository.artifacts
        subscriptions.requests[subscriptions.key(row)]["available_at"] = datetime.now(
            UTC
        ) - timedelta(seconds=1)
        first = (await subscriptions.claim(1))[0]
        subscriptions.requests[subscriptions.key(first)]["lease_until"] = datetime.now(
            UTC
        ) - timedelta(seconds=1)
        second = (await subscriptions.claim(1))[0]
        await subscriptions.finish(first, error_code="old_failure")
        current = await subscriptions.get(plugin["id"])
        assert current is not None
        assert current["lease_id"] == second["lease_id"]
        await subscriptions.configure(
            plugin["id"], enabled=False, actor=store.get_user_by_id(plugin["owner_user_id"])
        )
        await subscriptions.finish(second)
        current = await subscriptions.get(plugin["id"])
        assert current is not None
        assert current["state"] == "disabled"

    client.portal.call(run)


@pytest.mark.parametrize(
    ("failure", "state", "code"),
    [
        (ArtifactStorageError("archive_too_large", "too large"), "blocked", "archive_too_large"),
        (
            ArtifactStorageError("quarantine_object_missing", "missing"),
            "error",
            "quarantine_object_missing",
        ),
        (
            GithubSourceError("github_source_not_found", "missing"),
            "blocked",
            "github_source_not_found",
        ),
        (
            GithubSourceError("github_api_timeout", "timeout", retryable=True),
            "error",
            "github_api_timeout",
        ),
        (PrecheckError("repo_invalid", "invalid repo"), "blocked", "repo_invalid"),
        (
            ArtifactServiceError("cdn_disabled", "disabled", status_code=409),
            "blocked",
            "cdn_disabled",
        ),
        (HTTPException(413, {"code": "archive_too_large"}), "blocked", "archive_too_large"),
        (RuntimeError("temporary failure"), "error", "cdn_review_unavailable"),
    ],
)
@pytest.mark.unit
def test_cdn_review_classifies_permanent_and_transient_failures(market, failure, state, code):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()

    async def run():
        if isinstance(failure, GithubSourceError):
            count, _, download = await process(app, store, source_error=failure)
            download.assert_called_once()
        else:
            service = app.state.artifact_runtime.service
            service.submit_github = AsyncMock(side_effect=failure)
            count, _, _ = await process(app, store)
            service.submit_github.assert_awaited_once()
        assert count == 1
        subscriptions = CdnSubscriptions(store)
        row = await subscriptions.get(plugin["id"])
        assert row is not None
        assert row["state"] == state and row["last_error_code"] == code
        subscriptions.requests[subscriptions.key(row)]["available_at"] = datetime.now(
            UTC
        ) - timedelta(seconds=1)
        assert bool(await subscriptions.claim(1)) is (state == "error")

    client.portal.call(run)


@pytest.mark.unit
def test_new_version_requeues_blocked_cdn_review(market):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    app.state.artifact_runtime.service.submit_github = AsyncMock(
        side_effect=ArtifactStorageError("archive_too_large", "too large")
    )

    async def run():
        subscriptions = CdnSubscriptions(store)
        assert (await process(app, store))[0] == 1
        current = await subscriptions.get(plugin["id"])
        assert current is not None
        assert current["state"] == "blocked"
        updated = store.update_plugin_metadata(plugin["id"], {"repo_version": "v2.0.0"})
        await subscriptions.queue_version(
            updated,
            ReviewSource(
                updated["repo"], "default_branch", "main", "b" * 40, repo_external_id="repo-fixture"
            ),
        )
        row = await subscriptions.get(plugin["id"])
        assert row is not None
        assert row["state"] == "queued" and row["requested_version"] == "2.0.0"
        assert len(await subscriptions.claim(1)) == 1

    client.portal.call(run)


@pytest.mark.unit
def test_relisting_same_version_requeues_only_plugin_unlisted_cdn_review(market):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()

    async def run():
        subscriptions = CdnSubscriptions(store)
        queued = await subscriptions.get(plugin["id"])
        assert queued is not None
        generation = queued["generation"]
        version = queued["requested_version"]
        repository = app.state.artifact_runtime.repository
        withdrawn_artifact = await repository.create_artifact(
            {
                "id": "cdn-withdrawn-artifact",
                "plugin_id": plugin["id"],
                "source_type": "upload",
                "source_repo": plugin["repo"],
                "archive_sha256": "a" * 64,
                "size_bytes": 1,
                "quarantine_key": "quarantine/cdn-withdrawn.zip",
                "submitted_by": plugin["owner_user_id"],
            }
        )
        subscriptions.requests[subscriptions.key(queued)]["artifact_id"] = withdrawn_artifact["id"]
        subscriptions.rows[plugin["id"]]["artifact_id"] = withdrawn_artifact["id"]
        for requested_version, error_code in (
            ("2.0.0", "review_source_conflict"),
            ("3.0.0", "archive_too_large"),
        ):
            subscriptions.requests[(plugin["id"], generation, requested_version)] = {
                "plugin_id": plugin["id"],
                "generation": generation,
                "requested_version": requested_version,
                "observed_version": f"v{requested_version}",
                "observed_at": datetime.now(UTC),
                "source_target": {},
                "state": "blocked",
                "artifact_id": None,
                "lease_id": "",
                "lease_until": None,
                "available_at": datetime.now(UTC),
                "last_error_code": error_code,
            }

        await app.state.artifact_runtime.repository.unlist_plugin(
            plugin["id"], "reviewer", "测试下架"
        )
        blocked = await subscriptions.get(plugin["id"])
        assert blocked is not None
        assert (blocked["state"], blocked["last_error_code"]) == ("blocked", "plugin_unlisted")
        assert blocked["artifact_id"] == withdrawn_artifact["id"]
        assert repository.artifacts[withdrawn_artifact["id"]]["review_status"] == "withdrawn"

        listed = store.update_plugin_status(plugin["id"], "listed", plugin["owner_user_id"])
        assert listed is not None
        source = ReviewSource(
            listed["repo"], "default_branch", "main", "b" * 40, repo_external_id="repo-fixture"
        )
        for requested_version, error_code in (
            ("2.0.0", "review_source_conflict"),
            ("3.0.0", "archive_too_large"),
        ):
            candidate = store.update_plugin_metadata(
                plugin["id"], {"repo_version": f"v{requested_version}"}
            )
            assert candidate is not None
            await subscriptions.queue_version(candidate, source)
            still_blocked = await subscriptions.get(plugin["id"])
            assert still_blocked is not None
            assert (
                still_blocked["requested_version"],
                still_blocked["state"],
                still_blocked["last_error_code"],
            ) == (requested_version, "blocked", error_code)

        relisted = store.update_plugin_metadata(
            plugin["id"], {"repo_version": queued["observed_version"]}
        )
        assert relisted is not None
        await subscriptions.queue_version(relisted, source)

        recovered = await subscriptions.get(plugin["id"])
        assert recovered is not None
        assert (
            recovered["generation"],
            recovered["requested_version"],
            recovered["state"],
            recovered["last_error_code"],
        ) == (generation, version, "queued", "")
        assert recovered["artifact_id"] is None
        assert subscriptions.rows[plugin["id"]]["artifact_id"] is None
        claims = await subscriptions.claim(10)
        assert (
            len(claims) == 1
            and claims[0]["requested_version"] == version
            and claims[0]["artifact_id"] is None
        )
        assert not await subscriptions.claim(1)
        for requested_version, state in (
            ("4.0.0", "queued"),
            ("5.0.0", "submitted"),
        ):
            subscriptions.requests[(plugin["id"], generation, requested_version)] = {
                "plugin_id": plugin["id"],
                "generation": generation,
                "requested_version": requested_version,
                "observed_version": f"v{requested_version}",
                "observed_at": datetime.now(UTC),
                "source_target": source.as_dict(),
                "state": state,
                "artifact_id": withdrawn_artifact["id"],
                "lease_id": "",
                "lease_until": None,
                "available_at": datetime.now(UTC),
                "last_error_code": "",
            }
            candidate = store.update_plugin_metadata(
                plugin["id"], {"repo_version": f"v{requested_version}"}
            )
            assert candidate is not None
            await subscriptions.queue_version(candidate, source)
            ordinary = subscriptions.requests[(plugin["id"], generation, requested_version)]
            assert ordinary["state"] == state
            assert ordinary["artifact_id"] == withdrawn_artifact["id"]
            assert subscriptions.rows[plugin["id"]]["artifact_id"] == (withdrawn_artifact["id"])
        for requested_version, error_code in (
            ("2.0.0", "review_source_conflict"),
            ("3.0.0", "archive_too_large"),
        ):
            unchanged = subscriptions.requests[(plugin["id"], generation, requested_version)]
            assert (unchanged["state"], unchanged["last_error_code"]) == ("blocked", error_code)

    client.portal.call(run)


@pytest.mark.parametrize("when", ["before", "during", "off_then_on"])
@pytest.mark.unit
def test_disable_or_toggle_during_publish_cannot_expose_old_job_or_send_failure_mail(
    when, tmp_path
):
    store, repository, _, checker, runner, job = setup_runner()
    storage = LocalArtifactStorage(tmp_path, "https://market.example.test/packages")
    runner.storage = storage
    owner = {"id": "owner", "role": "user"}
    proof = {"repo": store.state["plugins"][0]["repo"], "user_id": "owner"}
    checker.verify_mock.return_value = {"repo": proof["repo"], "owner_user_id": "owner"}

    async def run():
        preferences = CdnSubscriptions(store)

        async def disable():
            await preferences.configure("astrbot_plugin_demo", enabled=False, actor=owner)
            if when == "off_then_on":
                await preferences.configure(
                    "astrbot_plugin_demo", enabled=True, actor=owner, authorization=proof
                )

        artifact = repository.artifacts[job["artifact_id"]]
        artifact["submitted_by_snapshot"]["repository_authorization"]["mode"] = "cdn_subscription"
        saved = await storage.put_quarantine(
            byte_stream(plugin_zip()), artifact["quarantine_key"], 65536
        )
        artifact.update(archive_sha256=saved.sha256, size_bytes=saved.size_bytes)
        copied = []
        publish = storage.publish_if_absent

        async def copy_then_disable(
            source_key: str,
            published_key: str,
            expected_sha256: str,
            expected_size_bytes: int | None = None,
        ) -> StoredObject:
            assert expected_size_bytes == saved.size_bytes
            result = await publish(source_key, published_key, expected_sha256, expected_size_bytes)
            copied.append(result.key)
            await disable()
            return result

        with patch.object(storage, "publish_if_absent", new=copy_then_disable):
            if when == "before":
                await disable()
            with pytest.raises(JobExecutionError) as denied:
                await runner._run_publish(job)
        assert denied.value.code == "cdn_disabled_or_changed" and not denied.value.retryable
        assert artifact["publication_status"] == "publish_failed"
        if when == "before":
            assert not copied
        else:
            (key,) = copied
            published = await storage.stat_published(key)
            assert published is not None
            assert published.sha256 == saved.sha256
            (cleanup,) = [
                item for item in repository.jobs.values() if item["type"] == "cleanup_orphan"
            ]
            await runner._run_cleanup_orphan(cleanup)
            assert await storage.stat_published(key) is None
        assert store.state["plugins"][0]["current_artifact_id"] is None
        assert not repository.outbox

    asyncio.run(run())


@pytest.mark.unit
def test_subscription_allows_expired_oauth_only_for_approved_bound_package(tmp_path):
    async def run():
        fixture_request, store, artifact, decision, proof = await manual_fixture(tmp_path)
        request = Request({"type": "http", "app": fixture_request.app})
        actor = store.get_user_by_id(artifact["submitted_by"])
        assert actor is not None
        await CdnSubscriptions(store).configure(
            artifact["plugin_id"], enabled=True, actor=actor, authorization=proof
        )
        artifact["submitted_by_snapshot"]["repository_authorization"]["mode"] = "cdn_subscription"
        artifact["submitted_by_snapshot"]["repository_authorization"].pop("auth_reference")
        decision.update(source="policy", action="auto_approve")
        loader = AsyncMock(return_value=github_repo())
        result = await verify_publication_access(request, "a1", site_repository_loader=loader)
        assert result["archive_sha256"] == artifact["archive_sha256"]
        artifact["review_status"] = "pending_review"
        with pytest.raises(HTTPException) as denied:
            await verify_publication_access(request, "a1", site_repository_loader=loader)
        assert denied.value.status_code == 403
        artifact["review_status"] = "approved"
        await CdnSubscriptions(store).configure(artifact["plugin_id"], enabled=False, actor=actor)
        with pytest.raises(HTTPException) as disabled:
            await verify_publication_access(request, "a1", site_repository_loader=loader)
        detail = disabled.value.detail
        assert isinstance(detail, Mapping)
        detail_map: Mapping[str, object] = {str(key): value for key, value in detail.items()}
        assert detail_map["code"] == "cdn_disabled_or_changed"

    asyncio.run(run())


@pytest.mark.unit
def test_feed_never_exposes_disabled_or_unreviewed_new_version(market):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    publication = {
        "id": "published-1",
        "plugin_id": plugin["id"],
        "source_repo": plugin["repo"],
        "version": "v1.0.0",
        "publication_status": "published",
        "download_url": "https://cdn.example.test/1.zip",
    }
    app.state.artifact_runtime.repository.artifacts[publication["id"]] = publication
    store.update_plugin_metadata(plugin["id"], {"current_artifact_id": publication["id"]})
    store.update_plugin_status(plugin["id"], "listed", plugin["owner_user_id"])
    plugin_key = f"{plugin['author']}/{plugin['name']}"
    assert (
        client.get("/plugins.json").json()[plugin_key]["download_url"]
        == f"{app.state.settings.web_url}/packages/{plugin['id']}/{publication['id']}"
    )
    published_md5 = client.get("/plugins-md5.json").json()["md5"]
    assert client.get("/v1/astrbot/plugins-md5.json").json()["md5"] == published_md5
    store.update_plugin_metadata(plugin["id"], {"repo_version": "v2.0.0"})
    assert "download_url" not in client.get("/plugins.json").json()[plugin_key]
    changed_md5 = client.get("/plugins-md5.json").json()["md5"]
    assert changed_md5 != published_md5
    assert client.get("/v1/astrbot/plugins-md5.json").json()["md5"] == changed_md5
    store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.0.0"})
    assert (
        client.patch(
            f"/v1/plugins/{plugin['id']}/cdn",
            json={"enabled": False},
            headers={"x-dev-github-login": "alice"},
        ).status_code
        == 200
    )
    for path in ("/plugins.json", "/v1/astrbot/plugins", "/v1/astrbot/plugins.json"):
        assert "download_url" not in client.get(path).json()[plugin_key]
    assert (
        client.get("/v1/astrbot/plugins-md5.json").json()["md5"]
        == client.get("/plugins-md5.json").json()["md5"]
    )
    assert client.get("/v1/plugins").json()["items"][0]["download_url"] == ""
    assert app.state.artifact_runtime.repository.artifacts[publication["id"]] == publication


@pytest.mark.integration
def test_postgres_cdn_leases_and_publication_fence():
    import asyncpg

    from app.artifacts.repository import PgArtifactRepository
    from app.store import PgRedisMarketStore
    from test_advanced_artifact_postgres import artifact_payload, seed_market
    from tests.support.services import isolated_database

    async def run():
        async with isolated_database() as url:
            seed_connection = await asyncpg.connect(url)
            pool = None
            try:
                await seed_market(seed_connection)
                store = PgRedisMarketStore(url, "redis://unused", 60)
                pool = await asyncpg.create_pool(
                    url,
                    min_size=2,
                    max_size=4,
                    init=store._init_connection,
                )
                store.pool = pool
                repository = PgArtifactRepository(store)
                plugin = await store.get_plugin("plugin-1")
                owner = await store.get_user_by_id("owner-1")
                assert plugin is not None and owner is not None
                proof = {
                    "id": "repo-1",
                    "repo": plugin["repo"],
                    "owner_id": "100",
                    "user_id": "owner-1",
                    "github_user_id": "100",
                    "plugin_owner_user_id": "owner-1",
                    "mode": "cdn_subscription",
                    "auth_reference": "expired-session-reference",
                    "verified_at": "2026-09-27T00:00:00Z",
                }
                artifact = await repository.create_artifact(
                    {
                        **artifact_payload("a"),
                        "submitted_by_snapshot": {"repository_authorization": proof},
                    }
                )
                await seed_connection.execute(
                    """
                    UPDATE market_plugins
                       SET status='listed', repo_version='v1.0.0', current_artifact_id=$1,
                           metadata=metadata || '{"cdn_enabled": false, "cdn_generation": 0}'::jsonb
                     WHERE id='plugin-1'
                    """,
                    artifact["id"],
                )
                await seed_connection.execute(
                    """
                    UPDATE plugin_artifacts
                       SET review_status='approved', publication_status='published',
                           version='v1.0.0', normalized_version='1.0.0'
                     WHERE id=$1
                    """,
                    artifact["id"],
                )

                plugin = await store.get_plugin("plugin-1")
                assert plugin is not None
                subscriptions = CdnSubscriptions(store, repository=repository)
                enabled = await subscriptions.configure(
                    "plugin-1",
                    enabled=True,
                    actor=owner,
                    authorization=proof,
                    queue_review=False,
                )
                current = await subscriptions.get("plugin-1")
                assert current is not None
                assert enabled["cdn_enabled"] is True
                assert enabled["cdn_generation"] == 1
                assert current["generation"] == enabled["cdn_generation"]
                assert current["state"] == "idle"
                assert current["requested_version"] == "1.0.0"
                assert "auth_reference" not in current["authorization"]

                disabled = await subscriptions.configure("plugin-1", enabled=False, actor=owner)
                assert disabled["cdn_enabled"] is False
                assert disabled["status"] == "listed"
                assert disabled["current_artifact_id"] == artifact["id"]
                assert disabled["cdn_generation"] == 2
                reopened = await subscriptions.configure(
                    "plugin-1",
                    enabled=True,
                    actor=owner,
                    authorization=proof,
                    queue_review=False,
                )
                assert reopened["cdn_enabled"] is True
                assert reopened["cdn_generation"] == 3
                current = await subscriptions.get("plugin-1")
                assert current is not None
                assert current["state"] == "idle"

                with pytest.raises(CdnPublicationError):
                    await repository.publish_artifact(
                        artifact["id"],
                        expected_artifact=artifact,
                        published_key="never",
                        download_url="https://cdn.example.test/never",
                        expected_cdn_generation=enabled["cdn_generation"],
                    )
                job = await repository.enqueue_job(
                    {
                        "artifact_id": artifact["id"],
                        "type": "publish",
                        "payload": {"expected_repo_version": "v1.0.0"},
                        "idempotency_key": "current-cdn-generation",
                    }
                )
                assert job["payload"]["cdn_generation"] == reopened["cdn_generation"]

                updated = await store.update_plugin_metadata("plugin-1", {"repo_version": "v2.0.0"})
                assert updated is not None
                await subscriptions.queue_version(
                    updated,
                    ReviewSource(
                        plugin["repo"],
                        "default_branch",
                        "main",
                        "b" * 40,
                        repo_external_id=proof["id"],
                    ),
                )
                queued = await seed_connection.fetchrow(
                    """
                    SELECT state, generation, requested_version
                      FROM plugin_cdn_review_requests
                     WHERE plugin_id='plugin-1' AND generation=$1 AND requested_version='2.0.0'
                    """,
                    reopened["cdn_generation"],
                )
                assert queued is not None
                assert queued["state"] == "queued"

                competing = await asyncio.gather(
                    CdnSubscriptions(store, repository=repository).claim(1),
                    CdnSubscriptions(store, repository=repository).claim(1),
                )
                assert sorted(len(batch) for batch in competing) == [0, 1]
                first = next(batch[0] for batch in competing if batch)
                assert first["requested_version"] == "2.0.0"
                await seed_connection.execute(
                    """
                    UPDATE plugin_cdn_review_requests
                       SET lease_until=now() - interval '1 second'
                     WHERE plugin_id=$1 AND generation=$2 AND requested_version=$3
                    """,
                    first["plugin_id"],
                    first["generation"],
                    first["requested_version"],
                )
                second = (await subscriptions.claim(1))[0]
                assert second["lease_id"] != first["lease_id"]

                await subscriptions.finish(first, error_code="stale_lease")
                after_stale_finish = await seed_connection.fetchrow(
                    """
                    SELECT state, lease_id
                      FROM plugin_cdn_review_requests
                     WHERE plugin_id=$1 AND generation=$2 AND requested_version=$3
                    """,
                    second["plugin_id"],
                    second["generation"],
                    second["requested_version"],
                )
                assert after_stale_finish is not None
                assert after_stale_finish["state"] == "running"
                assert after_stale_finish["lease_id"] == second["lease_id"]

                closed = await subscriptions.configure("plugin-1", enabled=False, actor=owner)
                assert closed["cdn_enabled"] is False
                assert closed["cdn_generation"] == reopened["cdn_generation"] + 1
                await subscriptions.finish(
                    second,
                    error_code="late_error",
                    blocked=True,
                    notification={
                        "event_type": "cdn_review_blocked",
                        "aggregate_type": "plugin_cdn_subscription",
                        "aggregate_id": "plugin-1",
                        "recipient_user_id": "owner-1",
                        "payload": {
                            "plugin_name": "astrbot_plugin_advanced",
                            "version": "2.0.0",
                            "error_code": "late_error",
                        },
                        "dedupe_key": "late-cdn-review-error",
                    },
                )
                final = await subscriptions.get("plugin-1")
                assert final is not None
                assert final["state"] == "disabled"
                assert final["generation"] == closed["cdn_generation"]
                assert await seed_connection.fetchval("SELECT count(*) FROM outbox_events") == 0
            finally:
                if pool is not None:
                    await pool.close()
                await seed_connection.close()

    asyncio.run(run())


@pytest.mark.unit
def test_muted_owner_cannot_enable_or_automatically_submit_but_can_disable(market):
    client, app, store, _ = market
    plugin = submit(client, cdn_enabled=True).json()
    user = store.get_user_by_id(plugin["owner_user_id"])
    user["muted_until"] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()

    async def run():
        assert (await process(app, store))[0] == 1
        subscription = await CdnSubscriptions(store).get(plugin["id"])
        assert subscription is not None
        assert subscription["state"] == "blocked"
        assert subscription["last_error_code"] == "user_muted"
        assert not app.state.artifact_runtime.repository.artifacts

    client.portal.call(run)
    url = f"/v1/plugins/{plugin['id']}/cdn"
    headers = {"x-dev-github-login": "alice"}
    assert client.patch(url, json={"enabled": False}, headers=headers).status_code == 200
    assert client.patch(url, json={"enabled": True}, headers=headers).status_code == 403
