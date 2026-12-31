from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from anyio.from_thread import BlockingPortal
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.artifacts.external_review import ExternalReviewClient
from app.config import load_settings
from app.main import create_app
from app.store import InMemoryMarketStore
from test_artifact_pipeline import (
    _MemoryRedis,
    _activate_compatible_policy,
    _external_settings,
    _make_external_transport,
    _pem_pair,
    plugin_zip,
)
from tests.github_access_helpers import install_github_access_double

pytestmark = pytest.mark.unit


def _artifact_app(tmp_path: Path) -> FastAPI:
    settings = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "WEB_URL": "https://plugins.example.test",
            "ARTIFACT_SUBMISSION_RPM": "2",
            "DATABASE_URL": "postgresql://example.invalid/market",
            "REDIS_URL": "redis://example.invalid/0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
        }
    )
    store = InMemoryMarketStore()
    app = create_app(settings=settings, store=store)
    install_github_access_double(app)
    return app


def _app(client: TestClient) -> FastAPI:
    app = client.app
    assert isinstance(app, FastAPI)
    return app


def _portal(client: TestClient) -> BlockingPortal:
    portal = client.portal
    assert portal is not None
    return portal


def _enable_single_track(client: TestClient, tmp_path: Path) -> None:
    app = _app(client)
    runtime = app.state.artifact_runtime
    repository = runtime.repository
    _portal(client).call(_activate_compatible_policy, repository)
    market_pem, peer_pub_pem, _, peer_priv = _pem_pair()
    ext_settings = _external_settings(
        tmp_path / "external",
        market_pem=market_pem,
        peer_pub_pem=peer_pub_pem,
    ).artifacts.external_review
    transport = _make_external_transport(repository=repository, peer_priv=peer_priv)
    ext_client = ExternalReviewClient(ext_settings, transport=transport)
    runner = runtime.job_runner
    runner.redis_client = _MemoryRedis()
    runner.configure_advanced_review(True)
    runner.update_external_review_settings(ext_settings, external_review_client=ext_client)


def _drive_to_pending_review(client: TestClient, artifact_id: str) -> None:
    app = _app(client)
    runtime = app.state.artifact_runtime
    runner = runtime.job_runner
    repository = runtime.repository
    # 1: precheck, 2: diff_graph, 3: external_review_dispatch
    for _ in range(3):
        assert _portal(client).call(runner.run_once) == 1
    active = _portal(client).call(repository.get_active_external_review_request, artifact_id)
    assert active is not None
    repository.external_review_requests[active["request_id"]]["next_reconcile_at"] = (
        datetime.now(UTC) - timedelta(seconds=1)
    ).isoformat()
    # 4: external_review_reconcile, 5: route_review
    for _ in range(2):
        assert _portal(client).call(runner.run_once) == 1


