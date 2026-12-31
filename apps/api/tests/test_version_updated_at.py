from __future__ import annotations

import asyncio
import base64

import pytest
import httpx
from fastapi.testclient import TestClient

from app import main as main_module
from app.config import Settings, load_settings
from app.git_sources.base import ProviderOAuthConfig
from app.git_sources.gitea import GiteaAdapter
from app.git_sources.gitlab import GitLabAdapter
from app.git_sources.models import RepositoryRef
from app.git_sources.v5_providers import GiteeAdapter
from app.metadata_version_history import (
    FileAtCommitResult,
    FileAtCommitStatus,
    MetadataCommit,
    resolve_version_change_timestamp,
    should_resolve_version_timestamp,
)
from app.seo_render import SiteSeoContext, build_plugin_detail_page, build_sitemap_xml
from app.store import InMemoryMarketStore
from test_git_oauth_postgres import oauth_schema
from tests.github_access_helpers import install_github_access_double
from tests.support.http import use_async_client


def _make_settings() -> Settings:
    return load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "false",
            "GITHUB_METADATA_SYNC_ENABLED": "true",
            "PLUGIN_AUTO_APPROVE_ENABLED": "true",
            "WEB_URL": "https://plugins.eloina.cn",
            "SITE_NAME": "Astrhub Community",
            "SITE_DESCRIPTION": "Community plugin market",
        }
    )


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


@pytest.mark.unit
def test_resolve_version_change_timestamp_skips_non_version_edits() -> None:
    commits = [
        MetadataCommit(sha="a" * 40, committed_at="2026-09-01T12:00:00Z"),
        MetadataCommit(sha="b" * 40, committed_at="2026-08-15T16:43:02Z"),
        MetadataCommit(sha="c" * 40, committed_at="2026-07-01T08:00:00Z"),
    ]
    files = {
        "b" * 40: FileAtCommitResult(
            FileAtCommitStatus.FOUND, "name: demo\nversion: v1.1.0\ndesc: initial 1.1\n"
        ),
        "c" * 40: FileAtCommitResult(
            FileAtCommitStatus.FOUND, "name: demo\nversion: v1.0.0\ndesc: older\n"
        ),
    }

    async def fetch_file(sha: str) -> FileAtCommitResult:
        return files[sha]

    lookup = asyncio.run(resolve_version_change_timestamp("v1.1.0", commits, fetch_file))
    assert lookup.definitive is True
    assert lookup.timestamp == "2026-08-15T16:43:02Z"


@pytest.mark.unit
def test_resolve_version_change_timestamp_handles_single_commit_and_edges() -> None:
    fetched: list[str] = []

    async def fail_if_called(sha: str) -> FileAtCommitResult:
        fetched.append(sha)
        return FileAtCommitResult(FileAtCommitStatus.TRANSIENT_ERROR)

    single = asyncio.run(
        resolve_version_change_timestamp(
            "1.0.0",
            [MetadataCommit(sha="1" * 40, committed_at="2026-05-01T00:00:00Z")],
            fail_if_called,
        )
    )
    assert single.definitive is True
    assert single.timestamp == "2026-05-01T00:00:00Z"
    assert fetched == []

    empty = asyncio.run(resolve_version_change_timestamp("1.0.0", [], fail_if_called))
    assert empty.definitive is True
    assert empty.timestamp == ""

    commits = [
        MetadataCommit(sha="2" * 40, committed_at="2026-06-02T00:00:00Z"),
        MetadataCommit(sha="1" * 40, committed_at="2026-06-01T00:00:00Z"),
    ]
    transient = asyncio.run(resolve_version_change_timestamp("1.0.0", commits, fail_if_called))
    assert transient.definitive is False
    assert transient.timestamp == "2026-06-02T00:00:00Z"

    async def missing(_sha: str) -> FileAtCommitResult:
        return FileAtCommitResult(FileAtCommitStatus.NOT_FOUND)

    created = asyncio.run(resolve_version_change_timestamp("1.0.0", commits, missing))
    assert created.definitive is True
    assert created.timestamp == "2026-06-02T00:00:00Z"

    assert (
        should_resolve_version_timestamp(
            "1.0.0", previous_version="1.0.0", calibrated_version="1.0.0"
        )
        is False
    )
    assert (
        should_resolve_version_timestamp("1.0.0", previous_version="1.0.0", calibrated_version="")
        is True
    )
    assert (
        should_resolve_version_timestamp(
            "1.1.0", previous_version="1.0.0", calibrated_version="1.0.0"
        )
        is True
    )
    assert should_resolve_version_timestamp("", force=True) is False


