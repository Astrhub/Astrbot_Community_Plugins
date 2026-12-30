"""Exercise installation-backed market submissions and CDN reviews with real PG sessions."""

import asyncio
import base64
import hashlib
import secrets
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TypedDict
from uuid import UUID, uuid4

import httpx
import pytest
import redis.asyncio as redis
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from app.auth import hash_password
from app.cdn import CdnSubscriptions, process_cdn_reviews, verify_subscription
from app.config import load_settings
from app.main import create_app, fetch_publication_repository
from test_artifact_pipeline import _activate_compatible_policy
from test_git_oauth_postgres import oauth_schema
from test_git_providers import _make_plugin_zip
from tests.support.http import mock_public_github

pytestmark = pytest.mark.integration


ORG = "example-org"
NAME = "astrbot_plugin_installation"
FULL_NAME = f"{ORG}/{NAME}"
REPO = f"https://github.com/{FULL_NAME}"
REPO_ID = "407"
ORG_ID = "301"
INSTALLATION = "901"


class _ErrorPayload(TypedDict):
    code: str


def _error_payload(value: object) -> _ErrorPayload:
    assert isinstance(value, dict)
    code = value.get("code")
    assert isinstance(code, str)
    return {"code": code}


class Github:
    def __init__(self):
        self.repository = {
            "id": int(REPO_ID),
            "name": NAME,
            "full_name": FULL_NAME,
            "owner": {"id": int(ORG_ID), "login": ORG, "type": "Organization"},
            "private": False,
            "archived": False,
            "disabled": False,
            "default_branch": "main",
        }
        self.token = secrets.token_urlsafe()
        self.on_download: Callable[[], Awaitable[None]] | None = None
        self.downloads = []
        self.set_version(1)

    def set_version(self, number):
        self.version = f"v{number}.0.0"
        self.sha = f"{number:040x}"
        self.archive = _make_plugin_zip(name=NAME, version=self.version, repo=REPO, author=ORG)

    def app_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.url.host == "api.github.com"
        if request.method == "POST" and path == f"/app/installations/{INSTALLATION}/access_tokens":
            assert request.headers["authorization"].startswith("Bearer ")
            assert request.headers["authorization"].count(".") == 2
            expires = datetime.now(UTC) + timedelta(hours=1)
            return httpx.Response(
                201, json={"token": self.token, "expires_at": expires.isoformat()}
            )
        assert (
            request.method == "GET" and request.headers["authorization"] == f"Bearer {self.token}"
        )
        if path == f"/repos/{FULL_NAME}":
            return httpx.Response(200, json=self.repository)
        if path == "/installation/repositories":
            return httpx.Response(200, json={"repositories": [self.repository], "total_count": 1})
        raise AssertionError(f"Unexpected installation request: {path}")

    async def public_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.method == "GET"
        if request.url.host == "codeload.github.com" and path == f"/{FULL_NAME}/zip/{self.sha}":
            assert "authorization" not in request.headers
            self.downloads.append(self.sha)
            if self.on_download:
                await self.on_download()
            return httpx.Response(200, content=self.archive)
        assert request.url.host == "api.github.com"
        assert request.headers.get("authorization") == f"Bearer {self.token}"
        prefix = f"/repos/{FULL_NAME}"
        if path == prefix:
            return httpx.Response(200, json=self.repository)
        if path == prefix + "/contents/metadata.yaml":
            content = base64.b64encode(f"version: {self.version}\n".encode()).decode()
            return httpx.Response(200, json={"content": content})
        if path == prefix + "/contents":
            return httpx.Response(200, json=[{"type": "file", "name": "main.py"}])
        if path == prefix + "/commits":
            return httpx.Response(200, json=[])
        if path == prefix + "/commits/main":
            return httpx.Response(200, json={"sha": self.sha})
        if path == prefix + "/releases/latest":
            return httpx.Response(404)
        raise AssertionError(f"Unexpected public GitHub request: {path}")