def test_artifact_routes_enforce_ownership_and_publish_feed(tmp_path: Path) -> None:
    app = _artifact_app(tmp_path)
    store = app.state.store
    registration = {
        "name": "astrbot_plugin_demo",
        "display_name": "Demo",
        "desc": "Demo plugin",
        "author": "Alice",
        "repo": "https://github.com/alice/astrbot_plugin_demo",
        "tags": [],
        "category": "other",
    }

    with TestClient(app) as client:
        _enable_single_track(client, tmp_path)
        assert client.get("/v1/me/artifacts").status_code == 401
        owner_headers = {"x-dev-github-login": "alice"}
        created = client.post(
            "/v1/plugins/registrations",
            headers=owner_headers,
            json=registration,
        )
        assert created.status_code == 200
        plugin = created.json()["plugin"]
        repeated = client.post(
            "/v1/plugins/registrations",
            headers=owner_headers,
            json={**registration, "display_name": "Do not overwrite"},
        )
        assert repeated.status_code == 200
        assert repeated.json()["plugin"]["display_name"] == "Demo"
        same_author_name = client.post(
            "/v1/plugins/registrations",
            headers={"x-dev-github-login": "mallory"},
            json={**registration, "repo": "https://github.com/mallory/astrbot_plugin_demo"},
        )
        assert same_author_name.status_code == 409
        same_name = client.post(
            "/v1/plugins/registrations",
            headers={"x-dev-github-login": "mallory"},
            json={
                **registration,
                "author": "Mallory",
                "repo": "https://github.com/mallory/astrbot_plugin_demo",
            },
        )
        assert same_name.status_code == 200
        assert same_name.json()["plugin"]["id"] != plugin["id"]
        store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.0.0"})

        forbidden = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers={"x-dev-github-login": "mallory"},
            files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
        )
        assert forbidden.status_code == 403

        submitted = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
        )
        assert submitted.status_code == 202
        artifact_id = submitted.json()["artifact"]["id"]
        repository = app.state.artifact_runtime.repository
        _portal(client).call(
            repository.create_review_run,
            {
                "artifact_id": artifact_id,
                "type": "category",
                "status": "failed",
                "summary": "AI 分类建议不可用",
                "raw_result": {
                    "provider_response": {"hidden": "private"},
                    "meta": {"error_type": "invalid_response", "prompt": "sensitive"},
                    "smoke_message": "缺少模块 /runtime/workspace/venv/a.py https://internal.test token=secret",
                },
                "raw_result_key": "private/category-result.json",
                "error_code": "category_result_invalid",
            },
        )
        public_runs = client.get(
            f"/v1/artifacts/{artifact_id}/runs",
            headers=owner_headers,
        )
        public_detail = client.get(
            f"/v1/artifacts/{artifact_id}",
            headers=owner_headers,
        )
        assert public_runs.status_code == 200
        assert public_detail.status_code == 200
        assert all("raw_result" not in run for run in public_runs.json()["items"])
        assert all("raw_result_key" not in run for run in public_runs.json()["items"])
        assert all("raw_result" not in run for run in public_detail.json()["runs"])
        assert all(not run["diagnostics"] for run in public_detail.json()["runs"])
        store.upsert_github_user({"id": "209", "login": "diagnostician"})
        admin = store.get_user_by_github_login("diagnostician")
        store.update_user_role(admin["id"], "admin")
        headers = {"x-dev-github-login": "diagnostician"}
        admin_detail = client.get(f"/v1/artifacts/{artifact_id}", headers=headers).json()
        diagnostics = next(
            r["diagnostics"] for r in admin_detail["runs"] if r["type"] == "category"
        )
        assert diagnostics["error_type"] == "invalid_response"
        assert "缺少模块" in diagnostics["smoke_message"]
        for private in ("sensitive", "private", "internal.test", "secret", "/runtime/"):
            assert private not in str(diagnostics)
        runs = client.get(f"/v1/artifacts/{artifact_id}/runs", headers=headers).json()
        assert (
            next(r["diagnostics"] for r in runs["items"] if r["type"] == "category")["error_type"]
            == "invalid_response"
        )

        first_page = client.get(
            "/v1/me/artifacts?limit=1&offset=0",
            headers=owner_headers,
        )
        second_page = client.get(
            "/v1/me/artifacts?limit=1&offset=1",
            headers=owner_headers,
        )
        assert [item["id"] for item in first_page.json()["items"]] == [artifact_id]
        assert second_page.json()["items"] == []

        rate_limited = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
        )
        assert rate_limited.status_code == 429
        assert rate_limited.json()["code"] == "artifact_submission_rate_limited"

        hidden = client.get(
            f"/v1/artifacts/{artifact_id}",
            headers={"x-dev-github-login": "mallory"},
        )
        assert hidden.status_code == 403
        assert client.get("/v1/admin/artifacts", headers=owner_headers).status_code == 403

        muted = store.upsert_github_user({"id": "300", "login": "bob", "name": "Bob"})
        store.mute_user(
            muted["id"],
            (datetime.now(UTC) + timedelta(days=1)).isoformat(),
            str(store.get_user_by_github_login("alice")["id"]),
            "spam",
        )
        muted_registration = client.post(
            "/v1/plugins/registrations",
            headers={"x-dev-github-login": "bob"},
            json={
                **registration,
                "name": "astrbot_plugin_muted",
                "repo": "https://github.com/bob/astrbot_plugin_muted",
            },
        )
        assert muted_registration.status_code == 403

        _drive_to_pending_review(client, artifact_id)

        detail = client.get(f"/v1/artifacts/{artifact_id}", headers=owner_headers)
        assert detail.status_code == 200
        assert detail.json()["artifact"]["review_status"] == "pending_review"
        assert "quarantine_key" not in detail.json()["artifact"]

        owner = store.get_user_by_github_login("alice")
        user_approval = client.post(
            f"/v1/admin/artifacts/{artifact_id}/approve",
            headers={"x-dev-github-login": "alice", "idempotency-key": "self-approval-user"},
            json={"reason": "普通用户不能调用审批接口"},
        )
        assert user_approval.status_code == 403
        assert user_approval.json()["code"] == "admin_required"

        store.update_user_role(owner["id"], "admin")
        self_approval = client.post(
            f"/v1/admin/artifacts/{artifact_id}/approve",
            headers={"x-dev-github-login": "alice", "idempotency-key": "self-approval"},
            json={"reason": "admin owner self approval"},
        )
        assert self_approval.status_code == 200
        assert self_approval.json()["artifact"]["review_status"] == "approved"
        # 先发布 v1.0.0 清空任务队列；保留 owner 的 admin 角色供发布前复核。
        assert _portal(client).call(app.state.artifact_runtime.job_runner.run_once) == 1
        owner_detail = client.get(f"/v1/artifacts/{artifact_id}", headers=owner_headers).json()
        assert owner_detail["artifact"]["publication_status"] == "published"

        store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.1.0"})
        app.state.rate_limit_counters.clear()
        uploaded = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            files={"file": ("plugin.zip", plugin_zip(version="v1.1.0"), "application/zip")},
        )
        assert uploaded.status_code == 202
        reviewer_artifact_id = uploaded.json()["artifact"]["id"]
        _drive_to_pending_review(client, reviewer_artifact_id)

        reviewer = store.upsert_github_user({"id": "200", "login": "reviewer", "name": "Reviewer"})
        store.update_user_role(reviewer["id"], "admin")
        groups_url = "/v1/admin/artifact-groups"
        reviewer_headers = {"x-dev-github-login": "reviewer"}
        groups = client.get(groups_url, headers=reviewer_headers).json()["items"]
        assert [(g["plugin_id"], g["version_count"]) for g in groups] == [(plugin["id"], 1)]
        approved = client.post(
            f"/v1/admin/artifacts/{reviewer_artifact_id}/approve",
            headers={"x-dev-github-login": "reviewer", "idempotency-key": "approve-route"},
            json={"reason": "manual review passed"},
        )
        assert approved.status_code == 200
        assert client.get(groups_url, headers=reviewer_headers).json()["items"] == []
        history = client.get(
            f"{groups_url}/{plugin['id']}/versions",
            params={"status": "approved"},
            headers=reviewer_headers,
        )
        assert sorted(item["id"] for item in history.json()["items"]) == sorted(
            [artifact_id, reviewer_artifact_id]
        )
        store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.1.0"})
        _portal(client).call(app.state.artifact_runtime.job_runner.run_once)

        feed = client.get("/plugins.json").json()
        plugin_key = f"{plugin['author']}/{plugin['name']}"
        assert feed[plugin_key]["version"] == "v1.1.0"
        assert feed[plugin_key]["download_url"].startswith(
            f"https://plugins.example.test/packages/{plugin['id']}/artifact_"
        )
        assert feed[plugin_key]["download_url"].endswith(f"/{reviewer_artifact_id}")
        notifications = store.list_notifications(plugin["owner_user_id"])
        assert any(
            str((item.get("metadata") or {}).get("action_path") or "").startswith(
                "/plugin-workbench?artifact="
            )
            for item in notifications
        )
        assert all("print" not in item["body"] for item in notifications)

        store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.2.0", "version": "v1.2.0"})
        changed_feed = client.get("/plugins.json").json()
        assert changed_feed[plugin_key]["version"] == "v1.2.0"
        assert "download_url" not in changed_feed[plugin_key]

        revoke = client.post(
            f"/v1/admin/plugins/{plugin['id']}/revoke-release",
            headers={"x-dev-github-login": "reviewer", "idempotency-key": "revoke-route"},
            json={"reason": "confirmed critical risk"},
        )
        assert revoke.status_code == 200
        assert revoke.json()["artifact"]["publication_status"] == "revoking"
        assert plugin_key not in client.get("/plugins.json").json()
        runtime = app.state.artifact_runtime
        revoke_job = next(
            job
            for job in runtime.repository.jobs.values()
            if job["type"] == "revoke" and job["status"] == "queued"
        )
        revoke_job["max_attempts"] = 1
        original_revoke = runtime.storage.revoke_published

        async def fail_revoke(_: str) -> None:
            raise RuntimeError("CDN origin unavailable")

        runtime.storage.revoke_published = fail_revoke
        _portal(client).call(runtime.job_runner.run_once)
        failed_revoke = client.get(
            f"/v1/artifacts/{reviewer_artifact_id}", headers=owner_headers
        ).json()
        assert failed_revoke["artifact"]["publication_status"] == "revoke_failed"
        assert plugin_key not in client.get("/plugins.json").json()

        runtime.storage.revoke_published = original_revoke
        retry_revoke = client.post(
            f"/v1/admin/plugins/{plugin['id']}/revoke-release",
            headers={"x-dev-github-login": "reviewer", "idempotency-key": "revoke-retry"},
            json={"reason": "retry confirmed critical risk"},
        )
        assert retry_revoke.status_code == 200
        _portal(client).call(runtime.job_runner.run_once)
        revoked = client.get(f"/v1/artifacts/{reviewer_artifact_id}", headers=owner_headers).json()
        assert revoked["artifact"]["publication_status"] == "revoked"
        assert any(item["action"] == "revoke" for item in revoked["decisions"])
        assert plugin_key not in client.get("/plugins.json").json()


