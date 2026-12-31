import asyncio
import json
from collections.abc import AsyncIterator, Callable
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.types import Scope

from app.config import Settings, load_settings
from app.github_authorization import (
    GithubRepositoryAccess,
    authorization_reference,
    oauth_cipher,
    revoke_github_identity_authorizations,
    save_authorization,
    verify_publication_access,
)
import app.main as main_module
from app.store import InMemoryMarketStore, PgRedisMarketStore

pytestmark = pytest.mark.unit

Record = dict[str, Any]


def _error_detail(exc: HTTPException) -> dict[str, Any]:
    if not isinstance(exc.detail, dict):
        raise AssertionError("HTTPException detail must be a dict")
    return exc.detail


def settings(tmp_path: Path) -> Settings:
    return load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "missing.env"),
            "GITHUB_CLIENT_SECRET": "server-only-oauth-secret",
            "OAUTH_CREDENTIAL_KEY": "test-oauth-credential-master-key-01",
        }
    )


def repo(**patch: object) -> Record:
    return {
        "id": 21,
        "name": "astrbot_plugin_demo",
        "full_name": "my-org/astrbot_plugin_demo",
        "owner": {"id": 10, "login": "my-org", "type": "Organization"},
        "private": False,
        "archived": False,
        "permissions": {"push": True},
        **patch,
    }


async def authorized(tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response]):
    store = InMemoryMarketStore()
    user = store.upsert_github_user({"id": "1", "login": "alice", "name": "Alice"})
    session = store.create_session(user["id"])
    cfg = settings(tmp_path)
    await save_authorization(
        store, cfg, session["token"], user["id"], "1", "alice", "user-oauth-token"
    )
    reference = authorization_reference(session["token"])
    access = GithubRepositoryAccess(
        store, cfg, user, reference, transport=httpx.MockTransport(handler)
    )
    return store, cfg, user, session, access


def test_repository_list_filters_permissions_and_preserves_pagination(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer user-oauth-token"
        if request.url.path.startswith("/user/memberships/"):
            return httpx.Response(
                200, json={"state": "active", "role": "member", "organization": {"id": 10}}
            )
        assert request.url.params["visibility"] == "public"
        return httpx.Response(
            200,
            json=[
                repo(),
                repo(id=22, private=True),
                repo(id=23, archived=True),
                repo(id=24, name="other"),
                repo(id=25, permissions={"pull": True}),
            ],
            headers={"link": '<https://api.github.com/user/repos?page=2>; rel="next"'},
        )

    async def run():
        *_, access = await authorized(tmp_path, handler)
        result = await access.list_repositories(1)
        assert [item["id"] for item in result["items"]] == ["21"]
        assert result["next_page"] == 2
        assert "user-oauth-token" not in json.dumps(result)

    asyncio.run(run())


def test_org_owner_fallback_and_removed_repository_permission(tmp_path):
    role = "admin"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/user/memberships/"):
            return httpx.Response(
                200, json={"state": "active", "role": role, "organization": {"id": 10}}
            )
        return httpx.Response(200, json=repo(permissions={"pull": True}))

    async def run():
        nonlocal role
        store, cfg, user, _, access = await authorized(tmp_path, handler)
        assert (await access.verify("https://github.com/my-org/astrbot_plugin_demo"))["id"] == "21"
        role = "member"
        current = GithubRepositoryAccess(
            store, cfg, user, access.reference, transport=httpx.MockTransport(handler)
        )
        with pytest.raises(HTTPException) as denied:
            await current.verify("https://github.com/my-org/astrbot_plugin_demo")
        assert denied.value.status_code == 403

    asyncio.run(run())


def test_oauth_is_encrypted_revocable_and_falls_back_to_persistent_credential(tmp_path):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401, json={})

    async def run():
        store, cfg, user, session, access = await authorized(tmp_path, handler)
        ciphertext = store.get_github_authorization(access.reference)
        assert ciphertext is not None
        assert "user-oauth-token" not in ciphertext
        identity = store.list_oauth_identities(user["id"])[0]
        assert store.get_oauth_credential(identity["credential_ref"]) is not None

        with pytest.raises(HTTPException) as error:
            await access.verify("https://github.com/my-org/astrbot_plugin_demo")
        assert error.value.status_code == 409
        assert _error_detail(error.value)["code"] == "github_authorization_required"
        assert _error_detail(error.value)["error"] == "GitHub 授权已失效，请重新连接"
        assert store.get_github_authorization(access.reference) is None
        assert store.get_oauth_credential(identity["credential_ref"]) is None
        assert store.list_oauth_identities(user["id"])[0]["rotation_status"] == "reauth_required"
        assert len(calls) == 1

        # After 401 invalidation, subsequent calls fail without hitting GitHub or site-token fallback.
        with pytest.raises(HTTPException) as after_401:
            await GithubRepositoryAccess(
                store, cfg, user, access.reference, transport=httpx.MockTransport(handler)
            ).verify("https://github.com/my-org/astrbot_plugin_demo")
        assert after_401.value.status_code == 409
        assert _error_detail(after_401.value)["code"] == "github_authorization_required"
        assert _error_detail(after_401.value)["error"] == "GitHub 授权已失效，请重新连接"
        assert len(calls) == 1

        await save_authorization(
            store, cfg, session["token"], user["id"], "1", "alice", "user-oauth-token"
        )
        store.revoke_session(session["token"])
        assert store.get_github_authorization(access.reference) is None
        expired = (
            oauth_cipher(cfg.oauth_credential_key)
            .encrypt_at_time(
                json.dumps(
                    {"user_id": user["id"], "github_id": "1", "access_token": "expired"}
                ).encode(),
                1,
            )
            .decode()
        )
        store.set_github_authorization(access.reference, expired, 300)
        # Expired Redis cache cleans up and falls back to the persistent CredentialStore entry.
        recovered = await GithubRepositoryAccess(store, cfg, user, access.reference).credential()
        assert recovered["access_token"] == "user-oauth-token"
        assert store.get_github_authorization(access.reference) is None

        # Without a persistent credential, an expired Redis cache fails with 409.
        ref = store.list_oauth_identities(user["id"])[0]["credential_ref"]
        store.delete_oauth_credential(ref)
        store.set_github_authorization(access.reference, expired, 300)
        with pytest.raises(HTTPException) as missing:
            await GithubRepositoryAccess(store, cfg, user, access.reference).credential()
        assert missing.value.status_code == 409
        assert _error_detail(missing.value)["code"] == "github_authorization_required"
        assert _error_detail(missing.value)["error"] == "GitHub 授权已失效，请重新连接"

    asyncio.run(run())