@pytest.mark.unit
def test_github_submission_calibration_feed_stability_and_version_bump(monkeypatch) -> None:
    store = InMemoryMarketStore()
    app = main_module.create_app(_make_settings(), store)
    install_github_access_double(app)
    client = TestClient(app)
    client.get("/v1/auth/debug-login?login=alice")

    state = {
        "stars": 12,
        "version": "v1.1.0",
        "commits_status": 200,
        "commits_calls": 0,
        "commits": [
            {
                "sha": "a" * 40,
                "commit": {"committer": {"date": "2026-09-01T12:00:00Z"}},
            },
            {
                "sha": "b" * 40,
                "commit": {"committer": {"date": "2026-08-15T16:43:02Z"}},
            },
            {
                "sha": "c" * 40,
                "commit": {"committer": {"date": "2026-07-01T08:00:00Z"}},
            },
        ],
        "raw_files": {
            "a"
            * 40: "name: astrbot_plugin_demo\nauthor: Alice\nversion: v1.1.0\ndesc: updated desc\n",
            "b"
            * 40: "name: astrbot_plugin_demo\nauthor: Alice\nversion: v1.1.0\ndesc: bumped 1.1\n",
            "c" * 40: "name: astrbot_plugin_demo\nauthor: Alice\nversion: v1.0.0\ndesc: initial\n",
        },
    }

    class FakeResponse:
        def __init__(self, status_code: int, payload=None, text: str = "") -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = text
            self.headers: dict[str, str] = {}

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get(self, url: str, **kwargs) -> FakeResponse:
            if url == "https://api.github.com/repos/alice/astrbot_plugin_demo":
                return FakeResponse(
                    200,
                    {
                        "id": 9001,
                        "stargazers_count": state["stars"],
                        "updated_at": "2026-12-10T18:00:00Z",
                        "default_branch": "main",
                    },
                )
            if url.endswith("/contents/metadata.yaml"):
                yaml_text = (
                    "name: astrbot_plugin_demo\n"
                    "author: Alice\n"
                    f"version: {state['version']}\n"
                    "desc: Demo plugin\n"
                )
                return FakeResponse(200, {"content": _b64(yaml_text)})
            if url.endswith("/contents"):
                return FakeResponse(
                    200,
                    [
                        {"name": "metadata.yaml", "type": "file"},
                        {"name": "main.py", "type": "file"},
                    ],
                )
            if "/commits?" in url and "path=metadata.yaml" in url:
                state["commits_calls"] += 1
                if state["commits_status"] != 200:
                    return FakeResponse(state["commits_status"], {"message": "temporary error"})
                return FakeResponse(200, state["commits"])
            if url.startswith("https://raw.githubusercontent.com/alice/astrbot_plugin_demo/"):
                sha = url.split("/")[5]
                text = state["raw_files"].get(sha)
                if text is None:
                    return FakeResponse(404, text="not found")
                return FakeResponse(200, text=text)
            return FakeResponse(404, {})

    use_async_client(monkeypatch, main_module, FakeAsyncClient)

    submitted = client.post(
        "/v1/plugins/submissions",
        json={
            "cdn_enabled": False,
            "name": "astrbot_plugin_demo",
            "display_name": "Demo",
            "desc": "Demo plugin",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_demo",
            "category": "utility",
        },
    )
    assert submitted.status_code == 201
    plugin_id = submitted.json()["id"]
    assert submitted.json()["version_updated_at"] == "2026-08-15T16:43:02Z"
    assert state["commits_calls"] == 1

    feed = client.get("/plugins.json").json()
    assert feed["Alice/astrbot_plugin_demo"]["updated_at"] == "2026-08-15T16:43:02Z"
    assert feed["$meta"]["updated_at"] == "2026-08-15T16:43:02Z"

    # Public API must not expose the internal calibration marker.
    public_items = client.get("/v1/plugins").json()["items"]
    assert "version_updated_at_calibrated_version" not in public_items[0]

    # Subsequent sync with unchanged version must NOT query commits or overwrite feed updated_at.
    state["stars"] = 55
    refreshed = client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={})
    assert refreshed.status_code == 200
    assert refreshed.json()["stars"] == 55
    assert refreshed.json()["version_updated_at"] == "2026-08-15T16:43:02Z"
    assert state["commits_calls"] == 1

    feed_after_poll = client.get("/plugins.json").json()
    assert feed_after_poll["Alice/astrbot_plugin_demo"]["updated_at"] == "2026-08-15T16:43:02Z"
    assert feed_after_poll["$meta"]["updated_at"] == "2026-08-15T16:43:02Z"

    # When version bumps, commits history is queried once for the new version.
    state["version"] = "v1.2.0"
    state["commits"] = [
        {
            "sha": "d" * 40,
            "commit": {"committer": {"date": "2026-10-05T10:00:00Z"}},
        },
        *state["commits"],
    ]
    state["raw_files"]["d" * 40] = (
        "name: astrbot_plugin_demo\nauthor: Alice\nversion: v1.2.0\ndesc: release 1.2\n"
    )
    bumped = client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={})
    assert bumped.status_code == 200
    assert bumped.json()["version_updated_at"] == "2026-10-05T10:00:00Z"
    assert state["commits_calls"] == 2

    # Next poll after version bump stays cached without another commits request.
    steady = client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={})
    assert steady.status_code == 200
    assert steady.json()["version_updated_at"] == "2026-10-05T10:00:00Z"
    assert state["commits_calls"] == 2
    assert client.get("/plugins.json").json()["Alice/astrbot_plugin_demo"]["updated_at"] == (
        "2026-10-05T10:00:00Z"
    )