def test_history_page_serves_selected_zip_and_revocation_never_retargets_current(
    tmp_path, monkeypatch
):
    from app import main
    from test_git_providers import _make_plugin_zip

    async def no_upstream_releases(*args: object, **kwargs: object) -> list[dict[str, object]]:
        return []

    monkeypatch.setattr(main, "fetch_plugin_releases", no_upstream_releases)
    app = _artifact_app(tmp_path)
    store = app.state.store
    owner_headers = {"x-dev-github-login": "alice"}
    reviewer_headers = {"x-dev-github-login": "reviewer"}
    reviewer = store.upsert_github_user({"id": "200", "login": "reviewer"})
    store.update_user_role(reviewer["id"], "admin")
    repo = "https://github.com/alice/astrbot_plugin_demo"
    with TestClient(app) as client:
        _enable_single_track(client, tmp_path)
        registration = client.post(
            "/v1/plugins/registrations",
            headers=owner_headers,
            json={
                "name": "astrbot_plugin_demo",
                "display_name": "Demo",
                "desc": "Demo plugin",
                "author": "Alice",
                "repo": repo,
                "tags": [],
                "category": "other",
            },
        )
        assert registration.status_code == 200
        plugin_id = registration.json()["plugin"]["id"]
        worker = app.state.artifact_runtime.job_runner
        packages = {}
        for version in ("v1.0.0", "v2.0.0"):
            store.update_plugin_metadata(plugin_id, {"repo_version": version})
            content = _make_plugin_zip(repo=repo, version=version, wrapped=False)
            response = client.post(
                f"/v1/plugins/{plugin_id}/artifacts/upload",
                headers=owner_headers,
                files={"file": ("demo.zip", content, "application/zip")},
            )
            assert response.status_code == 202
            artifact_id = response.json()["artifact"]["id"]
            packages[version] = artifact_id, content
            _drive_to_pending_review(client, artifact_id)
        for artifact_id, _ in reversed(packages.values()):
            approved = client.post(
                f"/v1/admin/artifacts/{artifact_id}/approve",
                headers=reviewer_headers,
                json={"reason": "Checked original package"},
            )
            assert approved.status_code == 200
            assert _portal(client).call(worker.run_once) == 1

        old, current = (item[0] for item in packages.values())
        versions = client.get(f"/v1/plugins/{plugin_id}/versions").json()
        assert {item["cdn"]["artifact_id"]: item["is_current"] for item in versions["items"]} == {
            old: False,
            current: True,
        }
        for item in versions["items"]:
            assert client.get(item["cdn"]["download_url"]).content == packages[item["version"]][1]
        feed = client.get("/plugins.json").json()
        assert any(
            entry.get("download_url", "").endswith(f"/{plugin_id}/{current}")
            for entry in feed.values()
            if isinstance(entry, dict)
        )
        url = f"/v1/admin/artifacts/{old}/revoke"
        payload = {"target": "historical", "reason": "Remove only this archived build"}
        assert client.post(url, json=payload, headers=owner_headers).status_code == 403
        assert (
            client.post(
                url, json={**payload, "target": "current"}, headers=reviewer_headers
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/v1/admin/artifacts/{current}/revoke", json=payload, headers=reviewer_headers
            ).status_code
            == 409
        )
        revoked = client.post(url, json=payload, headers=reviewer_headers)
        assert (
            revoked.status_code == 200 and revoked.headers["cache-control"] == "private, no-store"
        )
        assert client.get(f"/packages/{plugin_id}/{old}").status_code == 404
        assert _portal(client).call(worker.run_once) == 1
        assert client.get(f"/packages/{plugin_id}/{current}").content == packages["v2.0.0"][1]
        assert store.get_plugin(plugin_id)["status"] == "listed"
        assert store.get_plugin(plugin_id)["current_artifact_id"] == current


