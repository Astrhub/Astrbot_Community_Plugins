from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.main as main_module
from app.artifacts.repository import InMemoryArtifactRepository
from app.config import load_settings
from app.git_sources.gitea import GiteaAdapter
from app.git_sources.gitlab import GitLabAdapter
from app.git_sources.models import parse_repository_ref
from app.git_sources.registry import get_provider_oauth_config
from app.git_sources.v5_providers import AtomGitAdapter, GiteeAdapter
from app.store import InMemoryMarketStore
from tests.support.http import use_async_client

pytestmark = pytest.mark.unit


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.deleted: list[str] = []
        self.expirations: dict[str, int] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, *, ex: int) -> None:
        self.values[key] = value
        self.expirations[key] = ex

    async def delete(self, key: str) -> int:
        self.deleted.append(key)
        return int(self.values.pop(key, None) is not None)


def _response(url: str, status_code: int, **kwargs: Any) -> httpx.Response:
    return httpx.Response(status_code, request=httpx.Request("GET", url), **kwargs)


def _fake_async_client(
    handler: Callable[[str, dict[str, str]], httpx.Response],
) -> type:
    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(
            self,
            url: str,
            *,
            headers: dict[str, str] | None = None,
        ) -> httpx.Response:
            return handler(url, headers or {})

    return FakeAsyncClient


def _make_store(
    *, cdn_enabled: bool = True, tokens: str = ""
) -> tuple[InMemoryMarketStore, dict[str, Any]]:
    store = InMemoryMarketStore({"options": {"GITHUB_API_TOKEN": tokens}} if tokens else None)
    owner = store.upsert_github_user({"id": "owner-1", "login": "alice", "name": "Alice"})
    plugin = store.register_plugin(
        owner,
        {
            "name": "astrbot_plugin_demo",
            "display_name": "Demo Plugin",
            "desc": "Demo plugin description",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_demo",
            "version": "1.2.0",
            "astrbot_version": ">=4.27.0",
            "support_platforms": ["aiocqhttp", "telegram"],
            "cdn_enabled": cdn_enabled,
        },
    )
    store.update_plugin_status(plugin["id"], "listed", None)
    plugin = store.get_plugin(plugin["id"]) or plugin
    return store, plugin


def _make_client(store: InMemoryMarketStore, *, enable_artifacts: bool = True) -> TestClient:
    settings = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "GITHUB_METADATA_SYNC_ENABLED": "true",
            "WEB_URL": "https://market.example.org",
            "PLUGIN_CDN_ENABLED": "true" if enable_artifacts else "false",
        }
    )
    app = main_module.create_app(settings=settings, store=store)
    return TestClient(app)


def _app(client: TestClient) -> FastAPI:
    app = client.app
    assert isinstance(app, FastAPI)
    return app