@pytest.mark.unit
def test_legacy_uncalibrated_plugin_backfills_once_and_retries_after_transient_error(
    monkeypatch,
) -> None:
    store = InMemoryMarketStore()
    app = main_module.create_app(_make_settings(), store)
    install_github_access_double(app)
    client = TestClient(app)
    client.get("/v1/auth/debug-login?login=alice")

    user = store.get_user_by_github_login("alice")
    assert user is not None
    legacy = store.submit_plugin(
        user,
        {
            "name": "astrbot_plugin_legacy",
            "display_name": "Legacy",
            "desc": "Legacy plugin",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_legacy",
            "version": "v1.1.0",
        },
    )
    store.update_plugin_status(legacy["id"], "listed", user["id"])
    for item in store.state["plugins"]:
        if item["id"] == legacy["id"]:
            item["version_updated_at"] = "2026-10-08T13:08:30Z"
            item.pop("version_updated_at_calibrated_version", None)

    state = {"commits_status": 503, "commits_calls": 0}

    class FakeResponse:
        def __init__(self, status_code: int, payload=None, text: str = "") -> None:
            self.status_code = status_code
            self._payload = payload
            self.text = text
            self.headers: dict[str, str] = {}

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get(self, url: str, **kwargs) -> FakeResponse:
            if url == "https://api.github.com/repos/alice/astrbot_plugin_legacy":
                return FakeResponse(
                    200, {"id": 9002, "stargazers_count": 9, "default_branch": "main"}
                )
            if url.endswith("/contents/metadata.yml"):
                yaml_text = (
                    "name: astrbot_plugin_legacy\nauthor: Alice\nversion: v1.1.0\ndesc: Legacy\n"
                )
                return FakeResponse(200, {"content": _b64(yaml_text)})
            if url.endswith("/contents/metadata.yaml"):
                return FakeResponse(404, {})
            if url.endswith("/contents"):
                return FakeResponse(200, [{"name": "metadata.yml", "type": "file"}])
            if "/commits?" in url and "path=metadata.yml" in url:
                state["commits_calls"] += 1
                if state["commits_status"] != 200:
                    return FakeResponse(state["commits_status"], {})
                return FakeResponse(
                    200,
                    [
                        {
                            "sha": "e" * 40,
                            "commit": {"committer": {"date": "2026-04-12T09:30:00Z"}},
                        },
                        {
                            "sha": "f" * 40,
                            "commit": {"committer": {"date": "2026-02-01T00:00:00Z"}},
                        },
                    ],
                )
            if (
                url
                == f"https://raw.githubusercontent.com/alice/astrbot_plugin_legacy/{'f' * 40}/metadata.yml"
            ):
                return FakeResponse(200, text="name: astrbot_plugin_legacy\nversion: v1.0.0\n")
            return FakeResponse(404, {})

    use_async_client(monkeypatch, main_module, FakeAsyncClient)

    # First sync hits transient 503 on commits: sync still succeeds and keeps existing timestamp.
    first = client.post(f"/v1/plugins/{legacy['id']}/refresh-github", json={})
    assert first.status_code == 200
    assert first.json()["stars"] == 9
    assert first.json()["version_updated_at"] == "2026-10-08T13:08:30Z"
    assert state["commits_calls"] == 1

    # Second sync succeeds and calibrates historical timestamp for metadata.yml.
    state["commits_status"] = 200
    second = client.post(f"/v1/plugins/{legacy['id']}/refresh-github", json={})
    assert second.status_code == 200
    assert second.json()["version_updated_at"] == "2026-04-12T09:30:00Z"
    assert state["commits_calls"] == 2

    # Third sync skips commit history completely.
    third = client.post(f"/v1/plugins/{legacy['id']}/refresh-github", json={})
    assert third.status_code == 200
    assert third.json()["version_updated_at"] == "2026-04-12T09:30:00Z"
    assert state["commits_calls"] == 2


