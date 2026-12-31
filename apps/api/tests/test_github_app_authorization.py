import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, NoReturn
from unittest.mock import patch
from uuid import uuid4

import asyncpg
import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.types import Scope

from app.artifacts.author_rereview import request_author_rereview
from app.artifacts.repository import InMemoryArtifactRepository
from app.artifacts.review_source import ReviewSource
from app.artifacts.whitelist import matches_whitelist_repository
from app.cdn import CdnSubscriptions, process_cdn_reviews, verify_subscription
from app.github_app import repository_snapshot
from app.github_authorization import (
    GithubRepositoryAccess,
    require_repository_access,
    store_call,
    verify_publication_access,
)
from app.store import InMemoryMarketStore
from test_author_rereview_postgres import market
from test_github_authorization import authorized, repo, settings


@pytest.fixture(scope="module")
def private_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def app_settings(cfg, key):
    return cfg.with_updates(
        github_app_enabled=True,
        github_app_id="12",
        github_app_slug="market",
        github_app_client_id="client",
        github_app_client_secret="test",
        github_app_private_key=key,
    )


class Github:
    def __init__(self, raw):
        self.raw = raw
        self.members = [raw]
        self.calls = []
        self.transport = httpx.MockTransport(self.respond)

    def respond(self, request):
        path = request.url.path
        self.calls.append(path)
        assert request.url.host == "api.github.com"
        if path == "/app/installations/40/access_tokens":
            assert request.method == "POST" and request.headers["authorization"].count(".") == 2
            return httpx.Response(
                201,
                json={
                    "token": "installation-40",
                    "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                },
            )
        assert request.headers["authorization"] == "Bearer installation-40"
        if path == "/repos/" + self.raw["full_name"].lower():
            return httpx.Response(200, json=self.raw)
        assert path == "/installation/repositories"
        return httpx.Response(
            200, json={"repositories": self.members, "total_count": len(self.members)}
        )


async def install(store, user, raw, extras=(), *, installation_id="40"):
    await store_call(
        store,
        "upsert_github_app_installation",
        {
            "installation_id": installation_id,
            "app_id": "12",
            "linked_user_id": user["id"],
            "account_type": raw["owner"]["type"],
            "account_login": raw["owner"]["login"],
            "account_id": str(raw["owner"]["id"]),
        },
        repos=[repository_snapshot(r, installation_id) for r in (raw, *extras)],
    )


def _error_code(detail: object) -> str:
    assert isinstance(detail, dict)
    code = detail["code"]
    assert isinstance(code, str)
    return code


def request_for(store, cfg, remote, repository=None) -> Request:
    app = Starlette()
    app.state.store = store
    app.state.settings = cfg
    app.state.github_app_transport = remote.transport
    app.state.artifact_runtime = SimpleNamespace(repository=repository, config=cfg.artifacts)
    scope: Scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "app": app,
    }
    return Request(scope)


def email_user(store):
    return store.create_email_user(
        username="owner", email="owner@example.test", password_hash="hash"
    )


@pytest.mark.unit
def test_app_only_pages_and_oauth_union(tmp_path, private_key):
    raw = repo()
    extras = [
        repo(
            id=100 + i,
            full_name=f"my-org/astrbot_plugin_extra{i:03}",
            name=f"astrbot_plugin_extra{i:03}",
        )
        for i in range(100)
    ]

    def oauth(request):
        if request.url.path == "/user/memberships/orgs/locked":
            return httpx.Response(403)
        assert (
            request.url.path == "/user/repos"
            and request.headers["authorization"] == "Bearer user-oauth-token"
        )
        page = int(request.url.params["page"])
        restricted = repo(
            id=450,
            owner={"type": "Organization", "id": 33, "login": "locked"},
            full_name="locked/astrbot_plugin_demo",
            permissions={},
        )
        if page == 1:
            return httpx.Response(
                200,
                json=[
                    repo(id=701, full_name=raw["full_name"].upper()),
                    repo(id=21, full_name="old/astrbot_plugin_demo"),
                    repo(id=700, full_name="oauth/astrbot_plugin_demo"),
                    restricted,
                ],
                headers={"link": '<https://api.github.com/user/repos?page=2>; rel="next"'},
            )
        return httpx.Response(200, json=[raw])

    async def run():
        store = InMemoryMarketStore()
        user = email_user(store)
        cfg = app_settings(settings(tmp_path), private_key)
        await install(store, user, raw, extras)
        access = GithubRepositoryAccess(store, cfg, user, "unused")
        pages = [await access.list_repositories(i) for i in (1, 2)]
        assert [p["next_page"] for p in pages] == [2, None]
        items = pages[0]["items"] + pages[1]["items"]
        assert len({item["id"] for item in items}) == len(items) == 101
        assert all((i["auth_source"], i["installation_id"]) == ("github_app", "40") for i in items)

        store, base, user, _, oauth_access = await authorized(tmp_path, oauth)
        cfg = app_settings(base, private_key)
        await install(store, user, raw, extras)
        mixed = GithubRepositoryAccess(
            store, cfg, user, oauth_access.reference, transport=oauth_access.transport
        )
        first, second = [await mixed.list_repositories(i) for i in (1, 2)]
        assert first["restricted_organizations"] == ["locked"]
        items = first["items"] + second["items"]
        assert len(items) == len({i["id"] for i in items}) == len({i["repo"] for i in items}) == 102
        assert [i["id"] for i in items if i["auth_source"] == "oauth"] == ["700"]

    asyncio.run(run())