def test_github_changelog_uses_redis_cache_and_refreshes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, plugin = _make_store(tokens="token-a")
    redis = FakeRedis()
    contents_url = "https://api.github.com/repos/alice/astrbot_plugin_demo/contents"
    raw_root = "https://raw.githubusercontent.com/alice/astrbot_plugin_demo/main"
    files = {"CHANGELOG.md": "# Original notes", "changelog.md": "# New notes"}
    calls: list[str] = []

    def handler(url: str, headers: dict[str, str]) -> httpx.Response:
        calls.append(url)
        if url == contents_url:
            return _response(url, 200, json=[{"type": "file", "name": name} for name in files])
        name = url.removeprefix(f"{contents_url}/")
        if name not in files:
            return _response(url, 404, json={"message": "Not Found"})
        return _response(
            url,
            200,
            json={
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(files[name].encode()).decode(),
                "download_url": f"{raw_root}/{name}",
            },
        )

    def assert_file(response: httpx.Response, name: str, *, cached: bool) -> None:
        assert response.status_code == 200
        assert response.headers["cache-control"] == "private, no-store"
        body = response.json()
        assert body["source"] == "file"
        assert body["file_path"] == name
        assert body["content"] == files[name]
        assert body["cached"] is cached

    use_async_client(monkeypatch, main_module, _fake_async_client(handler))
    plugin_id = plugin["id"]
    endpoint = f"/v1/plugins/{plugin_id}/changelog"
    lower_url = f"{raw_root}/changelog.md"
    with (
        patch.object(store, "redis", new=redis, create=True),
        _make_client(store) as client,
    ):
        store.update_plugin_metadata(plugin_id, {"changelog_url": f"{raw_root}/CHANGELOG.md"})
        assert_file(client.get(endpoint), "CHANGELOG.md", cached=False)

        store.update_plugin_metadata(plugin_id, {"changelog_url": lower_url})
        assert_file(client.get(endpoint), "changelog.md", cached=False)
        current = store.update_plugin_metadata(plugin_id, {"changelog_url": f" {lower_url} "})
        assert current is not None
        assert_file(client.get(endpoint), "changelog.md", cached=True)
        assert calls == [f"{contents_url}/CHANGELOG.md", f"{contents_url}/changelog.md"]
        calls.clear()

        files["changelog.md"] = "# Refreshed notes"
        assert_file(client.post(f"{endpoint}/refresh"), "changelog.md", cached=False)
        assert main_module.plugin_changelog_cache_key(current) in redis.deleted
        assert_file(client.get(endpoint), "changelog.md", cached=True)

        asyncio.run(main_module.invalidate_plugin_document_caches(store, current))
        assert_file(client.get(endpoint), "changelog.md", cached=False)
        assert calls == [f"{contents_url}/changelog.md"] * 2
        calls.clear()

        store.update_plugin_metadata(plugin_id, {"changelog_url": ""})
        assert_file(client.get(endpoint), "CHANGELOG.md", cached=False)
        assert_file(client.get(endpoint), "CHANGELOG.md", cached=True)
        assert_file(client.post(f"{endpoint}/refresh"), "CHANGELOG.md", cached=False)

    assert calls == [contents_url, f"{contents_url}/CHANGELOG.md"] * 2


def test_github_changelog_falls_back_to_releases_and_caches_empty_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, plugin = _make_store()
    redis = FakeRedis()

    def release_handler(url: str, headers: dict[str, str]) -> httpx.Response:
        if url.endswith("/contents"):
            return _response(url, 200, json=[{"type": "file", "name": "README.md"}])
        if "/releases?" in url:
            return _response(
                url,
                200,
                json=[
                    {
                        "tag_name": "v1.2.0",
                        "name": "v1.2.0 Release",
                        "body": "### Highlights\n- Faster startup",
                        "prerelease": False,
                        "draft": False,
                        "published_at": "2026-12-01T10:00:00Z",
                        "html_url": "https://github.com/alice/astrbot_plugin_demo/releases/tag/v1.2.0",
                        "target_commitish": "a" * 40,
                    },
                    {
                        "tag_name": "v1.3.0-draft",
                        "name": "Draft",
                        "body": "secret draft",
                        "draft": True,
                    },
                ],
            )
        return _response(url, 404, json={"message": "Not Found"})

    use_async_client(monkeypatch, main_module, _fake_async_client(release_handler))

    with (
        patch.object(store, "redis", new=redis, create=True),
        _make_client(store, enable_artifacts=False) as client,
    ):
        fallback = client.get(f"/v1/plugins/{plugin['id']}/changelog")
        assert fallback.status_code == 200
        payload = fallback.json()
        assert payload["source"] == "releases"
        assert len(payload["releases"]) == 1
        assert payload["releases"][0]["tag_name"] == "v1.2.0"

        store.update_plugin_metadata(
            plugin["id"], {"changelog_url": f"{plugin['repo']}/raw/main/CHANGELOG.md"}
        )
        versions = client.get(f"/v1/plugins/{plugin['id']}/versions")
        assert versions.status_code == 200
        assert versions.json()["cached"] is True

    # Now test empty state when neither CHANGELOG.md nor Releases exist
    store2, plugin2 = _make_store()
    redis2 = FakeRedis()

    def empty_handler(url: str, headers: dict[str, str]) -> httpx.Response:
        if url.endswith("/contents"):
            return _response(url, 200, json=[{"type": "file", "name": "README.md"}])
        if "/releases?" in url:
            return _response(url, 200, json=[])
        return _response(url, 404, json={"message": "Not Found"})

    use_async_client(monkeypatch, main_module, _fake_async_client(empty_handler))

    with (
        patch.object(store2, "redis", new=redis2, create=True),
        _make_client(store2) as client2,
    ):
        empty_resp = client2.get(f"/v1/plugins/{plugin2['id']}/changelog")
        assert empty_resp.status_code == 200
        assert empty_resp.json()["source"] == "none"
        cached_resp = client2.get(f"/v1/plugins/{plugin2['id']}/changelog")
        assert cached_resp.json()["cached"] is True
        assert main_module.CHANGELOG_EMPTY_CACHE_TTL_SECONDS in redis2.expirations.values()