@asynccontextmanager
async def market(tmp_path, monkeypatch):
    from tests.support.services import redis_url as worker_redis_url

    redis_url = worker_redis_url()
    async with oauth_schema() as (store, db):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        settings = load_settings(
            {
                "APP_ENV_FILE": "/dev/null",
                "WEB_URL": "https://market.example.test",
                "DATABASE_URL": store.database_url,
                "REDIS_URL": redis_url,
                "ENABLE_DEV_AUTH": "false",
                "GITHUB_LOGIN_ENABLED": "false",
                "GITHUB_APP_ENABLED": "true",
                "GITHUB_APP_ID": "104",
                "GITHUB_APP_SLUG": "market-test",
                "GITHUB_APP_CLIENT_ID": "test-client",
                "GITHUB_APP_CLIENT_SECRET": secrets.token_hex(),
                "GITHUB_APP_PRIVATE_KEY": key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ).decode(),
                "GITHUB_METADATA_SYNC_ENABLED": "true",
                "ARTIFACTS_ENABLED": "true",
                "ARTIFACT_AUTHORIZATION_TOKEN": secrets.token_hex(32),
                "ARTIFACT_LOCAL_ROOT": str(tmp_path),
                "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            }
        )
        github = Github()
        mock_public_github(monkeypatch, github.public_request)
        app = create_app(settings, store=store)
        app.state.github_app_transport = httpx.MockTransport(github.app_request)
        runtime = app.state.artifact_runtime
        async with redis.from_url(redis_url, decode_responses=True) as redis_client:
            store.redis = redis_client
            ping_result = redis_client.ping()
            if isinstance(ping_result, Awaitable):
                await ping_result
            await runtime.start(store)
            try:
                assert runtime.available, runtime.configuration_errors
                user = await store.create_email_user(
                    username="email-developer",
                    email="developer@example.test",
                    password_hash=hash_password(secrets.token_urlsafe()),
                    email_verified_at=datetime.now(UTC).isoformat(),
                )
                session = await store.create_session(user["id"])
                async with httpx.AsyncClient(
                    base_url=settings.web_url,
                    transport=httpx.ASGITransport(app=app),
                    cookies={settings.session_cookie_name: session["token"]},
                ) as client:
                    yield app, client, db, github, user["id"]
            finally:
                await runtime.close()