@pytest.mark.unit
def test_third_party_adapters_resolve_metadata_version_updated_at() -> None:
    def gitlab_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/repository/commits"):
            assert request.url.params.get("path") == "metadata.yml"
            return httpx.Response(
                200,
                json=[
                    {"id": "a" * 40, "committed_date": "2026-09-05T10:00:00Z"},
                    {"id": "b" * 40, "committed_date": "2026-08-20T06:15:00Z"},
                    {"id": "c" * 40, "committed_date": "2026-07-10T01:00:00Z"},
                ],
            )
        if request.url.path.endswith("/repository/files/metadata.yml/raw"):
            ref = request.url.params.get("ref")
            if ref == "b" * 40:
                return httpx.Response(200, text="version: 2.0.0\n")
            return httpx.Response(200, text="version: 1.9.0\n")
        return httpx.Response(404)

    gitlab = GitLabAdapter(
        ProviderOAuthConfig(
            provider="gitlab",
            enabled=True,
            client_id="id",
            client_secret="secret",
            callback_url="https://market.example/cb",
            scope="read_user",
        ),
        transport=httpx.MockTransport(gitlab_handler),
    )
    gl_ref = RepositoryRef(
        provider="gitlab",
        instance_url="https://gitlab.com",
        owner="alice",
        repo_name="astrbot_plugin_gl",
        full_path="alice/astrbot_plugin_gl",
        repo_url="https://gitlab.com/alice/astrbot_plugin_gl",
        normalized_repo="https://gitlab.com/alice/astrbot_plugin_gl",
    )
    gl_lookup = asyncio.run(
        gitlab.resolve_metadata_version_updated_at(
            gl_ref, filename="metadata.yml", version="2.0.0", target_ref="main"
        )
    )
    assert gl_lookup.definitive is True
    assert gl_lookup.timestamp == "2026-08-20T06:15:00Z"

    def gitee_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commits"):
            return httpx.Response(
                200,
                json=[
                    {
                        "sha": "1" * 40,
                        "commit": {"committer": {"date": "2026-11-02T03:00:00+08:00"}},
                    },
                    {"sha": "2" * 40, "commit": {"committer": {"date": "2026-10-01T00:00:00Z"}}},
                ],
            )
        if request.url.path.endswith("/contents/metadata.yaml"):
            return httpx.Response(200, json={"content": _b64("version: 0.9.0\n")})
        return httpx.Response(404)

    gitee = GiteeAdapter(
        ProviderOAuthConfig(
            provider="gitee",
            enabled=True,
            client_id="id",
            client_secret="secret",
            callback_url="https://market.example/cb",
            scope="user_info",
        ),
        transport=httpx.MockTransport(gitee_handler),
    )
    ge_ref = RepositoryRef(
        provider="gitee",
        instance_url="https://gitee.com",
        owner="alice",
        repo_name="astrbot_plugin_ge",
        full_path="alice/astrbot_plugin_ge",
        repo_url="https://gitee.com/alice/astrbot_plugin_ge",
        normalized_repo="https://gitee.com/alice/astrbot_plugin_ge",
    )
    ge_lookup = asyncio.run(
        gitee.resolve_metadata_version_updated_at(
            ge_ref, filename="metadata.yaml", version="1.0.0", target_ref="master"
        )
    )
    assert ge_lookup.definitive is True
    assert ge_lookup.timestamp == "2026-11-01T19:00:00Z"

    def gitea_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/commits"):
            return httpx.Response(
                200,
                json=[{"sha": "9" * 40, "created": "2026-06-15T14:20:00Z"}],
            )
        return httpx.Response(404)

    gitea = GiteaAdapter(
        ProviderOAuthConfig(
            provider="gitea",
            enabled=True,
            client_id="id",
            client_secret="secret",
            callback_url="https://market.example/cb",
            scope="read:user",
        ),
        transport=httpx.MockTransport(gitea_handler),
    )
    gt_ref = RepositoryRef(
        provider="gitea",
        instance_url="https://gitea.com",
        owner="alice",
        repo_name="astrbot_plugin_gt",
        full_path="alice/astrbot_plugin_gt",
        repo_url="https://gitea.com/alice/astrbot_plugin_gt",
        normalized_repo="https://gitea.com/alice/astrbot_plugin_gt",
    )
    gt_lookup = asyncio.run(
        gitea.resolve_metadata_version_updated_at(
            gt_ref, filename="metadata.yaml", version="1.0.0", target_ref="main"
        )
    )
    assert gt_lookup.definitive is True
    assert gt_lookup.timestamp == "2026-06-15T14:20:00Z"