def test_github_401_does_not_revoke_newer_rotated_persistent_credential(tmp_path):
    async def run():
        store, cfg, user, session, access = await authorized(
            tmp_path, lambda request: httpx.Response(401, json={})
        )
        # Load the stale token into this request's access instance, then simulate a newer login.
        stale = await access.credential()
        assert stale["access_token"] == "user-oauth-token"
        new_session = store.create_session(user["id"])
        await save_authorization(
            store, cfg, new_session["token"], user["id"], "1", "alice", "fresh-oauth-token"
        )

        with pytest.raises(HTTPException) as exc_info:
            await access.verify("https://github.com/my-org/astrbot_plugin_demo")
        assert exc_info.value.status_code == 409

        # The newer persistent credential remains intact for future requests.
        store.delete_github_authorization(authorization_reference(new_session["token"]))
        fresh = await GithubRepositoryAccess(
            store, cfg, user, authorization_reference(new_session["token"])
        ).credential()
        assert fresh["access_token"] == "fresh-oauth-token"

    asyncio.run(run())


def test_github_401_preserves_undecryptable_persistent_credential(tmp_path):
    async def run():
        store, cfg, user, session, access = await authorized(
            tmp_path, lambda request: httpx.Response(401, json={})
        )
        identity = store.list_oauth_identities(user["id"])[0]
        cred_ref = identity["credential_ref"]
        # Pre-load cached credential, then corrupt the stored ciphertext (e.g. rotated master key).
        assert (await access.credential())["access_token"] == "user-oauth-token"
        store.upsert_oauth_credential(
            cred_ref,
            user_id=user["id"],
            provider="github",
            ciphertext="not-a-valid-fernet-token",
        )

        with pytest.raises(HTTPException) as exc_info:
            await access.verify("https://github.com/my-org/astrbot_plugin_demo")
        assert exc_info.value.status_code == 503
        assert _error_detail(exc_info.value)["code"] == "oauth_credential_decrypt_failed"
        preserved = store.get_oauth_credential(cred_ref)
        assert preserved is not None
        assert preserved["ciphertext"] == "not-a-valid-fernet-token"
        assert store.list_oauth_identities(user["id"])[0]["rotation_status"] == "active"

    asyncio.run(run())