@pytest.mark.unit
def test_submission_uses_app_first_and_never_borrows_oauth_for_an_app_check(tmp_path, private_key):
    async def run():
        raw = repo()
        oauth_calls = []

        def oauth(request):
            oauth_calls.append(request.url.path)
            return httpx.Response(200, json=raw)

        store, cfg, user, session, oauth_access = await authorized(tmp_path, oauth)
        cfg = app_settings(cfg, private_key)
        remote = Github(raw)
        req = request_for(store, cfg, remote)
        req.cookies[cfg.session_cookie_name] = session["token"]

        def oauth_factory(*args):
            return GithubRepositoryAccess(*args, transport=oauth_access.transport)

        url = "https://github.com/" + raw["full_name"]
        with patch.object(req.app.state, "github_access_factory", new=oauth_factory, create=True):
            old = await require_repository_access(req, user, url)
            await install(store, user, raw)
            oauth_calls.clear()
            remote.members.clear()
            with pytest.raises(HTTPException) as missing:
                await require_repository_access(req, user, url)
            assert _error_code(missing.value.detail) == "github_app_installation_forbidden"
            binding = store.get_active_git_repository_binding(url)
            assert binding is not None
            assert binding["binding_generation"] == old["binding_generation"]
            remote.members = [raw]
            with pytest.raises(HTTPException) as changed:
                await require_repository_access(req, user, url, expected_repository_id="70")
            assert _error_code(changed.value.detail) == "github_repository_changed"
            current = await require_repository_access(req, user, url)
            assert (
                current["auth_source"] == "github_app"
                and current["binding_generation"] > old["binding_generation"]
            )
            assert not oauth_calls
            store.revoke_github_app_installation("40")
            fresh = await require_repository_access(req, user, url)
            assert (
                fresh["auth_source"] == "oauth"
                and fresh["binding_generation"] > current["binding_generation"]
            )
            assert oauth_calls == ["/repos/" + raw["full_name"]]

    asyncio.run(run())


async def no_pat(_: str) -> NoReturn:
    pytest.fail("App verification must not call the site PAT loader")