@pytest.mark.unit
def test_seo_render_prefers_version_updated_at_over_row_updated_at() -> None:
    ctx = SiteSeoContext(
        origin="https://plugins.eloina.cn",
        brand_name="Astrhub",
        site_subtitle="AstrBot 插件市场",
        site_description="AstrBot community plugin market",
        default_og_image="https://plugins.eloina.cn/og-cover.png",
    )
    plugin = {
        "id": "p-seo",
        "name": "astrbot_plugin_seo_time",
        "display_name": "SEO Time",
        "desc": "Checks version_updated_at",
        "author": "Alice",
        "owner_username": "Alice",
        "repo": "https://github.com/alice/astrbot_plugin_seo_time",
        "status": "listed",
        "version": "1.2.0",
        "created_at": "2026-01-01T00:00:00Z",
        "version_updated_at": "2026-08-15T16:43:02Z",
        "updated_at": "2026-12-10T18:30:00Z",
    }
    page = build_plugin_detail_page(ctx, plugin)
    assert page.json_ld is not None
    assert page.json_ld["dateModified"] == "2026-08-15T16:43:02Z"

    sitemap = build_sitemap_xml(ctx.origin, [plugin])
    assert "<lastmod>2026-08-15T16:43:02Z</lastmod>" in sitemap
    assert "2026-12-10T18:30:00Z" not in sitemap


@pytest.mark.integration
def test_postgres_store_persists_and_calibrates_version_updated_at() -> None:
    async def scenario() -> None:
        async with oauth_schema() as (store, _db):
            owner = await store.get_user_by_id("owner-1")
            assert owner is not None

            submitted = await store.submit_plugin(
                owner,
                {
                    "name": "astrbot_plugin_pg_time",
                    "display_name": "PG Time",
                    "desc": "Postgres version_updated_at test",
                    "author": "Owner",
                    "repo": "https://github.com/owner/astrbot_plugin_pg_time",
                    "version": "1.0.0",
                    "version_updated_at": "2026-06-10T08:00:00Z",
                    "version_updated_at_calibrated_version": "1.0.0",
                },
            )
            assert submitted["version_updated_at"].startswith("2026-06-10T08:00:00")
            assert submitted["version_updated_at_calibrated_version"] == "1.0.0"

            # Background metadata poll without version change keeps version_updated_at intact.
            polled = await store.update_plugin_metadata(
                submitted["id"],
                {"stars": 25, "repo_version": "1.0.0"},
            )
            assert polled is not None
            assert polled["stars"] == 25
            assert polled["version_updated_at"] == submitted["version_updated_at"]

            # Calibrated version bump writes the explicit commit timestamp.
            bumped = await store.update_plugin_metadata(
                submitted["id"],
                {
                    "repo_version": "1.1.0",
                    "version_updated_at": "2026-08-15T16:43:02Z",
                    "version_updated_at_calibrated_version": "1.1.0",
                },
            )
            assert bumped is not None
            assert bumped["version_updated_at"].startswith("2026-08-15T16:43:02")
            assert bumped["version_updated_at_calibrated_version"] == "1.1.0"

            # Changing repo clears calibration so the next sync re-calibrates from the new repo.
            moved = await store.update_plugin_metadata(
                submitted["id"],
                {"repo": "https://github.com/owner/astrbot_plugin_pg_time_v2"},
            )
            assert moved is not None
            assert moved["version_updated_at_calibrated_version"] == ""

            # register_plugin also honors explicit version_updated_at.
            registered = await store.register_plugin(
                owner,
                {
                    "name": "astrbot_plugin_pg_reg",
                    "display_name": "PG Reg",
                    "desc": "Postgres register test",
                    "author": "Owner",
                    "repo": "https://github.com/owner/astrbot_plugin_pg_reg",
                    "version": "2.0.0",
                    "version_updated_at": "2026-05-01T12:30:00Z",
                    "version_updated_at_calibrated_version": "2.0.0",
                },
            )
            assert registered["version_updated_at"].startswith("2026-05-01T12:30:00")
            assert registered["version_updated_at_calibrated_version"] == "2.0.0"

    asyncio.run(scenario())