def test_github_401_atomic_invalidation_preserves_concurrent_login(tmp_path):
    async def run():
        store, cfg, user, session, access = await authorized(
            tmp_path, lambda request: httpx.Response(401, json={})
        )
        identity = store.list_oauth_identities(user["id"])[0]
        cred_ref = identity["credential_ref"]
        assert (await access.credential())["access_token"] == "user-oauth-token"

        original_invalidate = store.invalidate_oauth_credential
        rotated_once = False

        async def racing_invalidate(
            identity_id: str,
            ref: str,
            *,
            expected_ciphertext: str,
            rotation_status: str = "reauth_required",
        ) -> bool:
            nonlocal rotated_once
            if not rotated_once:
                rotated_once = True
                # Simulate a concurrent GitHub login overwriting the same credential_ref
                # after the rejected token was compared but before deletion runs.
                new_session = store.create_session(user["id"])
                await save_authorization(
                    store, cfg, new_session["token"], user["id"], "1", "alice", "fresh-oauth-token"
                )
            return original_invalidate(
                identity_id,
                ref,
                expected_ciphertext=expected_ciphertext,
                rotation_status=rotation_status,
            )

        with patch.object(store, "invalidate_oauth_credential", new=racing_invalidate):
            with pytest.raises(HTTPException) as exc_info:
                await access.verify("https://github.com/my-org/astrbot_plugin_demo")
        assert exc_info.value.status_code == 409
        assert rotated_once is True
        assert store.get_oauth_credential(cred_ref) is not None
        assert store.list_oauth_identities(user["id"])[0]["rotation_status"] == "active"

        # Subsequent request with expired Redis cache recovers the fresh persistent credential.
        fresh_access = GithubRepositoryAccess(store, cfg, user, "expired-session-ref")
        recovered = await fresh_access.credential()
        assert recovered["access_token"] == "fresh-oauth-token"

    asyncio.run(run())


def test_github_409_message_distinguishes_unbound_vs_expired_user(tmp_path):
    async def run():
        store = InMemoryMarketStore()
        cfg = settings(tmp_path)
        email_user = store.create_email_user(
            username="bob",
            email="bob@example.com",
            password_hash="hash",
        )
        session = store.create_session(email_user["id"])
        with pytest.raises(HTTPException) as unbound:
            await GithubRepositoryAccess(
                store, cfg, email_user, authorization_reference(session["token"])
            ).credential()
        assert unbound.value.status_code == 409
        assert _error_detail(unbound.value)["code"] == "github_authorization_required"
        assert _error_detail(unbound.value)["error"] == "请先连接 GitHub 账号后再操作"

    asyncio.run(run())