def test_artifact_detail_uses_latest_successful_precheck_or_market_listing(tmp_path: Path) -> None:
    app = _artifact_app(tmp_path)
    headers = {"x-dev-github-login": "alice"}
    listing = {
        "desc": "市场登记的简介",
        "author": "登记署名",
        "repo": "https://github.com/alice/astrbot_plugin_demo",
    }
    with TestClient(app) as client:
        registered = client.post(
            "/v1/plugins/registrations",
            headers=headers,
            json={"name": "astrbot_plugin_demo", **listing},
        )
        assert registered.status_code == 200
        plugin_id = registered.json()["plugin"]["id"]
        upload = client.post(
            f"/v1/plugins/{plugin_id}/artifacts/upload",
            headers=headers,
            files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
        )
        assert upload.status_code == 202
        artifact_id = upload.json()["artifact"]["id"]
        path = f"/v1/artifacts/{artifact_id}"
        fallback = client.get(path, headers=headers)
        assert fallback.status_code == 200
        assert fallback.json()["plugin_metadata"] == {"source": "market", **listing}

        runtime = app.state.artifact_runtime
        repository = runtime.repository
        _portal(client).call(_activate_compatible_policy, repository)

        def add_run(run_type: str, status: str, metadata: dict[str, object]) -> str:
            run = _portal(client).call(
                repository.create_review_run,
                {
                    "artifact_id": artifact_id,
                    "type": run_type,
                    "status": status,
                    "raw_result": {"metadata": metadata, "provider_response": "private-report"},
                    "raw_result_key": "private/precheck.json",
                },
            )
            return run["id"]

        add_run("precheck", "succeeded", {"desc": "上一次预检"})
        _portal(client).call(runtime.job_runner.run_once)
        add_run("precheck", "failed", {"desc": "失败的预检"})
        replaced = add_run("precheck", "succeeded", {"desc": "被替代的预检"})
        repository.runs[replaced]["superseded_at"] = datetime.now(UTC).isoformat()
        add_run("static", "succeeded", {"desc": "其他阶段"})
        shadow = add_run("runtime", "failed", {})
        repository.runs[shadow].update(
            tool_name="runtime-shadow", coverage={"stage_name": "runtime:shadow"}
        )

        assert client.get(path).status_code == 401
        assert client.get(path, headers={"x-dev-github-login": "mallory"}).status_code == 403
        detail = client.get(path, headers=headers)
        assert detail.status_code == 200
        assert detail.headers["cache-control"] == "private, no-store"
        assert detail.json()["plugin_metadata"] == {
            "source": "precheck",
            "desc": "Demo plugin",
            "author": "Alice",
            "repo": listing["repo"],
        }
        assert "raw_result" not in detail.text
        assert "private-report" not in detail.text
        runs = client.get(f"{path}/runs", headers=headers)
        assert runs.status_code == 200 and runs.json()["items"] == detail.json()["runs"]
        shadow_report = next(r for r in runs.json()["items"] if r["id"] == shadow)
        assert shadow_report["label"] == "影子检查（不参与审核）"
        assert "private-report" not in runs.text
        assert (
            client.get(f"{path}/runs", headers={"x-dev-github-login": "mallory"}).status_code == 403
        )
        reviewer = app.state.store.upsert_github_user({"id": "201", "login": "reviewer"})
        app.state.store.update_user_role(reviewer["id"], "admin")
        job = _portal(client).call(
            repository.enqueue_job,
            {
                "artifact_id": artifact_id,
                "type": "runtime_collect",
                "stage_name": "runtime:shadow",
                "idempotency_key": "shadow-preview",
            },
        )
        repository.jobs[job["id"]]["status"] = "running"
        preview = client.get(
            f"/v1/admin/artifacts/{artifact_id}/retry-review-preview",
            headers={"x-dev-github-login": "reviewer"},
        )
        assert preview.status_code == 200 and not preview.json()["running"]
        assert shadow not in {r["id"] for r in preview.json()["runs"]}
        for other_path in (f"{path}/runs", f"{path}/review-context", "/v1/me/artifacts"):
            response = client.get(other_path, headers=headers)
            assert response.status_code == 200
            assert "plugin_metadata" not in response.text
            assert "Demo plugin" not in response.text

        add_run("precheck", "succeeded", {"author": "包内署名", "desc": {"log": "private-report"}})
        partial = client.get(path, headers=headers)
        assert partial.status_code == 200
        assert partial.json()["plugin_metadata"] == {
            "source": "precheck",
            "author": "包内署名",
            "desc": "",
            "repo": "",
        }
        assert "private-report" not in partial.text