async def approved_app_case(tmp_path, private_key, *, cdn, policy=False):
    store = InMemoryMarketStore()
    user = email_user(store)
    cfg = app_settings(settings(tmp_path), private_key)
    remote = Github(repo())
    repository = InMemoryArtifactRepository(store)
    request = request_for(store, cfg, remote, repository)
    await install(store, user, remote.raw)
    url = "https://github.com/" + remote.raw["full_name"]
    proof = await require_repository_access(request, user, url, expected_repository_id="21")
    binding = store.get_active_git_repository_binding(url)
    assert binding is not None
    assert proof["binding_generation"] == binding["binding_generation"]
    assert binding["verification_method"] == "github_app" and binding["installation_id"] == "40"
    assert not proof.get("github_user_id") and not proof.get("auth_reference")
    assert "/installation/repositories" in remote.calls
    store.state["plugins"].append(
        {
            "id": "plugin",
            "repo": url,
            "repo_external_id": "21",
            "name": "astrbot_plugin_demo",
            "owner_user_id": user["id"],
            "cdn_enabled": False,
            "version": "v1.0.0",
        }
    )
    plugin = await CdnSubscriptions(store).configure(
        "plugin", enabled=True, actor=user, authorization=proof
    )
    bound_subscription = await CdnSubscriptions(store).get("plugin")
    assert bound_subscription is not None
    bound = bound_subscription["authorization"]
    assert not matches_whitelist_repository(
        {**bound, "github_user_id": "100"}, url, user["id"], "21"
    )
    submitted = {**proof, "plugin_owner_user_id": user["id"]}
    if cdn:
        submitted.update(mode="cdn_subscription", origin="automatic_cdn_update")
    digest = hashlib.sha256(b"test archive").hexdigest()
    artifact = await repository.create_artifact(
        {
            "plugin_id": "plugin",
            "source_type": "upload",
            "source_repo": url,
            "submitted_by": user["id"],
            "archive_sha256": digest,
            "quarantine_key": "unit.zip",
            "submitted_by_snapshot": {
                "repository_authorization": submitted,
                "review_snapshot": {
                    "archive_sha256": digest,
                    "source_repo": url,
                    "cdn_generation": plugin["cdn_generation"],
                },
            },
        }
    )
    aid = artifact["id"]
    reviewer = store.upsert_github_user({"id": "50", "login": "reviewer"})
    store.update_user_role(reviewer["id"], "admin")
    await repository.record_decision(
        aid,
        action="auto_approve" if policy else "approve",
        from_status="pending_review",
        to_status="approved",
        reason="test approval",
        reviewer=reviewer,
        idempotency_key="test",
        metadata={} if policy else {"archive_sha256": digest},
    )
    repository.artifacts[aid]["review_status"] = "approved"
    remote.calls.clear()
    return request, user, reviewer, remote, aid


@pytest.mark.parametrize("cdn", [False, True])
@pytest.mark.parametrize(
    "change", ["scope", "owner", "revoked", "binding", "reviewer", "hash", "source", "policy"]
)
@pytest.mark.unit
def test_publication_rechecks_installation_and_saved_evidence(tmp_path, private_key, cdn, change):
    async def run():
        request, user, reviewer, remote, aid = await approved_app_case(
            tmp_path,
            private_key,
            cdn=cdn,
            policy=change == "policy",
        )
        repository = request.app.state.artifact_runtime.repository
        assert repository is not None
        store = request.app.state.store
        artifact = await repository.get_artifact(aid)
        assert artifact is not None
        digest, url = artifact["archive_sha256"], artifact["source_repo"]
        binding = store.get_active_git_repository_binding(url)
        assert binding is not None
        result = await verify_publication_access(request, aid, oauth_repository_loader=no_pat)
        assert result["archive_sha256"] == digest and "/installation/repositories" in remote.calls
        if change == "scope":
            remote.members.clear()
        elif change == "owner":
            remote.raw["owner"]["id"] = 45
        elif change == "revoked":
            store.revoke_github_app_installation("40")
        elif change == "binding":
            store.revoke_git_repository_binding(binding["id"], revoked_by=reviewer["id"])
            fresh = await require_repository_access(request, user, url)
            assert fresh["binding_generation"] > binding["binding_generation"]
            if cdn:
                await CdnSubscriptions(store).configure(
                    "plugin", enabled=True, actor=user, authorization=fresh
                )
        elif change == "reviewer":
            store.update_user_role(reviewer["id"], "user")
        elif change == "source":
            repository.artifacts[aid]["source_repo"] = "https://github.com/elsewhere/repo"
        else:
            repository.artifacts[aid]["archive_sha256"] = hashlib.sha256(
                b"another archive"
            ).hexdigest()
        with pytest.raises(HTTPException) as denied:
            await verify_publication_access(request, aid, oauth_repository_loader=no_pat)
        assert (
            _error_code(denied.value.detail)
            == {
                "scope": "github_app_installation_forbidden",
                "owner": "github_app_authorization_changed",
                "revoked": "github_app_authorization_changed",
                "binding": "cdn_identity_changed" if cdn else "git_binding_changed",
                "reviewer": "reviewer_role_changed",
                "source": "github_repository_changed",
                "hash": "artifact_identity_changed",
                "policy": "artifact_identity_changed",
            }[change]
        )

    asyncio.run(run())