def test_repository_change_and_cross_origin_redirect_are_not_accepted(tmp_path):
    async def run():
        *_, access = await authorized(
            tmp_path, lambda request: httpx.Response(200, json=repo(id=99))
        )
        with pytest.raises(HTTPException) as changed:
            await access.verify("https://github.com/my-org/astrbot_plugin_demo", "21")
        assert changed.value.status_code == 409
        calls: list[httpx.Request] = []

        def redirect(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(302, headers={"location": "https://untrusted.example/repo"})

        *_, access = await authorized(tmp_path, redirect)
        with pytest.raises(HTTPException):
            await access.verify("https://github.com/my-org/astrbot_plugin_demo")
        assert len(calls) == 1

    asyncio.run(run())


def test_repository_endpoint_is_private_and_requires_reconnection_for_old_sessions(tmp_path):
    store = InMemoryMarketStore()
    cfg = settings(tmp_path)
    client = TestClient(main_module.create_app(cfg, store))
    assert client.get("/v1/me/github/repositories").status_code == 401
    user = store.upsert_github_user({"id": "1", "login": "alice"})
    session = store.create_session(user["id"])
    client.cookies.set(cfg.session_cookie_name, session["token"])
    response = client.get("/v1/me/github/repositories")
    assert response.status_code == 409
    assert response.json()["code"] == "github_authorization_required"
    assert response.headers["cache-control"] == "private, no-store"
    internal = client.post("/v1/internal/artifacts/fake/authorize-publication")
    assert internal.status_code == 403
    assert internal.headers["cache-control"] == "private, no-store"


def test_publication_rechecks_identity_and_can_use_a_new_authorization(tmp_path):
    current_repo = repo()

    async def run():
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=current_repo)

        store, cfg, user, session, access = await authorized(tmp_path, handler)
        proof = await access.verify("https://github.com/my-org/astrbot_plugin_demo")
        proof["plugin_owner_user_id"] = user["id"]
        store.state["plugins"].append(
            {"id": "plugin-1", "repo": proof["repo"], "owner_user_id": user["id"]}
        )
        artifact: Record = {
            "id": "a1",
            "plugin_id": "plugin-1",
            "submitted_by": user["id"],
            "archive_sha256": "a" * 64,
            "submitted_by_snapshot": {"repository_authorization": proof},
        }

        async def get_artifact(_artifact_id: str) -> Record:
            return deepcopy(artifact)

        app = Starlette()
        app.state.store = store
        app.state.settings = cfg
        app.state.artifact_runtime = SimpleNamespace(
            repository=SimpleNamespace(get_artifact=get_artifact)
        )
        app.state.github_access_factory = lambda *args: GithubRepositoryAccess(
            *args, transport=httpx.MockTransport(handler)
        )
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
        request = Request(scope)
        assert (await verify_publication_access(request, "a1"))["artifact_id"] == "a1"
        # Session logout still allows publication via persistent GitHub credential.
        store.revoke_session(session["token"])
        assert (await verify_publication_access(request, "a1"))["artifact_id"] == "a1"
        # Deleting the persistent credential blocks publication until re-authorized.
        identity = store.list_oauth_identities(user["id"])[0]
        store.delete_oauth_credential(identity["credential_ref"])
        with pytest.raises(HTTPException):
            await verify_publication_access(request, "a1")
        new_session = store.create_session(user["id"])
        await save_authorization(
            store, cfg, new_session["token"], user["id"], "1", "alice", "user-oauth-token"
        )
        assert (await verify_publication_access(request, "a1"))["artifact_id"] == "a1"
        owner = current_repo["owner"]
        assert isinstance(owner, dict)
        owner["id"] = 90
        with pytest.raises(HTTPException):
            await verify_publication_access(request, "a1")

    asyncio.run(run())


def test_oauth_callback_keeps_credentials_server_side_and_returns_to_submit(tmp_path, monkeypatch):
    cfg = settings(tmp_path).with_updates(
        github_login_enabled=True, github_client_id="client", web_url="https://market.example"
    )
    store = InMemoryMarketStore()

    async def exchange(*_args: object) -> str:
        return "callback-user-token"

    async def profile(*_args: object) -> Record:
        return {"id": 1, "login": "alice"}

    monkeypatch.setattr(main_module, "exchange_github_code", exchange)
    monkeypatch.setattr(main_module, "fetch_github_profile", profile)
    client = TestClient(main_module.create_app(cfg, store))
    client.get("/v1/auth/github/login?next=/submit", follow_redirects=False)
    state = client.cookies[cfg.oauth_state_cookie_name]
    response = client.get(
        "/v1/auth/github/callback", params={"code": "code", "state": state}, follow_redirects=False
    )
    assert response.headers["location"] == "https://market.example/submit"
    assert "callback-user-token" not in str(response.headers)
    assert "callback-user-token" not in client.get("/v1/me").text
    reference = authorization_reference(client.cookies[cfg.session_cookie_name])
    assert store.get_github_authorization(reference)
    client.post("/v1/auth/logout")
    assert store.get_github_authorization(reference) is None


def test_submit_rechecks_permission_instead_of_trusting_a_previously_loaded_list(tmp_path):
    permitted = True

    def handler(request: httpx.Request) -> httpx.Response:
        item = repo(permissions={"push": permitted})
        if request.url.path == "/user/repos":
            return httpx.Response(200, json=[item])
        if request.url.path.startswith("/user/memberships/"):
            return httpx.Response(
                200, json={"state": "active", "role": "member", "organization": {"id": 10}}
            )
        return httpx.Response(200, json=item)

    store, cfg, _, session, _ = asyncio.run(authorized(tmp_path, handler))
    app = main_module.create_app(cfg, store)
    app.state.github_access_factory = lambda *args: GithubRepositoryAccess(
        *args, transport=httpx.MockTransport(handler)
    )
    client = TestClient(app)
    client.cookies.set(cfg.session_cookie_name, session["token"])
    assert client.get("/v1/me/github/repositories").json()["items"]
    permitted = False
    response = client.post(
        "/v1/plugins/submissions",
        json={
            "name": "astrbot_plugin_demo",
            "repo": "https://github.com/my-org/astrbot_plugin_demo",
            "repository_id": "21",
            "author": "alice",
            "desc": "Demo",
        },
    )
    assert response.status_code == 403
    assert response.json()["code"] == "github_repository_permission_required"