def test_admin_can_idempotently_request_artifact_changes(tmp_path: Path) -> None:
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
    owner_headers = {"x-dev-github-login": "alice"}
    install_github_access_double(app)

    with TestClient(app) as client:
        plugin = client.post(
            "/v1/plugins/registrations",
            headers=owner_headers,
            json={
                "name": "astrbot_plugin_demo",
                "display_name": "Changes",
                "desc": "Request changes fixture",
                "author": "Alice",
                "repo": "https://github.com/alice/astrbot_plugin_demo",
            },
        ).json()["plugin"]
        submitted = client.post(
            f"/v1/plugins/{plugin['id']}/artifacts/upload",
            headers=owner_headers,
            files={"file": ("plugin.zip", plugin_zip(), "application/zip")},
        )
        artifact_id = submitted.json()["artifact"]["id"]
        repository = app.state.artifact_runtime.repository
        _portal(client).call(repository.transition_review_status, artifact_id, "prechecking")
        _portal(client).call(repository.transition_review_status, artifact_id, "scanning")

        owner_forbidden = client.post(
            f"/v1/admin/artifacts/{artifact_id}/request-changes",
            headers=owner_headers,
            json={"reason": "owner cannot moderate"},
        )
        assert owner_forbidden.status_code == 403

        reviewer = store.upsert_github_user(
            {"id": "reviewer-1", "login": "reviewer", "name": "Reviewer"}
        )
        store.update_user_role(reviewer["id"], "admin")
        headers = {
            "x-dev-github-login": "reviewer",
            "idempotency-key": "request-changes-once",
        }
        invalid_state = client.post(
            f"/v1/admin/artifacts/{artifact_id}/request-changes",
            headers={
                "x-dev-github-login": "reviewer",
                "idempotency-key": "request-changes-too-early",
            },
            json={"reason": "wait for automated review"},
        )
        assert invalid_state.status_code == 409
        _portal(client).call(repository.transition_review_status, artifact_id, "pending_review")
        missing_reason = client.post(
            f"/v1/admin/artifacts/{artifact_id}/request-changes",
            headers=headers,
            json={"reason": ""},
        )
        assert missing_reason.status_code == 400
        assert missing_reason.json()["code"] == "reason_required"

        for _ in range(2):
            response = client.post(
                f"/v1/admin/artifacts/{artifact_id}/request-changes",
                headers=headers,
                json={"reason": "请移除未说明的命令执行"},
            )
            assert response.status_code == 200
            assert response.json()["artifact"]["review_status"] == "changes_requested"

        conflicting_replay = client.post(
            f"/v1/admin/artifacts/{artifact_id}/request-changes",
            headers=headers,
            json={"reason": "不同的要求不能复用同一个幂等键"},
        )
        assert conflicting_replay.status_code == 409
        assert conflicting_replay.json()["code"] == "idempotency_key_conflict"

        detail = client.get(f"/v1/artifacts/{artifact_id}", headers=owner_headers).json()
        assert [item["action"] for item in detail["decisions"]] == ["request_changes"]
        assert detail["artifact"]["download_url"] is None
        events = [
            event
            for event in repository.outbox.values()
            if event["event_type"] == "artifact_changes_requested"
        ]
        assert len(events) == 1


