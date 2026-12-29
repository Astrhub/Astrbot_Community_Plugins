from __future__ import annotations

import importlib.util
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
SYNC_SCRIPT_PATH = REPO_ROOT / "scripts" / "sync_cnb.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "sync-cnb.yml"


def _load_sync_module() -> Any:
    spec = importlib.util.spec_from_file_location("sync_cnb", SYNC_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sync_cnb = _load_sync_module()


class FakeGitHubClient:
    def __init__(
        self,
        *,
        repo: dict[str, Any] | None = None,
        releases: list[dict[str, Any]] | None = None,
        latest_tag: str | None = None,
        asset_contents: dict[int, bytes] | None = None,
    ) -> None:
        self.repo = repo or {}
        self.releases = releases or []
        self.latest_tag = latest_tag
        self.asset_contents = asset_contents or {}
        self.downloaded_assets: list[int | str] = []

    def get_repo(self, repo: str) -> dict[str, Any]:
        return dict(self.repo)

    def get_latest_release_tag(self, repo: str) -> str | None:
        return self.latest_tag

    def list_published_releases(self, repo: str) -> list[dict[str, Any]]:
        return [item for item in self.releases if not item.get("draft")]

    def download_asset(self, repo: str, asset_id: int | str, destination: Path) -> int:
        self.downloaded_assets.append(asset_id)
        data = self.asset_contents[int(asset_id)]
        destination.write_bytes(data)
        return len(data)


class FakeCnbClient:
    def __init__(
        self,
        *,
        repo: dict[str, Any] | None = None,
        releases: list[dict[str, Any]] | None = None,
    ) -> None:
        self.repo = repo or {}
        self.releases = releases or []
        self.repo_patches: list[dict[str, Any]] = []
        self.created_releases: list[dict[str, Any]] = []
        self.updated_releases: list[tuple[str, dict[str, Any]]] = []
        self.deleted_releases: list[str] = []
        self.uploaded_assets: list[tuple[str, str, bytes]] = []
        self.confirmed_urls: list[str] = []
        self.deleted_assets: list[tuple[str, str]] = []
        self._next_id = 100

    def get_repo(self, repo: str) -> dict[str, Any]:
        return dict(self.repo)

    def update_repo(self, repo: str, patch: dict[str, Any]) -> None:
        self.repo_patches.append(patch)

    def list_releases(self, repo: str) -> list[dict[str, Any]]:
        return list(self.releases)

    def create_release(self, repo: str, payload: dict[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        self.created_releases.append(payload)
        return {"id": f"rel-{self._next_id}", "tag_name": payload["tag_name"]}

    def update_release(self, repo: str, release_id: str, payload: dict[str, Any]) -> None:
        self.updated_releases.append((release_id, payload))

    def delete_release(self, repo: str, release_id: str) -> None:
        self.deleted_releases.append(release_id)

    def request_asset_upload_url(
        self,
        repo: str,
        release_id: str,
        asset_name: str,
        size: int,
    ) -> tuple[str, str]:
        return (
            f"https://storage.example.test/{release_id}/{asset_name}",
            f"https://api.cnb.cool/{repo}/-/releases/{release_id}/asset-upload-confirmation/tok/{asset_name}",
        )

    def upload_asset_file(self, upload_url: str, file_path: Path, size: int) -> None:
        parts = upload_url.rsplit("/", 2)
        payload = file_path.read_bytes()
        assert len(payload) == size
        self.uploaded_assets.append((parts[1], parts[2], payload))

    def confirm_asset_upload(self, verify_url: str) -> None:
        self.confirmed_urls.append(sync_cnb.sanitize_cnb_verify_url(verify_url))

    def delete_release_asset(self, repo: str, release_id: str, asset_id: str) -> None:
        self.deleted_assets.append((release_id, asset_id))


def test_validate_repo_slug_accepts_valid_and_rejects_traversal() -> None:
    assert (
        sync_cnb.validate_repo_slug("Astrhub/Astrbot_Community_Plugins", "repo")
        == "Astrhub/Astrbot_Community_Plugins"
    )
    assert sync_cnb.validate_repo_slug("org/sub/repo.git", "repo") == "org/sub/repo.git"

    for invalid in ("", "single", "org/../repo", "org/repo?x=1", "https://github.com/a/b"):
        with pytest.raises(sync_cnb.SyncError):
            sync_cnb.validate_repo_slug(invalid, "repo")


def test_build_repo_patch_detects_changes_and_handles_csv_topics() -> None:
    gh_repo = {
        "description": "社区市场源码",
        "homepage": "https://astrhub.org",
        "topics": ["astrbot-plugin", "astrbot-plugin-market"],
        "license": {"spdx_id": "AGPL-3.0"},
    }
    cnb_repo = {
        "description": "社区市场源码",
        "site": "",
        "topics": "",
        "license": "AGPL-3.0",
    }

    patch = sync_cnb.build_repo_patch(gh_repo, cnb_repo)
    assert patch == {
        "description": "社区市场源码",
        "site": "https://astrhub.org",
        "topics": ["astrbot-plugin", "astrbot-plugin-market"],
        "license": "AGPL-3.0",
    }

    synced_cnb_repo = {
        "description": "社区市场源码",
        "site": "https://astrhub.org",
        "topics": "astrbot-plugin-market, astrbot-plugin",
        "license": "AGPL-3.0",
    }
    assert sync_cnb.build_repo_patch(gh_repo, synced_cnb_repo) is None

    noassertion_gh_repo = {**gh_repo, "license": {"spdx_id": "NOASSERTION"}}
    patch_without_license = sync_cnb.build_repo_patch(noassertion_gh_repo, cnb_repo)
    assert patch_without_license is not None
    assert "license" not in patch_without_license


def test_sanitize_cnb_verify_url_pins_api_host_and_permanent_ttl() -> None:
    relative = "/Astrhub/Astrbot_Community_Plugins/-/releases/1/asset-upload-confirmation/t1/a.zip"
    assert (
        sync_cnb.sanitize_cnb_verify_url(relative)
        == "https://api.cnb.cool/Astrhub/Astrbot_Community_Plugins/-/releases/1/asset-upload-confirmation/t1/a.zip?ttl=0"
    )

    absolute_with_ttl = (
        "https://api.cnb.cool/Astrhub/Astrbot_Community_Plugins/-/releases/1/"
        "asset-upload-confirmation/t1/a.zip?ttl=30"
    )
    assert sync_cnb.sanitize_cnb_verify_url(absolute_with_ttl) == absolute_with_ttl

    for bad_url in (
        "http://api.cnb.cool/a/b",
        "https://evil.example/a/b",
        "https://api.cnb.cool/a/../b",
    ):
        with pytest.raises(sync_cnb.SyncError):
            sync_cnb.sanitize_cnb_verify_url(bad_url)


def test_sync_repo_metadata_respects_dry_run() -> None:
    gh = FakeGitHubClient(
        repo={
            "description": "新描述",
            "homepage": "https://astrhub.org",
            "topics": ["astrbot"],
            "license": {"spdx_id": "AGPL-3.0"},
        }
    )
    cnb = FakeCnbClient(repo={"description": "旧描述", "site": "", "topics": "", "license": ""})

    assert (
        sync_cnb.sync_repo_metadata(
            gh,
            cnb,
            "Astrhub/Astrbot_Community_Plugins",
            "Astrhub/Astrbot_Community_Plugins",
            dry_run=True,
        )
        is True
    )
    assert cnb.repo_patches == []

    assert (
        sync_cnb.sync_repo_metadata(
            gh,
            cnb,
            "Astrhub/Astrbot_Community_Plugins",
            "Astrhub/Astrbot_Community_Plugins",
            dry_run=False,
        )
        is True
    )
    assert len(cnb.repo_patches) == 1
    assert cnb.repo_patches[0]["site"] == "https://astrhub.org"


def test_sync_releases_creates_updates_prunes_and_syncs_assets() -> None:
    gh = FakeGitHubClient(
        latest_tag="v2.0.0",
        releases=[
            {
                "tag_name": "v2.0.0",
                "name": "v2.0.0",
                "body": "new release",
                "draft": False,
                "prerelease": False,
                "target_commitish": "main",
                "assets": [
                    {
                        "id": 201,
                        "name": "app.tar.gz",
                        "size": 7,
                        "updated_at": "2026-12-12T10:00:00Z",
                    }
                ],
            },
            {
                "tag_name": "v1.0.0",
                "name": "v1.0.0 updated",
                "body": "updated notes",
                "draft": False,
                "prerelease": False,
                "target_commitish": "main",
                "assets": [
                    {
                        "id": 101,
                        "name": "unchanged.txt",
                        "size": 4,
                        "updated_at": "2026-12-01T00:00:00Z",
                    },
                    {
                        "id": 102,
                        "name": "changed.txt",
                        "size": 9,
                        "updated_at": "2026-12-10T00:00:00Z",
                    },
                ],
            },
            {
                "tag_name": "v3.0.0-draft",
                "name": "draft",
                "body": "ignored",
                "draft": True,
                "prerelease": False,
                "assets": [],
            },
        ],
        asset_contents={
            102: b"new-bytes",
            201: b"tarball",
        },
    )
    cnb = FakeCnbClient(
        releases=[
            {
                "id": "rel-1",
                "tag_name": "v1.0.0",
                "name": "v1.0.0",
                "body": "old notes",
                "draft": False,
                "prerelease": False,
                "is_latest": True,
                "assets": [
                    {
                        "id": "asset-keep",
                        "name": "unchanged.txt",
                        "size": 4,
                        "updated_at": "2026-12-02T00:00:00Z",
                    },
                    {
                        "id": "asset-old",
                        "name": "changed.txt",
                        "size": 3,
                        "updated_at": "2026-12-02T00:00:00Z",
                    },
                    {
                        "id": "asset-stale",
                        "name": "removed.txt",
                        "size": 10,
                        "updated_at": "2026-12-02T00:00:00Z",
                    },
                ],
            },
            {
                "id": "rel-stale",
                "tag_name": "v0.9.0",
                "name": "v0.9.0",
                "body": "",
                "draft": False,
                "prerelease": False,
                "is_latest": False,
                "assets": [],
            },
        ]
    )

    stats = sync_cnb.sync_releases(
        gh,
        cnb,
        "Astrhub/Astrbot_Community_Plugins",
        "Astrhub/Astrbot_Community_Plugins",
    )

    assert stats == {
        "created": 1,
        "updated": 1,
        "deleted": 1,
        "assets_uploaded": 2,
        "assets_deleted": 1,
    }
    assert [rel["tag_name"] for rel in cnb.created_releases] == ["v2.0.0"]
    assert cnb.created_releases[0]["make_latest"] == "true"
    assert cnb.updated_releases == [
        (
            "rel-1",
            {
                "name": "v1.0.0 updated",
                "body": "updated notes",
                "draft": False,
                "prerelease": False,
                "make_latest": "false",
            },
        )
    ]
    assert cnb.deleted_releases == ["rel-stale"]
    assert gh.downloaded_assets == [102, 201]
    assert cnb.uploaded_assets == [
        ("rel-1", "changed.txt", b"new-bytes"),
        ("rel-101", "app.tar.gz", b"tarball"),
    ]
    assert cnb.deleted_assets == [("rel-1", "asset-stale")]
    assert all(url.endswith("?ttl=0") for url in cnb.confirmed_urls)


def test_redirect_handler_strips_authorization_cross_host_and_blocks_http() -> None:
    handler = sync_cnb._SafeAssetRedirectHandler()
    req = urllib.request.Request(
        "https://api.github.com/repos/Astrhub/Astrbot_Community_Plugins/releases/assets/1",
        headers={"Authorization": "Bearer secret-token"},
    )

    cross_host = handler.redirect_request(
        req,
        None,
        302,
        "Found",
        {},
        "https://objects.githubusercontent.com/file.bin",
    )
    assert cross_host is not None
    assert not cross_host.has_header("Authorization")

    same_host = handler.redirect_request(
        req,
        None,
        302,
        "Found",
        {},
        "https://api.github.com/other",
    )
    assert same_host is not None
    assert same_host.get_header("Authorization") == "Bearer secret-token"

    with pytest.raises(sync_cnb.SyncError):
        handler.redirect_request(
            req,
            None,
            302,
            "Found",
            {},
            "http://objects.githubusercontent.com/file.bin",
        )


def test_sync_cnb_workflow_uses_minimal_permissions_and_pinned_main_checkout() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    triggers = workflow.get("on") or workflow.get(True)
    assert isinstance(triggers, dict)
    assert {"push", "delete", "release", "schedule", "workflow_dispatch"} <= set(triggers)
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] is False

    sync_job = workflow["jobs"]["sync"]
    assert sync_job["if"] == "github.repository == 'Astrhub/Astrbot_Community_Plugins'"
    checkout_step = sync_job["steps"][0]
    assert (
        checkout_step["with"]["ref"] == "${{ github.event_name == 'push' && github.sha || 'main' }}"
    )

    for step in sync_job["steps"]:
        run_script = step.get("run") or ""
        assert "${{" not in run_script