@pytest.mark.parametrize("cdn", [False, True])
@pytest.mark.parametrize("mismatch", ["market_owner", "installation"])
@pytest.mark.unit
def test_foreign_app_grant_cannot_configure_or_publish(tmp_path, private_key, cdn, mismatch):
    async def run():
        request, user, other, remote, aid = await approved_app_case(tmp_path, private_key, cdn=cdn)
        store = request.app.state.store
        core = store.update_user_role(user["id"], "core_admin")
        await install(store, other, remote.raw, installation_id="41")
        subscriptions = CdnSubscriptions(store)
        before = await subscriptions.get("plugin")
        assert before is not None
        proof = dict(before["authorization"])
        other_grant = store.find_active_github_app_repo_for_user(other["id"], proof["repo"])
        assert other_grant is not None
        assert (
            other_grant["repo_external_id"] == proof["id"]
            and other_grant["installation_id"] == "41"
        )
        assert other["id"] != core["id"]
        if mismatch == "market_owner":
            store.state["plugins"][0]["owner_user_id"] = other["id"]
            proof["plugin_owner_user_id"] = other["id"]
            error = "github_app_owner_mismatch"
        else:
            proof["installation_id"] = other_grant["installation_id"]
            error = "github_app_authorization_changed"
        plugin = store.get_plugin("plugin")
        assert plugin is not None
        with pytest.raises(HTTPException) as denied:
            await subscriptions.configure("plugin", enabled=True, actor=core, authorization=proof)
        assert (denied.value.status_code, _error_code(denied.value.detail)) == (403, error)
        assert await subscriptions.get("plugin") == before and store.get_plugin("plugin") == plugin

        # Older subscriptions and approved artifacts can already contain the mismatched snapshot.
        subscriptions.rows["plugin"]["authorization"] = proof
        repository = request.app.state.artifact_runtime.repository
        assert repository is not None
        artifact = repository.artifacts[aid]
        saved = artifact["submitted_by_snapshot"]["repository_authorization"]
        saved.update(
            plugin_owner_user_id=proof["plugin_owner_user_id"],
            installation_id=proof["installation_id"],
        )
        with pytest.raises(HTTPException) as subscription_denied:
            subscription = await subscriptions.get("plugin")
            assert subscription is not None
            await verify_subscription(
                store,
                plugin,
                subscription,
                no_pat,
                settings=request.app.state.settings,
                installation_repository_loader=no_pat,
            )
        assert (
            subscription_denied.value.status_code,
            _error_code(subscription_denied.value.detail),
        ) == (403, error)
        with pytest.raises(HTTPException) as publication_denied:
            await verify_publication_access(
                request, aid, site_repository_loader=no_pat, oauth_repository_loader=no_pat
            )
        assert (
            publication_denied.value.status_code,
            _error_code(publication_denied.value.detail),
        ) == (
            403,
            error,
        )
        assert not remote.calls

    asyncio.run(run())


@pytest.mark.parametrize("cdn", [False, True])
@pytest.mark.unit
def test_explicit_app_loader_replaces_only_the_upstream_read(tmp_path, private_key, cdn):
    async def run():
        request, user, reviewer, remote, aid = await approved_app_case(
            tmp_path, private_key, cdn=cdn
        )
        store = request.app.state.store
        raw = remote.raw
        url = "https://github.com/" + raw["full_name"]
        loader_calls: list[str] = []
        loader_result: dict[str, Any] = raw

        async def loader(repo_url: str) -> dict[str, Any]:
            loader_calls.append(repo_url)
            return loader_result

        async def publish():
            return await verify_publication_access(
                request, aid, site_repository_loader=loader, oauth_repository_loader=no_pat
            )

        result = await publish()
        assert result["owner_user_id"] == user["id"]
        assert loader_calls == [url]
        for repository_patch in (
            {"id": 90},
            {"owner": {"id": 900}},
            {"full_name": "other/astrbot_plugin_demo"},
            {"private": True},
            {"private": None},
            {"archived": True},
            {"archived": None},
            {"disabled": True},
        ):
            loader_result = {**raw, **repository_patch}
            with pytest.raises(HTTPException) as invalid:
                await publish()
            assert (invalid.value.status_code, _error_code(invalid.value.detail)) == (
                403,
                "github_app_authorization_changed",
            )
        assert not remote.calls
        binding = store.get_active_git_repository_binding(url)
        assert binding is not None
        store.revoke_git_repository_binding(binding["id"], revoked_by=reviewer["id"])
        new = await require_repository_access(request, user, url)
        assert new["binding_generation"] > binding["binding_generation"]
        remote.calls.clear()
        loader_result = raw
        with pytest.raises(HTTPException) as stale:
            await publish()
        assert (stale.value.status_code, _error_code(stale.value.detail)) == (
            403,
            "git_binding_changed",
        )
        assert not remote.calls

    asyncio.run(run())