def test_author_and_admin_unlist_routes_withdraw_pending_artifacts(tmp_path: Path) -> None:
    app = _artifact_app(tmp_path)
    store = app.state.store
    owner = store.upsert_github_user({"id": "owner-unlist", "login": "alice", "name": "Alice"})
    admin = store.upsert_github_user(
        {"id": "admin-unlist", "login": "reviewer", "name": "Reviewer"}
    )
    store.update_user_role(admin["id"], "admin")
    plugin = store.submit_plugin(
        owner,
        {
            "name": "astrbot_plugin_unlist_routes",
            "display_name": "Unlist routes",
            "desc": "route closeout",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_unlist_routes",
            "tags": [],
        },
    )
    store.update_plugin_status(plugin["id"], "listed", owner["id"])

    def add_pending_artifact(digest: str) -> str:
        return app.state.artifact_runtime.repository.artifacts.setdefault(
            f"artifact-{digest}",
            {
                "id": f"artifact-{digest}",
                "plugin_id": plugin["id"],
                "version": "v1.0.0",
                "normalized_version": "1.0.0",
                "source_type": "upload",
                "source_repo": plugin["repo"],
                "source_ref": "",
                "source_commit_sha": "",
                "archive_sha256": digest * 64,
                "tree_sha256": "",
                "size_bytes": 1,
                "quarantine_key": f"quarantine/{digest}.zip",
                "published_key": None,
                "download_url": None,
                "review_status": "pending_review",
                "publication_status": "unpublished",
                "risk_level": "none",
                "submitted_by": owner["id"],
                "submitted_by_snapshot": {"github_login": "alice"},
                "review_coverage": {},
                "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
                "reviewed_at": None,
                "published_at": None,
                "revoked_at": None,
            },
        )["id"]

    with TestClient(app) as client:
        repository = app.state.artifact_runtime.repository
        first_id = add_pending_artifact("a")
        author_response = client.post(
            f"/v1/plugins/{plugin['id']}/unlist",
            headers={"x-dev-github-login": "alice"},
            json={"reason": "作者暂停维护"},
        )
        assert author_response.status_code == 200
        assert author_response.json()["status"] == "unlisted"
        assert repository.artifacts[first_id]["review_status"] == "withdrawn"

        store.update_plugin_status(plugin["id"], "listed", owner["id"])
        second_id = add_pending_artifact("b")
        admin_response = client.post(
            f"/v1/admin/plugins/{plugin['id']}/unlist",
            headers={"x-dev-github-login": "reviewer"},
            json={"reason": "管理员下架测试"},
        )
        assert admin_response.status_code == 200
        assert admin_response.json()["status"] == "unlisted"
        assert repository.artifacts[second_id]["review_status"] == "withdrawn"
