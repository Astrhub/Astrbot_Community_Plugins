from __future__ import annotations

import asyncio
import hashlib
import json
import io
import zipfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypeVar

from fastapi.testclient import TestClient
import pytest


from app.artifacts.external_review import build_external_review_request_record
from app.artifacts.quarantine_cleanup import cleanup_failed_quarantine_object
from app.artifacts.repository import PgArtifactRepository, _published_plugin_patch
from app.artifacts.external_review_contract import ReviewRequest
from app.config import load_settings
from app.main import create_app
from app.store import (
    InMemoryMarketStore,
    LocalFileMarketStore,
    ZipSubmissionConflict,
    ZipSubmissionReservation,
)
from test_artifact_orchestration import _external_settings
from test_artifact_pipeline import plugin_zip
from app.artifacts.models import ReviewStatus
from app.artifacts.jobs import ZIP_LOGO_MAX_BYTES, _extract_zip_assets
from app.artifacts.storage import ArtifactStorageError, LocalArtifactStorage, build_quarantine_key
from tests.github_access_helpers import install_github_access_double

pytestmark = pytest.mark.unit


def _app(tmp_path, *, local=False, limit=5):
    settings = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "DATABASE_URL": "postgresql://example.invalid/market",
            "REDIS_URL": "redis://example.invalid/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "ZIP_MAX_PENDING_PLUGINS_PER_USER": str(limit),
            "ZIP_SUBMISSION_RPM": "20",
            "WEB_URL": "https://market.example.test",
        }
    )
    store = LocalFileMarketStore(tmp_path / "market.json") if local else InMemoryMarketStore()
    app = create_app(settings=settings, store=store)
    install_github_access_double(app)
    return app, store


def _verified_user(store: InMemoryMarketStore, client: TestClient) -> dict:
    headers = {"x-dev-github-login": "alice"}
    assert client.get("/v1/permissions", headers=headers).status_code == 200
    user = store.get_user_by_github_login("alice")
    assert user is not None
    updated = store.update_user_profile(
        user["id"],
        {"email": "alice@example.test", "email_verified_at": datetime.now(UTC).isoformat()},
    )
    assert updated is not None
    return headers


T = TypeVar("T")


def _require_present(value: T | None) -> T:
    assert value is not None
    return value


def _require_zip_reservation(value: object) -> ZipSubmissionReservation:
    assert isinstance(value, ZipSubmissionReservation)
    return value


def _local_data_path(store: InMemoryMarketStore) -> Path:
    assert isinstance(store, LocalFileMarketStore)
    return store.data_path


def _assert_no_cdn_subscriptions(store: InMemoryMarketStore) -> None:
    assert not getattr(store, "_cdn_subscriptions", {})