def test_revoked_organization_member_cannot_repoint_existing_listing_to_a_personal_repo(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/user/memberships/"):
            return httpx.Response(
                200, json={"state": "active", "role": "member", "organization": {"id": 10}}
            )
        if "/repos/alice/" in request.url.path:
            return httpx.Response(
                200,
                json=repo(
                    id=30,
                    full_name="alice/astrbot_plugin_demo",
                    owner={"id": 1, "login": "alice", "type": "User"},
                ),
            )
        return httpx.Response(200, json=repo(permissions={"pull": True}))

    store, cfg, user, session, _ = asyncio.run(authorized(tmp_path, handler))
    store.state["plugins"].append(
        {
            "id": "astrbot_plugin_demo",
            "name": "astrbot_plugin_demo",
            "repo": "https://github.com/my-org/astrbot_plugin_demo",
            "owner_user_id": user["id"],
            "status": "listed",
        }
    )
    app = main_module.create_app(cfg, store)
    app.state.github_access_factory = lambda *args: GithubRepositoryAccess(
        *args, transport=httpx.MockTransport(handler)
    )
    client = TestClient(app)
    client.cookies.set(cfg.session_cookie_name, session["token"])
    response = client.patch(
        "/v1/plugins/astrbot_plugin_demo",
        json={"repo": "https://github.com/alice/astrbot_plugin_demo", "desc": "changed"},
    )
    assert response.status_code == 403
    plugin = store.get_plugin("astrbot_plugin_demo")
    assert plugin is not None
    assert plugin["repo"].startswith("https://github.com/my-org/")


def test_revoking_one_github_identity_preserves_other_credentials(tmp_path):
    async def run():
        store = InMemoryMarketStore()
        cfg = settings(tmp_path)
        user = store.upsert_github_user({"id": "111", "login": "first_gh"})
        first_identity = store.list_oauth_identities(user["id"])[0]
        store.upsert_oauth_identity(
            user["id"],
            provider="github",
            instance_url="https://github.com",
            provider_user_id="222",
            provider_login="second_gh",
            provider_email="second@example.com",
        )
        user["github_id"] = "222"
        user["github_login"] = "second_gh"
        user["github_email"] = "second@example.com"
        first_session = store.create_session(user["id"])
        second_session = store.create_session(user["id"])
        await save_authorization(
            store, cfg, first_session["token"], user["id"], "111", "first_gh", "token-1"
        )
        await save_authorization(
            store, cfg, second_session["token"], user["id"], "222", "second_gh", "token-2"
        )
        first_reference = authorization_reference(first_session["token"])
        second_reference = authorization_reference(second_session["token"])

        first_cred_ref = next(
            item["credential_ref"]
            for item in store.list_oauth_identities(user["id"])
            if item["id"] == first_identity["id"]
        )
        second_identity = next(
            item
            for item in store.list_oauth_identities(user["id"])
            if item["id"] != first_identity["id"]
        )

        revoked = store.revoke_oauth_identity(user["id"], first_identity["id"])
        assert revoked is not None
        deleted = await revoke_github_identity_authorizations(store, cfg, user["id"], "111")
        assert deleted == 1
        assert user["github_id"] == "222"
        assert user["github_login"] == "second_gh"
        assert user["github_email"] == "second@example.com"
        assert store.get_github_authorization(first_reference) is None
        assert store.get_oauth_credential(first_cred_ref) is None
        assert store.get_latest_github_authorization(user["id"]) == second_reference
        credential = await GithubRepositoryAccess(store, cfg, user, second_reference).credential()
        assert credential["access_token"] == "token-2"
        # Revoking the first identity removes token-1 and falls back to the remaining active identity.
        fallback = await GithubRepositoryAccess(store, cfg, user, first_reference).credential()
        assert fallback["access_token"] == "token-2"
        assert fallback["github_id"] == "222"

        # Revoking the remaining GitHub identity blocks access with 409.
        assert store.revoke_oauth_identity(user["id"], second_identity["id"]) is not None
        await revoke_github_identity_authorizations(store, cfg, user["id"], "222")
        with pytest.raises(HTTPException) as denied:
            await GithubRepositoryAccess(store, cfg, user, first_reference).credential()
        assert denied.value.status_code == 409
        assert _error_detail(denied.value)["error"] == "请先连接 GitHub 账号后再操作"

    asyncio.run(run())


def test_pg_redis_unbind_scans_sessions_and_deletes_only_revoked_identity(tmp_path):
    class FakeRedis:
        def __init__(self, sessions: dict[str, str]) -> None:
            self.data = dict(sessions)

        async def scan_iter(self, match: str, count: int) -> AsyncIterator[str]:
            prefix = match.removesuffix("*")
            for key in list(self.data):
                if key.startswith(prefix):
                    yield key

        async def get(self, key: str) -> str | None:
            return self.data.get(key)

        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            self.data[key] = value

        async def delete(self, key: str) -> int:
            return int(self.data.pop(key, None) is not None)

    async def run():
        sessions = {
            "astrbot_market:session:session-1": json.dumps(
                {"token": "session-1", "user_id": "user-1"}
            ),
            "astrbot_market:session:session-2": json.dumps(
                {"token": "session-2", "user_id": "user-1"}
            ),
            "astrbot_market:session:other-user": json.dumps(
                {"token": "other-user", "user_id": "user-2"}
            ),
        }
        store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
        with patch.object(store, "redis", new=FakeRedis(sessions)):
            cfg = settings(tmp_path)
            await save_authorization(
                store, cfg, "session-1", "user-1", "111", "first_gh", "token-1"
            )
            await save_authorization(
                store, cfg, "session-2", "user-1", "222", "second_gh", "token-2"
            )
            first_reference = authorization_reference("session-1")
            second_reference = authorization_reference("session-2")

            deleted = await revoke_github_identity_authorizations(store, cfg, "user-1", "111")
            assert deleted == 1
            assert await store.get_github_authorization(first_reference) is None
            assert await store.get_github_authorization(second_reference) is not None
            assert await store.get_latest_github_authorization("user-1") == second_reference

    asyncio.run(run())


def test_legacy_store_credential_uses_shared_github_fields(tmp_path):
    async def run():
        backing = InMemoryMarketStore()
        user = backing.upsert_github_user({"id": "1", "login": "alice"})
        session = backing.create_session(user["id"])
        legacy = SimpleNamespace(
            get_github_authorization=backing.get_github_authorization,
            set_github_authorization=backing.set_github_authorization,
            delete_github_authorization=backing.delete_github_authorization,
            get_latest_github_authorization=backing.get_latest_github_authorization,
            set_latest_github_authorization=backing.set_latest_github_authorization,
        )
        cfg = settings(tmp_path)
        await save_authorization(
            legacy, cfg, session["token"], user["id"], "1", "alice", "legacy-token"
        )
        user["github_login"] = "renamed_alice"
        credential = await GithubRepositoryAccess(
            legacy, cfg, user, authorization_reference(session["token"])
        ).credential()
        assert credential["access_token"] == "legacy-token"

    asyncio.run(run())


def test_cdn_enable_succeeds_after_redis_github_cache_expires(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=repo())

    store, cfg, user, session, access = asyncio.run(authorized(tmp_path, handler))
    cfg = cfg.with_updates(github_metadata_sync_enabled=False)
    # Simulate 8-hour Redis cache expiry while persistent CredentialStore entry remains valid.
    store.delete_github_authorization(access.reference)
    store.state["plugins"].append(
        {
            "id": "astrbot_plugin_demo",
            "name": "astrbot_plugin_demo",
            "display_name": "Demo",
            "desc": "Demo plugin",
            "author": "alice",
            "repo": "https://github.com/my-org/astrbot_plugin_demo",
            "owner_user_id": user["id"],
            "owner_github_login": "alice",
            "status": "listed",
            "cdn_enabled": False,
        }
    )
    app = main_module.create_app(cfg, store)
    app.state.github_access_factory = lambda *args: GithubRepositoryAccess(
        *args, transport=httpx.MockTransport(handler)
    )
    app.state.artifact_runtime = SimpleNamespace(available=True, service=object())
    client = TestClient(app)
    client.cookies.set(cfg.session_cookie_name, session["token"])

    response = client.patch("/v1/plugins/astrbot_plugin_demo/cdn", json={"enabled": True})
    assert response.status_code == 200
    assert response.json()["cdn_enabled"] is True