async def submit_and_enable_cdn(client, store, user_id):
    before = await client.get("/v1/me")
    assert before.status_code == 200, before.text
    assert before.json()["account_tier"] == "user" and not before.json()["can_submit_plugin"]
    await store.upsert_github_app_installation(
        {
            "installation_id": INSTALLATION,
            "app_id": "104",
            "account_id": ORG_ID,
            "account_login": ORG,
            "account_type": "Organization",
            "linked_user_id": user_id,
            "installed_by_github_id": "205",
            "installed_by_github_login": "org-maintainer",
            "repository_selection": "selected",
            "status": "active",
            "permissions": {"contents": "read"},
        },
        repos=[
            {
                "installation_id": INSTALLATION,
                "repo_external_id": REPO_ID,
                "normalized_repo": REPO,
                "repo_url": REPO,
                "full_name": FULL_NAME,
                "owner_id": ORG_ID,
                "owner_login": ORG,
                "is_private": False,
                "is_archived": False,
                "active": True,
            }
        ],
    )
    response = await client.get("/v1/me")
    assert response.status_code == 200, response.text
    me = response.json()
    assert (me["id"], me["auth_source"], me["role"], me["account_tier"]) == (
        user_id,
        "email",
        "user",
        "developer",
    )
    assert not me["github_login"] and not me["has_oauth_binding"] and not me["oauth_identities"]
    assert me["has_github_app_installation"] and me["can_submit_plugin"]
    permissions = await client.get("/v1/permissions")
    assert permissions.status_code == 200 and not permissions.json()["can_create_write_api_key"]
    response = await client.get("/v1/me/github/repositories")
    assert response.status_code == 200, response.text
    (repo,) = response.json()["items"]
    assert (repo["id"], repo["repo"], repo["installation_id"], repo["auth_source"]) == (
        REPO_ID,
        REPO,
        INSTALLATION,
        "github_app",
    )
    payload = {
        "name": NAME,
        "desc": "Initial",
        "author": ORG,
        "repo": repo["repo"],
        "repository_id": repo["id"],
    }
    response = await client.post("/v1/plugins/submissions", json=payload)
    assert response.status_code == 201, response.text
    plugin = response.json()
    assert (plugin["owner_user_id"], plugin["repo_external_id"]) == (user_id, REPO_ID)
    assert plugin["cdn_enabled"] is False
    url = f"/v1/plugins/{plugin['id']}"
    edited = await client.patch(url, json={"desc": "Edited by the email account"})
    assert edited.status_code == 200, edited.text
    assert (await store.get_plugin(plugin["id"]))["desc"] == "Edited by the email account"
    forbidden = await client.patch(url + "/cdn", json={"enabled": True, "whitelist": True})
    assert forbidden.status_code == 403 and forbidden.json()["code"] == "cdn_whitelist_admin_only"
    enabled = await client.patch(url + "/cdn", json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["cdn_enabled"] is True and enabled.json()["cdn_whitelist"] is False
    return plugin["id"]


async def rereview(client: httpx.AsyncClient, target: str, key: UUID) -> httpx.Response:
    return await client.post(
        f"/v1/artifacts/{target}/author-rereview", json={"idempotency_key": str(key)}
    )


@pytest.mark.parametrize("revoke", ["installation", "repository"])
def test_email_developer_github_app_workflow(tmp_path, monkeypatch, revoke):
    async def run():
        async with market(tmp_path, monkeypatch) as (app, client, db, github, user_id):
            store = app.state.store
            repository = app.state.artifact_runtime.repository
            plugin_id = await submit_and_enable_cdn(client, store, user_id)
            subscriptions = CdnSubscriptions(store)
            sub = await subscriptions.get(plugin_id)
            assert sub is not None
            proof = sub["authorization"]
            assert (proof["user_id"], proof["installation_id"], proof["id"], proof["owner_id"]) == (
                user_id,
                INSTALLATION,
                REPO_ID,
                ORG_ID,
            )
            binding = await store.get_active_git_repository_binding(REPO)
            assert (
                binding["verification_method"],
                binding["installation_id"],
                binding["binding_generation"],
            ) == (
                "github_app",
                INSTALLATION,
                proof["binding_generation"],
            )
            verify = partial(
                verify_subscription,
                store,
                settings=app.state.settings,
                github_app_transport=app.state.github_app_transport,
                loader=None,
            )
            plugin = await store.get_plugin(plugin_id)
            assert plugin is not None
            actor, current = await verify(plugin, sub)
            assert actor["id"] == user_id and str(current["id"]) == REPO_ID
            process = partial(
                process_cdn_reviews,
                app,
                repository_loader=partial(fetch_publication_repository, app),
                limit=1,
            )
            assert sub["state"] == "queued" and sub["source_target"]["commit_sha"] == github.sha
            assert await process() == 1
            first = await subscriptions.get(plugin_id)
            assert first is not None
            assert first["state"] == "submitted", first["last_error_code"]
            old = await repository.get_artifact(first["artifact_id"])
            assert old is not None
            assert old["archive_sha256"] == hashlib.sha256(github.archive).hexdigest()
            automatic = old["submitted_by_snapshot"]["repository_authorization"]
            assert (automatic["origin"], automatic["installation_id"]) == (
                "automatic_cdn_update",
                INSTALLATION,
            )

            github.set_version(2)
            key = uuid4()
            response = await rereview(client, old["id"], key)
            assert response.status_code == 202, response.text
            result = response.json()
            assert (
                result["outcome"] == "new_candidate" and result["source_commit_sha"] == github.sha
            )
            candidate = await repository.get_artifact(result["artifact_id"])
            assert candidate is not None
            assert candidate["supersedes_artifact_id"] == old["id"]
            assert candidate["archive_sha256"] == hashlib.sha256(github.archive).hexdigest()
            assert (
                candidate["submitted_by_snapshot"]["repository_authorization"]["installation_id"]
                == INSTALLATION
            )
            assert (await repository.get_artifact(old["id"]))["review_status"] == "withdrawn"
            assert [
                job["type"] for job in await repository.list_artifact_jobs(candidate["id"])
            ] == ["precheck"]
            ledger = (
                "SELECT state FROM author_rereview_requests WHERE actor_id=$1 AND request_key=$2"
            )
            assert await db.fetchval(ledger, user_id, key) == "completed"
            current_subscription = await subscriptions.get(plugin_id)
            assert current_subscription is not None
            assert current_subscription["artifact_id"] == candidate["id"]

            github.set_version(3)
            refreshed = await client.post(f"/v1/plugins/{plugin_id}/refresh-github")
            assert refreshed.status_code == 200, refreshed.text
            queued = await subscriptions.get(plugin_id)
            assert queued is not None
            assert (
                queued["state"],
                queued["requested_version"],
                queued["source_target"]["commit_sha"],
            ) == (
                "queued",
                "3.0.0",
                github.sha,
            )
            key = uuid4()

            async def revoke_during_download():
                assert await db.fetchval(ledger, user_id, key) == "fetching"
                if revoke == "installation":
                    await store.revoke_github_app_installation(INSTALLATION, linked_user_id=user_id)
                else:
                    await store.apply_github_app_installation_repo_delta(
                        INSTALLATION, [], [REPO_ID]
                    )

            github.on_download = revoke_during_download
            before_files = set(tmp_path.rglob("source.zip"))
            assert len(before_files) == 2
            raced = await rereview(client, candidate["id"], key)
            assert raced.status_code == 403, raced.text
            assert raced.json()["code"] in {
                "git_binding_changed",
                "github_app_authorization_changed",
            }
            assert await db.fetchval(ledger, user_id, key) == "failed"
            assert set(tmp_path.rglob("source.zip")) == before_files
            assert await store.find_active_github_app_repo_for_user(user_id, REPO) is None
            assert await store.get_active_git_repository_binding(REPO) is None
            github.on_download = None
            downloads = list(github.downloads)
            assert len(downloads) == 3 and downloads[-1] == github.sha

            with pytest.raises(HTTPException) as denied:
                await verify(await store.get_plugin(plugin_id), queued)
            assert (
                denied.value.status_code == 403
                and _error_payload(denied.value.detail)["code"]
                == "github_app_authorization_changed"
            )
            assert await process() == 1
            blocked = await subscriptions.get(plugin_id)
            assert blocked is not None
            assert (blocked["state"], blocked["last_error_code"], blocked["artifact_id"]) == (
                "blocked",
                "github_app_authorization_changed",
                None,
            )
            fresh_key = uuid4()
            denied_rereview = await rereview(client, candidate["id"], fresh_key)
            assert denied_rereview.status_code == 403, denied_rereview.text
            assert denied_rereview.json()["code"] == "github_app_authorization_changed"
            assert await db.fetchval(ledger, user_id, fresh_key) is None
            assert github.downloads == downloads
            assert (
                await db.fetchval(
                    "SELECT count(*) FROM plugin_artifacts WHERE plugin_id=$1", plugin_id
                )
                == 2
            )
            assert (await repository.get_artifact(candidate["id"]))["review_status"] == candidate[
                "review_status"
            ]
            assert not (await store.get_plugin(plugin_id))["cdn_whitelist"]
            edit = await client.patch(f"/v1/plugins/{plugin_id}", json={"desc": "Revoked edit"})
            assert edit.status_code in {403, 409}, edit.text
            assert edit.json()["code"] in {
                "github_authorization_required",
                "github_app_authorization_changed",
            }
            assert (await store.get_plugin(plugin_id))["desc"] != "Revoked edit"

    asyncio.run(run())


def test_approved_package_requires_live_installation_until_publication(tmp_path, monkeypatch):
    async def run():
        async with market(tmp_path, monkeypatch) as (app, client, _, github, uid):
            store = app.state.store
            runtime = app.state.artifact_runtime
            plugin_id = await submit_and_enable_cdn(client, store, uid)
            assert (
                await process_cdn_reviews(
                    app, repository_loader=partial(fetch_publication_repository, app), limit=1
                )
                == 1
            )
            sub = await CdnSubscriptions(store).get(plugin_id)
            assert sub is not None
            assert sub["state"] == "submitted", sub["last_error_code"]
            aid = sub["artifact_id"]
            await _activate_compatible_policy(runtime.repository)
            assert await runtime.job_runner.run_once() == 1
            artifact = await runtime.repository.get_artifact(aid)
            digest = hashlib.sha256(github.archive).hexdigest()
            assert artifact["tree_sha256"] and artifact["archive_sha256"] == digest
            reviewer = await store.get_user_by_id("reviewer-1")
            approved = await runtime.repository.review_action(
                aid,
                actor=reviewer,
                action="manual_approve",
                reason="Checked ZIP",
                archive_sha256=digest,
                confirmed=True,
                idempotency_key=str(uuid4()),
            )
            assert approved["review_status"] == "approved"
            url = f"/v1/internal/artifacts/{aid}/authorize-publication"
            headers = {"authorization": f"Bearer {app.state.settings.artifact_authorization_token}"}
            allowed = await client.post(url, headers=headers)
            assert allowed.status_code == 200, allowed.text
            assert allowed.json() == {
                "artifact_id": aid,
                "archive_sha256": digest,
                "repo": REPO,
                "owner_user_id": uid,
            }
            await store.apply_github_app_installation_repo_delta(INSTALLATION, [], [REPO_ID])
            denied = await client.post(url, headers=headers)
            assert (
                denied.status_code == 403
                and denied.json()["code"] == "github_app_authorization_changed"
            )

    asyncio.run(run())