def test_versions_merges_published_cdn_artifacts_and_github_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, plugin = _make_store(cdn_enabled=True)

    def handler(url: str, headers: dict[str, str]) -> httpx.Response:
        if "/releases?" in url:
            return _response(
                url,
                200,
                json=[
                    {
                        "tag_name": "v1.2.0",
                        "name": "v1.2.0",
                        "body": "Release 1.2.0 notes",
                        "prerelease": False,
                        "draft": False,
                        "published_at": "2026-12-05T12:00:00Z",
                        "html_url": "https://github.com/alice/astrbot_plugin_demo/releases/tag/v1.2.0",
                        "target_commitish": "b" * 40,
                    },
                    {
                        "tag_name": "v1.1.0-beta.1",
                        "name": "Beta 1.1.0",
                        "body": "Beta notes",
                        "prerelease": True,
                        "draft": False,
                        "published_at": "2026-11-20T08:00:00Z",
                        "html_url": "https://github.com/alice/astrbot_plugin_demo/releases/tag/v1.1.0-beta.1",
                        "target_commitish": "main",
                    },
                ],
            )
        return _response(url, 404)

    use_async_client(monkeypatch, main_module, _fake_async_client(handler))

    with (
        patch.object(store, "redis", new=FakeRedis(), create=True),
        _make_client(store, enable_artifacts=True) as client,
    ):
        repo = InMemoryArtifactRepository(store)
        _app(client).state.artifact_runtime.repository = repo
        _app(client).state.artifact_runtime.config = replace(
            _app(client).state.artifact_runtime.config, enabled=True
        )

        # Published artifact matching v1.2.0
        repo.artifacts["art-pub-120"] = {
            "id": "art-pub-120",
            "plugin_id": plugin["id"],
            "version": "1.2.0",
            "normalized_version": "1.2.0",
            "source_type": "github",
            "source_ref": "v1.2.0",
            "source_commit_sha": "b" * 40,
            "archive_sha256": "c" * 64,
            "size_bytes": 153600,
            "quarantine_key": "secret/quarantine.zip",
            "published_key": "published/120.zip",
            "review_status": "approved",
            "publication_status": "published",
            "risk_level": "low",
            "submitted_by": "owner-1",
            "published_at": "2026-12-05T12:05:00Z",
            "created_at": "2026-12-05T12:00:00Z",
        }
        # Pending/revoked artifacts MUST NOT appear in public versions response
        repo.artifacts["art-pending-130"] = {
            "id": "art-pending-130",
            "plugin_id": plugin["id"],
            "version": "1.3.0",
            "normalized_version": "1.3.0",
            "source_type": "upload",
            "archive_sha256": "d" * 64,
            "size_bytes": 200000,
            "quarantine_key": "secret/pending.zip",
            "review_status": "pending_review",
            "publication_status": "unpublished",
            "risk_level": "high",
            "created_at": "2026-12-06T00:00:00Z",
        }
        repo.artifacts["art-revoked-100"] = {
            "id": "art-revoked-100",
            "plugin_id": plugin["id"],
            "version": "1.0.0",
            "normalized_version": "1.0.0",
            "source_type": "upload",
            "archive_sha256": "e" * 64,
            "size_bytes": 100000,
            "review_status": "approved",
            "publication_status": "revoked",
            "created_at": "2026-10-01T00:00:00Z",
        }
        for stored_plugin in store.state["plugins"]:
            if stored_plugin["id"] == plugin["id"]:
                stored_plugin["current_artifact_id"] = "art-pub-120"
                break

        resp = client.get(f"/v1/plugins/{plugin['id']}/versions")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "private, no-store"
        data = resp.json()
        assert data["current"]["version"] == "1.2.0"
        assert data["current"]["cdn_enabled"] is True
        assert data["current"]["cdn_synced"] is True
        assert data["current"]["astrbot_version"] == ">=4.27.0"
        assert data["current"]["support_platforms"] == ["aiocqhttp", "telegram"]
        assert data["total"] == 2
        versions = [item["version"] for item in data["items"]]
        assert versions == ["1.2.0", "v1.1.0-beta.1"]

        merged = data["items"][0]
        assert merged["is_current"] is True
        assert merged["sources"] == ["cdn", "release"]
        assert merged["release_notes"] == "Release 1.2.0 notes"
        assert merged["cdn"]["artifact_id"] == "art-pub-120"
        assert merged["cdn"]["download_url"] == (
            f"https://market.example.org/packages/{plugin['id']}/art-pub-120"
        )
        assert "quarantine_key" not in merged["cdn"]
        assert "submitted_by" not in merged["cdn"]
        assert "risk_level" not in merged["cdn"]

        beta = data["items"][1]
        assert beta["is_current"] is False
        assert beta["prerelease"] is True
        assert beta["sources"] == ["release"]
        assert beta["cdn"] is None
        assert beta["commit_sha"] == ""