@pytest.mark.parametrize("revoke", [False, True])
@pytest.mark.integration
def test_author_rereview_and_review_claim_postgres(tmp_path, private_key, revoke):
    async def run():
        async with market(tmp_path) as m:
            origin, target = await m.add(bind=False, source_type="github")
            raw = repo(
                id=origin.repository_id,
                name=origin.name,
                full_name="alice/" + origin.name,
                owner={"id": origin.owner_id, "login": "alice", "type": "User"},
            )
            owner = await m.store.create_email_user(
                username="emailowner", email="owner@example.test", password_hash="hash"
            )
            await m.db.execute(
                "UPDATE market_plugins SET owner_user_id=$1, owner_github_login='' WHERE id='plugin-20'",
                owner["id"],
            )
            await m.db.execute(
                "UPDATE plugin_artifacts SET submitted_by=$1 WHERE id=$2", owner["id"], target
            )
            remote = Github(raw)
            request = request_for(m.store, app_settings(m.settings, private_key), remote, m.repo)
            await install(m.store, owner, raw)
            proof = await require_repository_access(request, owner, origin.repo)
            await CdnSubscriptions(m.store).configure(
                "plugin-20", enabled=True, actor=owner, authorization=proof
            )
            plugin = await m.store.get_plugin("plugin-20")
            assert plugin is not None
            subscriptions = CdnSubscriptions(m.store)
            await subscriptions.queue_version(
                plugin,
                ReviewSource(
                    origin.repo,
                    "default_branch",
                    "trunk",
                    origin.head,
                    repo_external_id=str(origin.repository_id),
                ),
            )
            request.app.state.artifact_runtime.available = True
            request.app.state.artifact_runtime.service = m.service
            remote.members.clear()
            assert await process_cdn_reviews(request.app, repository_loader=no_pat, limit=1) == 1
            failed = await subscriptions.get(plugin["id"])
            assert failed is not None
            assert (failed["state"], failed["last_error_code"]) == (
                "blocked",
                "github_app_installation_forbidden",
            )
            assert not origin.downloads
            remote.members = [raw]
            pool = m.store.pool
            assert pool is not None
            async with pool.acquire() as db, db.transaction():
                await CdnSubscriptions.lock_binding(db, failed["authorization"], origin.repo)
                for statement in (
                    "SELECT * FROM market_github_app_installations WHERE installation_id='40' FOR UPDATE NOWAIT",
                    "SELECT * FROM market_github_app_installation_repos WHERE installation_id='40' FOR UPDATE NOWAIT",
                    "SELECT * FROM market_git_repository_bindings WHERE installation_id='40' FOR UPDATE NOWAIT",
                ):
                    with pytest.raises(asyncpg.LockNotAvailableError):
                        async with m.db.transaction():
                            await m.db.fetch(statement)
            if revoke:

                async def revoke_on_download():
                    await m.store.revoke_github_app_installation("40")

                origin.on_download = revoke_on_download
            origin.archive = origin.zip("v2.0.0", source="VERSION = 2\n")
            remote.calls.clear()
            other_owner_user = await m.store.get_user_by_id("owner-1")
            assert other_owner_user is not None
            with pytest.raises(HTTPException) as other_owner:
                await request_author_rereview(request, m.service, other_owner_user, target, uuid4())
            assert _error_code(other_owner.value.detail) == "plugin_owner_required"
            if revoke:
                with pytest.raises(HTTPException) as denied:
                    await request_author_rereview(request, m.service, owner, target, uuid4())
                assert _error_code(denied.value.detail) in {
                    "github_app_authorization_changed",
                    "git_binding_changed",
                }
                failed_artifact = await m.repo.get_artifact(target)
                assert failed_artifact is not None
                assert failed_artifact["review_status"] == "processing_failed"
                assert (
                    await m.db.fetchval(
                        "SELECT count(*) FROM plugin_artifacts WHERE supersedes_artifact_id=$1",
                        target,
                    )
                    == 0
                )
            else:
                result = await request_author_rereview(request, m.service, owner, target, uuid4())
                candidate = await m.repo.get_artifact(result["artifact_id"])
                assert candidate is not None
                assert (
                    result["outcome"] == "new_candidate"
                    and candidate["archive_sha256"] == hashlib.sha256(origin.archive).hexdigest()
                )
                saved = candidate["submitted_by_snapshot"]["repository_authorization"]
                assert (
                    saved["installation_id"] == "40"
                    and saved["binding_generation"] == proof["binding_generation"]
                )
            assert origin.downloads == 1 and "/installation/repositories" in remote.calls

    asyncio.run(run())