def test_zip_submission_creates_hosted_plugin_and_upload_artifact(tmp_path) -> None:
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        response = client.post(
            "/v1/plugins/zip/submissions",
            headers=headers,
            files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
        )

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["plugin"]["hosting_mode"] == "zip"
    assert body["plugin"]["repo"] == ""
    assert body["plugin"]["repo_provider"] == "zip"
    assert body["plugin"]["cdn_enabled"] is True
    assert body["plugin"]["cdn_whitelist"] is False
    assert body["artifact"]["source_type"] == "upload"
    assert body["artifact"]["source_repo"] == ""
    upload_schema = app.openapi()["paths"]["/v1/plugins/{plugin_id}/artifacts/upload"]["post"]
    multipart = upload_schema["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert multipart["required"] == ["file"]
    assert {"supersedes_artifact_id", "mode", "target_artifact_id", "idempotency_key"} <= set(
        multipart["properties"]
    )
    _assert_no_cdn_subscriptions(store)


def test_zip_precheck_failure_creates_no_plugin_or_cdn_subscription(tmp_path) -> None:
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        response = client.post(
            "/v1/plugins/zip/submissions",
            headers=headers,
            files={"file": ("bad.zip", b"not a zip", "application/zip")},
        )

    assert response.status_code == 400
    detail = response.json()
    assert detail["code"] == "invalid_zip"
    assert detail["issues"]
    assert store.list_plugins() == []
    _assert_no_cdn_subscriptions(store)


def test_zip_precheck_rejects_author_longer_than_database_contract(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        response = _submit(client, headers, _zip_assets("1.0.0", author="A" * 121))
        assert response.status_code == 400
        assert response.json()["code"] == "metadata_author_too_large"


def test_zip_submission_permission_projection_and_developer_upgrade(tmp_path) -> None:
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = {"x-dev-github-login": "alice"}
        permissions = client.get("/v1/permissions", headers=headers)
        assert permissions.status_code == 200
        assert permissions.json()["can_submit_zip_plugin"] is True

        user = store.get_user_by_github_login("alice")
        assert user is not None
        store.update_user_profile(
            user["id"],
            {"email_verified_at": datetime.now(UTC).isoformat()},
        )
        permissions = client.get("/v1/permissions", headers=headers)
        assert permissions.json()["can_submit_zip_plugin"] is True
        response = client.post(
            "/v1/plugins/zip/submissions",
            headers=headers,
            files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
        )
        assert response.status_code == 202
        user_after = store.get_user_by_github_login("alice")
        assert user_after is not None
        assert client.get("/v1/permissions", headers=headers).json()["account_tier"] == "developer"
        assert store.has_active_plugins(user_after["id"])


def test_zip_rejects_git_only_operations_and_cdn_changes(tmp_path) -> None:
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        submitted = client.post(
            "/v1/plugins/zip/submissions",
            headers=headers,
            files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
        )
        assert submitted.status_code == 202
        plugin_id = submitted.json()["plugin"]["id"]

        disabled = client.patch(
            f"/v1/plugins/{plugin_id}/cdn",
            headers=headers,
            json={"enabled": False},
        )
        assert disabled.status_code == 409
        assert disabled.json()["code"] == "zip_plugin_cdn_required"

        whitelist = client.patch(
            f"/v1/plugins/{plugin_id}/cdn",
            headers=headers,
            json={"enabled": True, "whitelist": True},
        )
        assert whitelist.status_code == 400
        assert whitelist.json()["code"] == "zip_plugin_whitelist_unsupported"

        github_artifact = client.post(
            f"/v1/plugins/{plugin_id}/artifacts/github",
            headers=headers,
            json={"source_ref": "main"},
        )
        assert github_artifact.status_code == 400
        assert github_artifact.json()["code"] == "zip_plugin_git_unsupported"

        refresh = client.post(f"/v1/plugins/{plugin_id}/refresh-github", headers=headers)
        assert refresh.status_code == 400
        assert refresh.json()["code"] == "zip_plugin_git_unsupported"

        readme_refresh = client.post(f"/v1/plugins/{plugin_id}/readme/refresh")
        assert readme_refresh.status_code == 400
        assert readme_refresh.json()["code"] == "zip_plugin_git_unsupported"

        repo_patch = client.patch(
            f"/v1/plugins/{plugin_id}",
            headers=headers,
            json={"repo": "https://github.com/alice/other"},
        )
        assert repo_patch.status_code == 400
        assert repo_patch.json()["code"] == "zip_plugin_git_unsupported"


def test_external_review_zip_metadata_uses_empty_repo_and_upload_origin() -> None:
    policy = {
        "schema_version": "1",
        "required_stages": ["archive_verify", "static"],
        "runtime_targets": [],
        "limits": {"cpu": 1, "memory_mb": 768, "pids": 128, "timeout_seconds": 120},
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False},
        "dependency": {"enabled": False},
        "routing": {"auto_approve": False, "manual_review_at": "low"},
    }
    row = build_external_review_request_record(
        artifact={
            "id": "artifact_zip",
            "plugin_id": "plugin_zip",
            "version": "1.0.0",
            "normalized_version": "1.0.0",
            "archive_sha256": "a" * 64,
            "tree_sha256": "b" * 64,
            "size_bytes": 10,
            "quarantine_key": "artifacts/artifact_zip/source.zip",
            "source_type": "upload",
            "source_repo": "",
            "hosting_mode": "zip",
        },
        plugin={"name": "astrbot_plugin_demo", "hosting_mode": "zip", "repo": ""},
        precheck_run={
            "raw_result": {
                "metadata": {
                    "name": "astrbot_plugin_demo",
                    "repo": "https://evil.example/repo",
                }
            }
        },
        policy_row={"id": "policy_zip", "policy": policy},
        base_artifact=None,
        settings=_external_settings(),
        now=datetime(2026, 12, 26, tzinfo=UTC),
    )
    request = ReviewRequest.model_validate_json(row["request_body"])
    assert request.origin_kind == "upload"
    assert request.metadata.repo == ""


def test_external_review_git_hosted_manual_upload_is_upload_origin() -> None:
    policy = {
        "schema_version": "1",
        "required_stages": ["archive_verify", "static"],
        "runtime_targets": [],
        "limits": {"cpu": 1, "memory_mb": 768, "pids": 128, "timeout_seconds": 120},
        "network_profiles": {"install": "pypi-only-v1", "smoke": "none"},
        "llm": {"enabled": False},
        "malware": {"clamav": False},
        "dependency": {"enabled": False},
        "routing": {"auto_approve": False, "manual_review_at": "low"},
    }
    row = build_external_review_request_record(
        artifact={
            "id": "artifact_git_upload",
            "plugin_id": "plugin_git",
            "version": "1.0.0",
            "normalized_version": "1.0.0",
            "archive_sha256": "a" * 64,
            "tree_sha256": "b" * 64,
            "size_bytes": 10,
            "quarantine_key": "artifacts/artifact_git_upload/source.zip",
            "source_type": "upload",
            "source_repo": "https://github.com/alice/demo",
            "hosting_mode": "git",
        },
        plugin={
            "name": "astrbot_plugin_demo",
            "hosting_mode": "git",
            "repo": "https://github.com/alice/demo",
        },
        precheck_run={"raw_result": {"metadata": {"name": "astrbot_plugin_demo"}}},
        policy_row={"id": "policy_git", "policy": policy},
        base_artifact=None,
        settings=_external_settings(),
        now=datetime(2026, 12, 26, tzinfo=UTC),
    )
    request = ReviewRequest.model_validate_json(row["request_body"])
    assert request.origin_kind == "upload"


def test_quarantine_cleanup_deletes_while_advisory_lock_is_held(tmp_path, monkeypatch):
    events: list[str] = []

    class Connection:
        async def __aenter__(self):
            events.append("db-enter")
            return self

        async def __aexit__(self, *_):
            events.append("db-exit")

        def transaction(self):
            return self

        async def execute(self, query, *_args):
            if "pg_advisory_xact_lock" in query:
                events.append("lock")
            else:
                events.append("query")

        async def fetchval(self, query, *_args):
            if "to_regclass" in query or query.strip().startswith(
                "SELECT to_regclass('external_review_requests')"
            ):
                return True
            return False

    class Pool:
        def acquire(self):
            return Connection()

    class Store:
        def _pool(self):
            return Pool()

    storage = LocalArtifactStorage(tmp_path, "https://cdn.example.test")
    original_delete = storage.delete_quarantine

    async def delete_quarantine(key: str) -> None:
        assert "lock" in events and "db-exit" not in events
        events.append("delete")
        await original_delete(key)

    monkeypatch.setattr(storage, "delete_quarantine", delete_quarantine)

    async def run():
        repository = PgArtifactRepository(Store())
        assert await cleanup_failed_quarantine_object(
            repository=repository,
            storage=storage,
            quarantine_key="artifacts/orphan/source.zip",
        )

    asyncio.run(run())
    assert events.index("lock") < events.index("delete") < events.index("db-exit")


def _zip_assets(
    version: str,
    *,
    include_assets: bool = True,
    author="Alice",
    name="astrbot_plugin_demo",
    repo="",
    category: str | None = None,
    tags: str = "zip",
) -> bytes:
    output = io.BytesIO()
    metadata = "\n".join(
        [
            f"name: {name}",
            "display_name: ZIP Demo",
            "desc: ZIP publication",
            f"version: {version}",
            f"author: '{author}'",
            f"repo: '{repo}'",
            *(
                [
                    f"tags: [{tags}]",
                    "astrbot_version: '4.30.0'",
                    "social_link: https://alice.example.test",
                    "short_desc: ZIP short",
                    *([f"category: {category}"] if category else []),
                    "contributors: [{name: Bob}]",
                    "links: {homepage: https://example.test}",
                    "support_platforms: [aiocqhttp]",
                ]
                if include_assets
                else []
            ),
            "",
        ]
    )
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("metadata.yaml", metadata)
        archive.writestr("main.py", "print('safe')\n")
        if include_assets:
            archive.writestr(".astrbot-plugin/i18n/zh-CN.json", '{"metadata":{"desc":"中文说明"}}')
            archive.writestr(".astrbot-plugin/i18n/bad.locale.json", '{"desc":"ignore"}')
            archive.writestr("ReadMe.Md", "# ZIP release\n")
            archive.writestr("logo.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 12)
    return output.getvalue()


def _zip_assets_with_dot_paths() -> bytes:
    source = io.BytesIO(_zip_assets("1.0.0"))
    output = io.BytesIO()
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(output, "w") as rewritten:
        for member in original.infolist():
            rewritten.writestr(f"./{member.filename}", original.read(member))
    return output.getvalue()


def _zip_with_logo(raw: bytes) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("main.py", "print('safe')\n")
        archive.writestr("metadata.yaml", "name: astrbot_plugin_demo\n")
        archive.writestr("logo.png", raw)
    return output.getvalue()


def test_zip_logo_extraction_rejects_svg_and_bounded_oversize(tmp_path) -> None:
    svg_path = tmp_path / "svg.zip"
    svg_path.write_bytes(_zip_with_logo(b"<svg></svg>"))
    with pytest.raises(ArtifactStorageError, match="受支持的安全图片"):
        _extract_zip_assets(svg_path)

    oversized_path = tmp_path / "oversized.zip"
    oversized_path.write_bytes(
        _zip_with_logo(b"\x89PNG\r\n\x1a\n" + b"x" * (ZIP_LOGO_MAX_BYTES + 1))
    )
    with pytest.raises(ArtifactStorageError, match="超过大小限制"):
        _extract_zip_assets(oversized_path)


class _ZipPublicationAuthorizer:
    async def verify(self, artifact: dict) -> dict[str, str]:
        return {"owner_user_id": str(artifact["owner_user_id"]), "repo": ""}


def _publish_zip_artifact(app, artifact_id: str, version: str) -> None:
    runtime = app.state.artifact_runtime

    async def publish() -> None:
        runtime.repository.artifacts[artifact_id].update(
            version=version,
            normalized_version=version,
            tree_sha256="b" * 64,
        )
        await runtime.repository.transition_publication_status(
            artifact_id, "publishing", expected_status="unpublished"
        )
        runtime.repository.artifacts[artifact_id]["review_status"] = ReviewStatus.APPROVED.value
        artifact = await runtime.repository.get_publication_artifact(artifact_id)
        assert artifact is not None
        runtime.job_runner.publication_authorizer = _ZipPublicationAuthorizer()
        await runtime.job_runner._publish_approved(
            {
                "id": f"publish-{artifact_id}",
                "artifact_id": artifact_id,
                "attempts": 1,
                "payload": {
                    "expected_repo_version": artifact["version"],
                    "cdn_generation": 0,
                },
            },
            artifact,
        )

    asyncio.run(publish())


def test_zip_publish_extracts_assets_updates_feed_and_preserves_unlisted_status(tmp_path) -> None:
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        first = client.post(
            "/v1/plugins/zip/submissions",
            headers=headers,
            files={"file": ("plugin.zip", _zip_assets("1.0.0"), "application/zip")},
        )
        assert first.status_code == 202, first.text
        plugin_id = first.json()["plugin"]["id"]
        artifact_id = first.json()["artifact"]["id"]

        assert [row["plugin_id"] for row in store.list_submissions()] == [plugin_id]
        _publish_zip_artifact(app, artifact_id, "1.0.0")
        assert not store.list_submissions()
        assert store.state["submissions"][0]["status"] == "listed"

        plugin = store.get_plugin(plugin_id)
        assert plugin is not None
        assert plugin["status"] == "listed"
        assert plugin["version"] == "1.0.0"
        assert plugin["repo_version"] == "1.0.0"
        assert plugin["current_artifact_id"] == artifact_id
        assert plugin["readme_content"] == "# ZIP release\n"
        assert plugin["logo"] == f"/v1/plugins/{plugin_id}/logo"
        assert plugin["logo_object_key"].startswith("plugin-assets/")
        assert plugin["short_desc"] == "ZIP short"
        assert plugin["contributors"] == [{"name": "Bob"}]
        assert plugin["links"] == {"homepage": "https://example.test"}
        assert plugin["support_platforms"] == ["aiocqhttp"]
        assert plugin["i18n"] == {"zh-CN": {"metadata": {"desc": "中文说明"}}}
        plugin.update(category_source="reviewer", category="ai")

        readme = client.get(f"/v1/plugins/{plugin_id}/readme")
        assert readme.status_code == 200
        assert readme.json()["content"] == "# ZIP release\n"
        assert readme.json()["source_url"] == ""
        cached = client.get(
            f"/v1/plugins/{plugin_id}/readme", headers={"If-None-Match": readme.headers["etag"]}
        )
        assert cached.status_code == 304 and not cached.content
        for result in (readme, cached):
            assert result.headers["cache-control"] == "public, max-age=3600"
            assert result.headers["x-content-type-options"] == "nosniff"
            assert result.headers["etag"] == readme.headers["etag"]
        logo = client.get(f"/v1/plugins/{plugin_id}/logo")
        assert logo.status_code == 200
        assert logo.headers["cache-control"] == "public, max-age=3600"
        assert logo.headers["x-content-type-options"] == "nosniff"

        feed = client.get("/plugins.json").json()["Alice/astrbot_plugin_demo"]
        assert feed["repo"] == ("https://market.example.test/plugin/alice/astrbot_plugin_demo")
        assert feed["download_url"].startswith("https://market.example.test/packages/")
        assert "readme_content" not in feed

        direct_unlisted = store.update_plugin_status(plugin_id, "unlisted", plugin["owner_user_id"])
        assert direct_unlisted is not None and direct_unlisted.get("unlisted_at") is None
        private_logo = client.get(f"/v1/plugins/{plugin_id}/logo", headers=headers)
        assert private_logo.status_code == 200
        assert private_logo.headers["cache-control"] == "private, no-store"
        client.cookies.clear()
        anonymous_logo = client.get(f"/v1/plugins/{plugin_id}/logo")
        assert anonymous_logo.status_code == 404
        assert anonymous_logo.headers["cache-control"] == "private, no-store"

        second = client.post(
            f"/v1/plugins/{plugin_id}/artifacts/upload",
            headers=headers,
            files={
                "file": (
                    "plugin-v2.zip",
                    _zip_assets("2.0.0", include_assets=False),
                    "application/zip",
                )
            },
        )
        assert second.status_code == 202, second.text
        second_id = second.json()["artifact"]["id"]
        _publish_zip_artifact(app, second_id, "2.0.0")

        updated = store.get_plugin(plugin_id)
        assert updated is not None
        assert updated["status"] == "unlisted"
        assert updated["version"] == "2.0.0"
        assert updated["current_artifact_id"] == second_id
        assert updated["readme_content"] == ""
        assert updated["logo_object_key"] == ""
        assert updated["category_source"] == "reviewer" and updated["category"] == "ai"
        for field in (
            "short_desc",
            "astrbot_version",
            "social_link",
            "tags",
            "contributors",
            "links",
            "i18n",
            "support_platforms",
        ):
            assert not updated[field]
        assert client.get(f"/v1/plugins/{plugin_id}/readme").status_code == 404
        assert client.get(f"/v1/plugins/{plugin_id}/logo").status_code == 404


@pytest.mark.parametrize("local", [False, True])
def test_zip_reclaimed_processing_row_rejects_all_stale_writes(tmp_path, local):
    app, store = _app(tmp_path, local=local)
    with TestClient(app) as client:
        _verified_user(store, client)
        user = _require_present(store.get_user_by_github_login("alice"))
        uid = user["id"]
        old = _require_zip_reservation(store.reserve_zip_submission(uid, "key", "digest"))
        row = store.state["submissions"][0]
        row["lease_expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        current = _require_zip_reservation(store.reserve_zip_submission(uid, "key", "digest"))
        assert old.id == current.id and old.reservation_token != current.reservation_token
        store.record_zip_submission_quarantine(current, "current")
        with pytest.raises(ZipSubmissionConflict):
            store.record_zip_submission_quarantine(old, "stale")
        with pytest.raises(ZipSubmissionConflict):
            store.set_submission_result(None, old, {}, {"plugin": {"id": "stale"}})
        store.release_zip_submission(old)
        if local:
            store = LocalFileMarketStore(_local_data_path(store))
            store.connect()
        row = store.state["submissions"][0]
        assert row["status"] == "processing" and row["result_json"] is None
        assert row["reservation_token"] == current.reservation_token
        assert row["payload"]["quarantine_key"] == "current"


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("fail_once", [False, True])
def test_zip_expired_processing_reservation_reclaims_orphan_quarantine(
    tmp_path, local, fail_once, monkeypatch
):
    app, store = _app(tmp_path, local=local)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        raw = _zip_assets("1.0.0")
        archive_sha256 = hashlib.sha256(raw).hexdigest()
        request_digest = hashlib.sha256(
            json.dumps([archive_sha256, ""], separators=(",", ":")).encode()
        ).hexdigest()
        quarantine_key = build_quarantine_key("artifact_expired_reservation")

        async def chunks():
            yield raw

        asyncio.run(
            app.state.artifact_runtime.storage.put_quarantine(
                chunks(),
                quarantine_key,
                app.state.artifact_runtime.config.max_upload_bytes,
                expected_sha256=archive_sha256,
            )
        )
        user = store.get_user_by_github_login("alice")
        assert user is not None
        old = _require_zip_reservation(
            store.reserve_zip_submission(
                user["id"],
                "expired",
                request_digest,
                quarantine_key=quarantine_key,
                lease_seconds=300,
            )
        )
        row = next(
            item for item in store.state["submissions"] if item.get("idempotency_key") == "expired"
        )
        row["lease_expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        if isinstance(store, LocalFileMarketStore):
            store.persist_object_storage()

        storage = app.state.artifact_runtime.storage
        with monkeypatch.context() as patch:
            if fail_once:

                async def unavailable(key):
                    raise OSError("temporary storage outage")

                patch.setattr(storage, "delete_quarantine", unavailable)
            response = _submit(client, headers, raw, idempotency_key="expired")
        assert response.status_code == 202, response.text
        store.release_zip_submission(old)
        assert len(store.list_submissions()) == 1
        if fail_once:
            assert (tmp_path / "storage" / "quarantine" / quarantine_key).exists()
            assert store.pending_zip_cleanup() == [quarantine_key]
            if local:
                reloaded = LocalFileMarketStore(_local_data_path(store))
                reloaded.connect()
                assert reloaded.pending_zip_cleanup() == [quarantine_key]
            assert _submit(client, headers, b"invalid").status_code == 400
        assert not store.pending_zip_cleanup()
    assert not (tmp_path / "storage" / "quarantine" / quarantine_key).exists()
    assert len(store.list_plugins()) == 1


def test_zip_publish_clears_removed_category_but_keeps_reviewer_category(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        first = _submit(client, headers, _zip_assets("1.0.0", category="game")).json()
        _publish_zip_artifact(app, first["artifact"]["id"], "1.0.0")
        plugin_id = first["plugin"]["id"]
        assert _require_present(store.get_plugin(plugin_id))["category"] == "game"

        second = client.post(
            f"/v1/plugins/{plugin_id}/artifacts/upload",
            headers=headers,
            files={"file": ("plugin.zip", _zip_assets("2.0.0"), "application/zip")},
        )
        assert second.status_code == 202, second.text
        _publish_zip_artifact(app, second.json()["artifact"]["id"], "2.0.0")
        cleared = _require_present(store.get_plugin(plugin_id))
        assert cleared["category"] == "other"
        assert cleared["category_source"] == "user"
        assert cleared["category_explicit"] is False

        cleared.update(category="utility", category_source="reviewer", category_explicit=True)
        third = client.post(
            f"/v1/plugins/{plugin_id}/artifacts/upload",
            headers=headers,
            files={"file": ("plugin.zip", _zip_assets("3.0.0"), "application/zip")},
        )
        assert third.status_code == 202, third.text
        _publish_zip_artifact(app, third.json()["artifact"]["id"], "3.0.0")
        retained = _require_present(store.get_plugin(plugin_id))
        assert retained["category"] == "utility"
        assert retained["category_source"] == "reviewer"


def _submit(client, headers, raw, **data):
    return client.post(
        "/v1/plugins/zip/submissions",
        headers=headers,
        data=data,
        files={"file": ("plugin.zip", raw, "application/zip")},
    )


def test_zip_closed_before_multipart_parsing(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        store.state["options"]["MARKET_SUBMISSIONS_ENABLED"] = "false"
        response = client.post("/v1/plugins/zip/submissions", headers=headers, content=b"invalid")
        assert response.status_code == 403
        assert response.json()["error"] == "Plugin submissions are closed"
        assert not store.state["submissions"]


def test_zip_key_validation_and_replay_before_dynamic_precheck(tmp_path):
    app, store = _app(tmp_path, limit=1)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        raw = _zip_assets("1.0.0", tags="zip, demo")
        for invalid in ("x" * 129, "a\x00b", "x\x7f", "a\x85b", "\tkey", "key\n"):
            rejected = _submit(client, headers, raw, idempotency_key=invalid)
            assert rejected.status_code == 400, rejected.text
            assert rejected.json()["code"] == "invalid_idempotency_key"
        assert not store.state["submissions"]
        key = "x" * 128
        first = _submit(client, headers, raw, idempotency_key=key, category=" game ")
        assert first.status_code == 202, first.text
        store.state["options"]["MAX_PLUGIN_TAGS"] = "1"
        limited = _submit(client, headers, raw, idempotency_key="new")
        assert limited.status_code == 409 and limited.json()["code"] == "zip_pending_limit_reached"
        conflict = _submit(client, headers, raw, idempotency_key=key, category="other")
        assert conflict.status_code == 409 and conflict.json()["code"] == "idempotency_key_conflict"
        replay = _submit(client, headers, raw, idempotency_key=key, category="game")
        assert replay.status_code == 202 and replay.json() == first.json()
        assert len(store.state["submissions"]) == 1


@pytest.mark.parametrize("local", [False, True])
def test_zip_late_writer_cannot_undo_reclaimed_result(tmp_path, monkeypatch, local):
    app, store = _app(tmp_path, local=local)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        headers = _verified_user(store, client)
        storage = app.state.artifact_runtime.storage
        original = storage.put_quarantine
        entered, resume = Event(), Event()

        async def hold_first(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                assert await asyncio.to_thread(resume.wait, 10)
            return await original(*args, **kwargs)

        monkeypatch.setattr(storage, "put_quarantine", hold_first)
        raw = _zip_assets("1.0.0")
        future = pool.submit(_submit, client, headers, raw, idempotency_key="late")
        try:
            assert entered.wait(10)
            row = store.state["submissions"][0]
            old_token = row["reservation_token"]
            row["lease_expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
            winner = _submit(client, headers, raw, idempotency_key="late")
            assert winner.status_code == 202, winner.text
            assert row["reservation_token"] != old_token
        finally:
            resume.set()
        loser = future.result()
        assert (
            loser.status_code == 409 and loser.json()["code"] == "zip_submission_reservation_lost"
        )
        assert _submit(client, headers, raw, idempotency_key="late").json() == winner.json()
        assert len(store.list_plugins()) == len(store.list_submissions()) == 1
        assert len(list(tmp_path.rglob("source.zip"))) == 1
        path = tmp_path / "storage" / "quarantine" / row["payload"]["quarantine_key"]
        assert path.read_bytes() == raw


@pytest.mark.parametrize("local", [False, True])
def test_zip_reservation_conflict_concurrent_replay_and_atomic_limit(tmp_path, monkeypatch, local):
    app, store = _app(tmp_path, local=local, limit=2)
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        headers = _verified_user(store, client)
        storage = app.state.artifact_runtime.storage
        original = storage.put_quarantine
        entered, resume = Event(), Event()

        async def hold_first(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                assert await asyncio.to_thread(resume.wait, 10)
            return await original(*args, **kwargs)

        monkeypatch.setattr(storage, "put_quarantine", hold_first)
        raw = _zip_assets("1.0.0")
        other = _zip_assets("1.0.0", name="astrbot_plugin_other")
        future = pool.submit(_submit, client, headers, raw, idempotency_key="same")
        try:
            assert entered.wait(10)
            for body, code in (
                (other, "idempotency_key_conflict"),
                (raw, "idempotency_key_in_progress"),
            ):
                duplicate = _submit(client, headers, body, idempotency_key="same")
                assert duplicate.status_code == 409 and duplicate.json()["code"] == code
        finally:
            resume.set()
        first = future.result()
        assert first.status_code == 202, first.text
        replay = _submit(client, headers, raw, idempotency_key="same")
        assert replay.json() == first.json()
        assert all(replay.json()[key] for key in ("plugin", "artifact", "precheck"))
        if local:
            reloaded = LocalFileMarketStore(_local_data_path(store))
            reloaded.connect()
            row = reloaded.state["submissions"][0]
            assert (
                reloaded.reserve_zip_submission(row["user_id"], "same", row["request_digest"])
                == first.json()
            )
        entered.clear()
        resume.clear()
        future = pool.submit(_submit, client, headers, other, idempotency_key="second")
        try:
            assert entered.wait(10)
            winner = _submit(client, headers, _zip_assets("1.0.0", name="astrbot_plugin_winner"))
            assert winner.status_code == 202, winner.text
        finally:
            resume.set()
        rejected = future.result()
        assert (
            rejected.status_code == 409 and rejected.json()["code"] == "zip_pending_limit_reached"
        )
        replay_at_limit = _submit(client, headers, raw, idempotency_key="same")
        assert replay_at_limit.status_code == 202
        assert replay_at_limit.json() == first.json()
        assert len(store.list_plugins()) == 2
        assert len(list(tmp_path.rglob("source.zip"))) == 2
        early = client.post(
            "/v1/plugins/zip/submissions", headers=headers, content=b"invalid multipart"
        )
        assert early.status_code == 422
        assert early.json()["code"] == "zip_file_required"


@pytest.mark.parametrize("local", [False, True])
def test_zip_failed_result_rolls_back_plugin_artifact_job_and_quarantine(
    tmp_path, monkeypatch, local
):
    app, store = _app(tmp_path, local=local)
    with TestClient(app, raise_server_exceptions=False) as client:
        headers = _verified_user(store, client)
        repo = app.state.artifact_runtime.repository
        raw = _zip_assets("1.0.0")

        def fail(*args):
            raise RuntimeError("failed result write")

        with monkeypatch.context() as patch:
            patch.setattr(store, "set_submission_result", fail)
            assert _submit(client, headers, raw, idempotency_key="retry").status_code == 500
        assert not store.list_plugins() and not store.list_submissions()
        assert not repo.artifacts and not repo.jobs and not repo.outbox
        assert not list(tmp_path.rglob("source.zip"))
        assert _submit(client, headers, raw, idempotency_key="retry").status_code == 202


def test_zip_identity_precheck_upload_and_publication(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        first = _submit(client, headers, _zip_assets("1.0.0")).json()
        plugin_id = first["plugin"]["id"]
        plugin = _require_present(store.get_plugin(plugin_id))
        for raw in (
            _zip_assets("2.0.0", author="Bob"),
            _zip_assets("2.0.0", name="astrbot_plugin_other"),
        ):
            files = {"file": ("new.zip", raw)}
            report = client.post(
                "/v1/plugins/zip/precheck",
                headers=headers,
                files=files,
                data={"plugin_id": plugin_id},
            )
            assert (
                not report.json()["valid"]
                and report.json()["issues"][0]["code"] == "plugin_identity_mismatch"
            )
            upload = client.post(
                f"/v1/plugins/{plugin_id}/artifacts/upload", headers=headers, files=files
            )
            assert upload.status_code == 400 and upload.json()["code"] == "plugin_identity_mismatch"
        assert len(app.state.artifact_runtime.repository.artifacts) == 1
        assert len(list(tmp_path.rglob("source.zip"))) == 1
        plugin["author"] = "Bob"
        with pytest.raises(ValueError, match="plugin_identity_mismatch"):
            _publish_zip_artifact(app, first["artifact"]["id"], "1.0.0")
        assert plugin["status"] == "pending" and not plugin.get("current_artifact_id")
        assert (
            app.state.artifact_runtime.repository.artifacts[first["artifact"]["id"]][
                "publication_status"
            ]
            != "published"
        )


def test_zip_identity_is_immutable_but_owner_can_edit_and_relist_metadata(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        first = _submit(client, headers, _zip_assets("1.0.0")).json()
        plugin_id = first["plugin"]["id"]
        rejected = client.patch(
            f"/v1/plugins/{plugin_id}",
            headers=headers,
            json={"name": "astrbot_plugin_other", "author": "Bob"},
        )
        assert rejected.status_code == 400
        assert rejected.json()["code"] == "zip_plugin_identity_immutable"
        edited = client.patch(
            f"/v1/plugins/{plugin_id}",
            headers=headers,
            json={"display_name": "Edited ZIP", "desc": "edited"},
        )
        assert edited.status_code == 200
        assert edited.json()["display_name"] == "Edited ZIP"
        relisted = client.post(f"/v1/plugins/{plugin_id}/request-list", headers=headers)
        assert relisted.status_code == 200, relisted.text


def test_zip_duplicate_upload_reuses_or_conflicts_without_type_error(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app, raise_server_exceptions=False) as client:
        headers = _verified_user(store, client)
        raw = _zip_assets("1.0.0")
        first = _submit(client, headers, raw).json()
        duplicate = client.post(
            f"/v1/plugins/{first['plugin']['id']}/artifacts/upload",
            headers=headers,
            files={"file": ("plugin.zip", raw, "application/zip")},
        )
        assert duplicate.status_code in {200, 202, 409}, duplicate.text
        assert duplicate.status_code != 500


def test_zip_publication_normalizes_dot_paths_for_assets_and_i18n(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        submitted = _submit(client, headers, _zip_assets_with_dot_paths()).json()
        _publish_zip_artifact(app, submitted["artifact"]["id"], "1.0.0")
        plugin = store.get_plugin(submitted["plugin"]["id"])
        assert plugin is not None
        assert plugin["readme_content"] == "# ZIP release\n"
        assert plugin["logo_object_key"]
        assert plugin["i18n"] == {"zh-CN": {"metadata": {"desc": "中文说明"}}}


def test_zip_admin_with_management_grant_keeps_grant_in_upload_snapshot(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        owner_headers = _verified_user(store, client)
        first = _submit(client, owner_headers, _zip_assets("1.0.0")).json()
        reviewer = store.upsert_github_user({"id": "200", "login": "reviewer"})
        store.update_user_role(reviewer["id"], "admin")
        grant = store.create_plugin_management_grant(
            first["plugin"]["owner_user_id"], reviewer["id"], "selected", [first["plugin"]["id"]]
        )
        store.accept_plugin_management_grant(grant["id"], reviewer["id"])
        uploaded = client.post(
            f"/v1/plugins/{first['plugin']['id']}/artifacts/upload",
            headers={"x-dev-github-login": "reviewer"},
            files={"file": ("plugin.zip", _zip_assets("2.0.0"), "application/zip")},
        )
        assert uploaded.status_code == 202, uploaded.text
        snapshot = app.state.artifact_runtime.repository.artifacts[
            uploaded.json()["artifact"]["id"]
        ]["submitted_by_snapshot"]
        assert snapshot["repository_authorization"]["management_grant_id"] == grant["id"]


def test_zip_different_authors_can_share_a_name_without_overwriting_existing_plugins(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        alice = _verified_user(store, client)
        bob = {"x-dev-github-login": "bob"}
        assert client.get("/v1/permissions", headers=bob).status_code == 200
        first = _submit(client, alice, _zip_assets("1.0.0"))
        assert first.status_code == 202
        duplicate = _submit(
            client, bob, _zip_assets("2.0.0", author="  aLiCe ", name="ASTRBOT_PLUGIN_DEMO")
        )
        assert duplicate.status_code == 409, duplicate.text
        second = _submit(client, bob, _zip_assets("2.0.0", author="Bob"))
        assert second.status_code == 202, second.text
        assert second.json()["plugin"]["id"] != first.json()["plugin"]["id"]
        assert _submit(client, alice, _zip_assets("2.0.0")).status_code == 409
        assert len(store.list_plugins()) == 2


def test_merge_users_clears_conflicting_submission_idempotency_keys():
    store = InMemoryMarketStore()
    source = store.upsert_github_user({"id": "source", "login": "source"})
    target = store.upsert_github_user({"id": "target", "login": "target"})
    store.state["submissions"].extend(
        [
            {
                "id": "target-submission",
                "user_id": target["id"],
                "idempotency_key": "same-key",
                "payload": {},
                "status": "pending",
            },
            {
                "id": "source-submission",
                "user_id": source["id"],
                "idempotency_key": "same-key",
                "payload": {},
                "status": "pending",
            },
        ]
    )
    store.merge_user_into_user(source["id"], target["id"])
    merged = next(row for row in store.state["submissions"] if row["id"] == "source-submission")
    assert merged["user_id"] == target["id"]
    assert merged["idempotency_key"] == ""


@pytest.mark.parametrize("status", ["pending", "unlisted"])
def test_private_zip_readme_requires_current_management_access(tmp_path, status):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        first = _submit(client, headers, _zip_assets("1.0.0")).json()
        plugin = _require_present(store.get_plugin(first["plugin"]["id"]))
        plugin.update(readme_content="private", status=status)
        reviewer = store.upsert_github_user({"id": "200", "login": "reviewer"})
        store.update_user_role(reviewer["id"], "admin")
        helper = store.upsert_github_user({"id": "201", "login": "helper"})
        grant = store.create_plugin_management_grant(
            plugin["owner_user_id"], helper["id"], "selected", [plugin["id"]]
        )
        store.accept_plugin_management_grant(grant["id"], helper["id"])
        for login, expected in (
            (None, 404),
            ("other", 404),
            ("alice", 200),
            ("reviewer", 200),
            ("helper", 200),
        ):
            client.cookies.clear()
            auth = {"x-dev-github-login": login} if login else {}
            response = client.get(
                f"/v1/plugins/{plugin['id']}/readme", headers={**auth, "If-None-Match": "*"}
            )
            assert response.status_code == expected, (login, response.text)
            assert response.headers["cache-control"] == "private, no-store"
            assert response.headers["x-content-type-options"] == "nosniff"
            assert ("private" in response.text) == (expected == 200)


def test_zip_publication_persists_on_disk_and_logo_key_and_digest_are_verified(
    tmp_path, monkeypatch
):
    app, store = _app(tmp_path, local=True)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        first = _submit(client, headers, _zip_assets("1.0.0")).json()
        plugin_id = first["plugin"]["id"]
        _publish_zip_artifact(app, first["artifact"]["id"], "1.0.0")
        reloaded = LocalFileMarketStore(_local_data_path(store))
        reloaded.connect()
        plugin = _require_present(reloaded.get_plugin(plugin_id))
        assert not reloaded.list_submissions()
        assert reloaded.state["submissions"][0]["status"] == "listed"
        assert plugin["status"] == "listed" and plugin["version"] == "1.0.0"
        assert plugin["current_artifact_id"] == first["artifact"]["id"]
        assert plugin["readme_content"] == "# ZIP release\n"
        assert plugin["logo"] == f"/v1/plugins/{plugin_id}/logo" and plugin["logo_object_key"]
        live = _require_present(store.get_plugin(plugin_id))
        key = live["logo_object_key"]
        raw = client.get(plugin["logo"]).content

        async def unchecked(*args):
            return raw

        monkeypatch.setattr(app.state.artifact_runtime.storage, "read_published", unchecked)
        for invalid in (
            key.replace(plugin_id, "another"),
            key + "\n",
            key.replace(".png", ".svg"),
            key.replace("/logo/", "/logo/../"),
            key.replace(".png", "0.png"),
        ):
            live["logo_object_key"] = invalid
            assert client.get(plugin["logo"]).status_code == 404
        live["logo_object_key"] = key
        assert client.get(plugin["logo"]).status_code == 200
        for invalid_digest in ("", "not-a-sha256", "A" * 64):
            live["logo_sha256"] = invalid_digest
            assert client.get(plugin["logo"]).status_code == 404
        digest = hashlib.sha256(raw).hexdigest()
        assert digest[:24] == key.rsplit("/", 1)[-1].split(".", 1)[0]
        live["logo_sha256"] = digest[:24] + "".join("1" if c == "0" else "0" for c in digest[24:])
        assert client.get(plugin["logo"]).status_code == 404
        live.update(logo_object_key=key, logo_sha256="0" * 64)
        assert client.get(plugin["logo"]).status_code == 404


def test_failed_publication_cleanup_preserves_active_identical_logo(tmp_path, monkeypatch):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        first = _submit(client, headers, _zip_assets("1.0.0")).json()
        plugin_id = first["plugin"]["id"]
        _publish_zip_artifact(app, first["artifact"]["id"], "1.0.0")
        plugin = _require_present(store.get_plugin(plugin_id))
        key = plugin["logo_object_key"]
        second = client.post(
            f"/v1/plugins/{plugin_id}/artifacts/upload",
            headers=headers,
            files={
                "file": (
                    "plugin.zip",
                    _zip_assets("2.0.0", author=" alice ", name="ASTRBOT_PLUGIN_DEMO"),
                )
            },
        )
        assert second.status_code == 202, second.text
        artifact_id = second.json()["artifact"]["id"]
        runtime = app.state.artifact_runtime

        async def fail(*args, **kwargs):
            raise ArtifactStorageError("storage_failed", "main ZIP failure")

        monkeypatch.setattr(runtime.storage, "publish_if_absent", fail)
        with pytest.raises(ArtifactStorageError, match="main ZIP failure"):
            _publish_zip_artifact(app, artifact_id, "2.0.0")
        repo = runtime.repository
        repo.artifacts[artifact_id]["publication_status"] = "publish_failed"
        cleanup = next(j for j in repo.jobs.values() if j["type"] == "cleanup_orphan")
        failed_keys = list(cleanup["payload"]["asset_keys"])
        assert len(failed_keys) == 1 and key not in failed_keys
        asyncio.run(runtime.job_runner._run_cleanup_orphan(cleanup))
        assert asyncio.run(runtime.storage.stat_published(failed_keys[0])) is None
        cleanup["payload"]["asset_keys"] = [key]
        asyncio.run(runtime.job_runner._run_cleanup_orphan(cleanup))
        assert asyncio.run(runtime.storage.stat_published(key)) is not None
        assert client.get(plugin["logo"]).status_code == 200
        assert plugin["current_artifact_id"] == first["artifact"]["id"]


@pytest.mark.parametrize("case", ["repo", "name", "wrapper"])
def test_git_upload_checks_registered_identity_and_flat_root_before_storage(tmp_path, case):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        alice = _require_present(store.get_user_by_github_login("alice"))
        repo = "https://github.com/alice/astrbot_plugin_demo"
        plugin = store.register_plugin(
            alice,
            {
                "name": "astrbot_plugin_demo",
                "author": "Alice",
                "desc": "git",
                "repo": repo,
                "cdn_enabled": True,
            },
        )
        data = {
            "repo": _zip_assets("2.0.0", repo=repo.replace("alice/", "bob/")),
            "name": _zip_assets("2.0.0", name="astrbot_plugin_other", repo=repo),
            "wrapper": plugin_zip(wrapped=True),
        }[case]
        files = {"file": ("plugin.zip", data)}
        precheck = client.post(
            "/v1/plugins/zip/precheck",
            headers=headers,
            data={"plugin_id": plugin["id"]},
            files=files,
        )
        upload = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload", headers=headers, files=files
        )
        assert upload.status_code == 400, upload.text
        assert upload.json()["issues"] == precheck.json()["issues"]
        assert {
            "repo": "metadata_repo_mismatch",
            "name": "plugin_identity_mismatch",
            "wrapper": "archive_wrapper_dir_detected",
        }[case] in {i["code"] for i in upload.json()["issues"]}
        assert not app.state.artifact_runtime.repository.artifacts
        assert not list(tmp_path.rglob("source.zip"))


def test_published_plugin_patch_preserves_pg_metadata_explicit_category():
    pg_row = {
        "id": "p-pg",
        "name": "astrbot_plugin_demo",
        "author": "Alice",
        "category": "utility",
        "category_source": "user",
        "metadata": {"category_explicit": True},
    }
    artifact = {"version": "1.0.0"}
    source_meta = {
        "name": "astrbot_plugin_demo",
        "author": "Alice",
        "display_name": "Demo",
        "desc": "desc",
        "tags": [],
        "social_link": "",
        "category": "game",
    }

    preserved = _published_plugin_patch(
        pg_row, artifact, source_meta, "https://cdn.example/demo.zip"
    )
    assert "category" not in preserved
    assert "category_explicit" not in preserved

    pg_row_implicit = {**pg_row, "metadata": {"category_explicit": False}}
    updated = _published_plugin_patch(
        pg_row_implicit, artifact, source_meta, "https://cdn.example/demo.zip"
    )
    assert updated["category"] == "game"
    assert updated["category_source"] == "user"
    assert updated["category_explicit"] is False


def test_zip_precheck_closed_for_new_submission_but_allows_existing_plugin(tmp_path):
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        headers = _verified_user(store, client)
        raw = _zip_assets("1.0.0")
        created = _submit(client, headers, raw).json()
        plugin_id = created["plugin"]["id"]

        store.state["options"]["MARKET_SUBMISSIONS_ENABLED"] = "false"
        blocked = client.post(
            "/v1/plugins/zip/precheck",
            headers=headers,
            files={"file": ("plugin.zip", raw, "application/zip")},
        )
        assert blocked.status_code == 403
        assert blocked.json()["error"] == "Plugin submissions are closed"

        allowed = client.post(
            "/v1/plugins/zip/precheck",
            headers=headers,
            data={"plugin_id": plugin_id},
            files={"file": ("plugin.zip", _zip_assets("1.0.1"), "application/zip")},
        )
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["valid"] is True


def test_unverified_user_can_request_verification_for_current_email(tmp_path, monkeypatch):
    from app.auth import hash_password

    sent: list[tuple[str, str]] = []

    async def fake_send_email(_app_obj, _settings, to_email, subject, _body):
        sent.append((to_email, subject))

    monkeypatch.setattr("app.main.send_email", fake_send_email)
    app, store = _app(tmp_path)
    with TestClient(app) as client:
        store.state["options"]["EMAIL_PROVIDER"] = "smtp"
        store.state["options"]["EMAIL_VERIFICATION_REQUIRED"] = "true"
        user = store.create_email_user(
            username="unverified_u",
            email="unverified@example.test",
            password_hash=hash_password("Passw0rd123!"),
            email_verified_at=None,
        )
        session = store.create_session(user["id"])
        client.cookies.set(app.state.settings.session_cookie_name, session["token"])
        headers = {"Origin": "https://market.example.test"}

        resp = client.post(
            "/v1/me/email/change/request",
            headers=headers,
            json={"current_password": "Passw0rd123!", "new_email": "unverified@example.test"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["accepted"] is True
        assert resp.json()["verification_required"] is True
        assert sent and sent[0][0] == "unverified@example.test"

        store.state["options"]["EMAIL_VERIFICATION_REQUIRED"] = "false"
        rejected = client.post(
            "/v1/me/email/change/request",
            headers=headers,
            json={"current_password": "Passw0rd123!", "new_email": "unverified@example.test"},
        )
        assert rejected.status_code == 400
        assert rejected.json()["code"] == "email_unchanged"