def test_versions_degrades_gracefully_when_upstream_releases_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, plugin = _make_store(cdn_enabled=False)

    def failing_handler(url: str, headers: dict[str, str]) -> httpx.Response:
        return _response(
            url,
            403,
            headers={"x-ratelimit-remaining": "0"},
            json={"message": "API rate limit exceeded"},
        )

    use_async_client(monkeypatch, main_module, _fake_async_client(failing_handler))

    with _make_client(store) as client:
        resp = client.get(f"/v1/plugins/{plugin['id']}/versions")
        assert resp.status_code == 200
        data = resp.json()
        assert data["items"] == []
        assert data["current"]["version"] == "1.2.0"
        assert data["releases_error"]


def test_third_party_git_adapters_fetch_changelog_and_releases() -> None:
    settings = load_settings(
        {
            "OAUTH_CREDENTIAL_KEY": "test-independent-oauth-master-key-32bytes",
            "GITLAB_LOGIN_ENABLED": "true",
            "GITLAB_CLIENT_ID": "gl-cid",
            "GITLAB_CLIENT_SECRET": "gl-secret",
            "GITEE_LOGIN_ENABLED": "true",
            "GITEE_CLIENT_ID": "ge-cid",
            "GITEE_CLIENT_SECRET": "ge-secret",
            "ATOMGIT_LOGIN_ENABLED": "true",
            "ATOMGIT_CLIENT_ID": "ag-cid",
            "ATOMGIT_CLIENT_SECRET": "ag-secret",
            "GITEA_LOGIN_ENABLED": "true",
            "GITEA_CLIENT_ID": "gt-cid",
            "GITEA_CLIENT_SECRET": "gt-secret",
        }
    )

    async def run_checks() -> None:
        # GitLab
        def gl_handler(request: httpx.Request) -> httpx.Response:
            raw_path = request.url.raw_path.decode("ascii", errors="ignore").split("?", 1)[0]
            if raw_path == "/api/v4/projects/alice%2Fastrbot_plugin_gl":
                return httpx.Response(200, json={"default_branch": "main"})
            if raw_path == "/api/v4/projects/alice%2Fastrbot_plugin_gl/repository/tree":
                return httpx.Response(200, json=[{"type": "blob", "name": "CHANGELOG.md"}])
            if raw_path.endswith("/repository/files/CHANGELOG.md/raw"):
                return httpx.Response(200, text="## v1.0.0\n- GitLab init")
            if raw_path == "/api/v4/projects/alice%2Fastrbot_plugin_gl/releases":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "tag_name": "v1.0.0",
                            "name": "Initial",
                            "description": "GitLab release notes",
                            "upcoming_release": False,
                            "released_at": "2026-12-01T00:00:00Z",
                            "_links": {
                                "self": "https://gitlab.com/alice/astrbot_plugin_gl/-/releases/v1.0.0"
                            },
                            "commit": {"id": "1" * 40},
                        }
                    ],
                )
            return httpx.Response(404)

        gl = GitLabAdapter(
            get_provider_oauth_config(settings, "gitlab"),
            transport=httpx.MockTransport(gl_handler),
        )
        gl_ref = parse_repository_ref("https://gitlab.com/alice/astrbot_plugin_gl")
        gl_doc = await gl.fetch_changelog_document(gl_ref)
        assert gl_doc is not None and "GitLab init" in gl_doc["content"]
        gl_releases = await gl.fetch_releases(gl_ref)
        assert len(gl_releases) == 1 and gl_releases[0]["provider"] == "gitlab"
        assert gl_releases[0]["commit_sha"] == "1" * 40

        # Gitee + AtomGit
        for provider, cls, origin, repo_url in (
            (
                "gitee",
                GiteeAdapter,
                "https://gitee.com",
                "https://gitee.com/alice/astrbot_plugin_v5",
            ),
            (
                "atomgit",
                AtomGitAdapter,
                "https://api.atomgit.com",
                "https://atomgit.com/alice/astrbot_plugin_v5",
            ),
        ):

            def v5_handler(request: httpx.Request) -> httpx.Response:
                path = request.url.path
                if path == "/api/v5/repos/alice/astrbot_plugin_v5":
                    return httpx.Response(200, json={"default_branch": "master"})
                if path == "/api/v5/repos/alice/astrbot_plugin_v5/contents":
                    return httpx.Response(200, json=[{"type": "file", "name": "Changelog.md"}])
                if path == "/api/v5/repos/alice/astrbot_plugin_v5/contents/Changelog.md":
                    return httpx.Response(
                        200,
                        json={
                            "content": base64.b64encode(b"## 0.9.0\n- V5 note").decode(),
                            "download_url": f"{origin}/alice/astrbot_plugin_v5/raw/master/Changelog.md",
                        },
                    )
                if path == "/api/v5/repos/alice/astrbot_plugin_v5/releases":
                    return httpx.Response(
                        200,
                        json=[
                            {
                                "tag_name": "v0.9.0",
                                "name": "v0.9.0",
                                "body": "V5 release body",
                                "prerelease": False,
                                "draft": False,
                                "created_at": "2026-11-11T00:00:00Z",
                            }
                        ],
                    )
                return httpx.Response(404)

            adapter = cls(
                get_provider_oauth_config(settings, provider),
                transport=httpx.MockTransport(v5_handler),
            )
            ref = parse_repository_ref(repo_url)
            doc = await adapter.fetch_changelog_document(ref)
            assert doc is not None and "V5 note" in doc["content"]
            releases = await adapter.fetch_releases(ref)
            assert len(releases) == 1 and releases[0]["provider"] == provider

        # Gitea
        def gt_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/api/v1/repos/alice/astrbot_plugin_gt":
                return httpx.Response(200, json={"default_branch": "main"})
            if path == "/api/v1/repos/alice/astrbot_plugin_gt/contents":
                return httpx.Response(200, json=[{"type": "file", "name": "CHANGELOG.md"}])
            if path == "/api/v1/repos/alice/astrbot_plugin_gt/raw/CHANGELOG.md":
                return httpx.Response(200, text="## v2.0.0\n- Gitea release")
            if path == "/api/v1/repos/alice/astrbot_plugin_gt/releases":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "tag_name": "v2.0.0",
                            "name": "v2.0.0",
                            "body": "Gitea release notes",
                            "prerelease": False,
                            "draft": False,
                            "published_at": "2026-12-02T00:00:00Z",
                            "html_url": "https://gitea.com/alice/astrbot_plugin_gt/releases/tag/v2.0.0",
                        }
                    ],
                )
            return httpx.Response(404)

        gt = GiteaAdapter(
            get_provider_oauth_config(settings, "gitea"),
            transport=httpx.MockTransport(gt_handler),
        )
        gt_ref = parse_repository_ref("https://gitea.com/alice/astrbot_plugin_gt")
        gt_doc = await gt.fetch_changelog_document(gt_ref)
        assert gt_doc is not None and "Gitea release" in gt_doc["content"]
        gt_releases = await gt.fetch_releases(gt_ref)
        assert len(gt_releases) == 1 and gt_releases[0]["provider"] == "gitea"

    asyncio.run(run_checks())


def test_openapi_exposes_changelog_and_versions_to_public() -> None:
    store, _ = _make_store()
    with _make_client(store) as client:
        schema = client.get("/openapi.json").json()
        paths = schema.get("paths", {})
        assert "/v1/plugins/{plugin_id}/changelog" in paths
        assert "/v1/plugins/{plugin_id}/changelog/refresh" in paths
        assert "/v1/plugins/{plugin_id}/versions" in paths
        assert "/v1/plugins/{plugin_id}/versions/refresh" in paths
