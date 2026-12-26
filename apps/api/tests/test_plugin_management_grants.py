"""Plugin management delegation grants across stores, routes, CDN proofs and review guards."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import github_app as github
from app.artifacts.models import ArtifactStateError
from app.artifacts.review_source import ReviewSource
from app.artifacts.service import ArtifactService
from app.auth import (
    PluginManagementAccess,
    has_active_plugin_management_grant,
    resolve_plugin_management_access,
)
from app.cdn import CdnSubscriptions, process_cdn_reviews, verify_subscription
from app.config import load_settings
from app.github_authorization import (
    GithubRepositoryAccess,
    require_plugin_repository_access,
    save_authorization,
    verify_publication_access,
)
from app.main import create_app
from app.plugin_grant_pg_store import PostgresPluginGrantStore
from app.plugin_grant_store import MemoryPluginGrantStore
from app.store import InMemoryMarketStore, LocalFileMarketStore, PgRedisMarketStore
from github_access_helpers import install_github_access_double
from test_artifact_pipeline import plugin_zip
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from test_github_app_authorization import app_settings, install, request_for
from test_github_app_authorization import Github as AppGithub
from test_github_authorization import repo as github_repo
from test_github_authorization import settings as oauth_settings

GRANTS = "/v1/me/plugin-grants"


@pytest.fixture(scope="module")
def private_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _make_store(kind: str, tmp_path, name: str = "market.json"):
    if kind == "local":
        store = LocalFileMarketStore(tmp_path / name)
        store.connect()
        return store
    return InMemoryMarketStore()


def _register(owner: dict, store, name: str = "astrbot_plugin_demo", login: str = "alice"):
    return store.register_plugin(
        owner,
        {
            "name": name,
            "display_name": name,
            "desc": "demo",
            "author": login,
            "repo": f"https://github.com/{login}/{name}",
        },
    )


@pytest.mark.parametrize("kind", ["memory", "local"])
def test_store_grant_lifecycle_persistence_rollback_and_transfer(tmp_path, kind):
    store = _make_store(kind, tmp_path)
    alice = store.upsert_github_user({"id": "alice", "login": "alice", "name": "Alice"})
    bob = store.upsert_github_user({"id": "bob", "login": "bob", "name": "Bob"})
    carol = store.upsert_github_user({"id": "carol", "login": "carol"})
    p1 = _register(alice, store, "astrbot_plugin_one")
    p2 = _register(alice, store, "astrbot_plugin_two")
    p3 = _register(carol, store, "astrbot_plugin_three", login="carol")

    with pytest.raises(HTTPException) as self_invite:
        store.create_plugin_management_grant(alice["id"], alice["id"], "all_future", [])
    assert self_invite.value.status_code == 400
    assert self_invite.value.detail["code"] == "plugin_grant_self_invite"

    with pytest.raises(HTTPException) as empty_selected:
        store.create_plugin_management_grant(alice["id"], bob["id"], "selected", [])
    assert empty_selected.value.detail["code"] == "plugin_grant_plugins_required"

    with pytest.raises(HTTPException) as foreign_plugin:
        store.create_plugin_management_grant(alice["id"], bob["id"], "selected", [p3["id"]])
    assert foreign_plugin.value.detail["code"] == "plugin_grant_invalid_plugins"

    grant = store.create_plugin_management_grant(
        alice["id"], bob["id"], "selected", [p1["id"]], note="帮忙维护"
    )
    assert grant["status"] == "pending"
    assert grant["note"] == "帮忙维护"
    ttl = datetime.fromisoformat(
        grant["expires_at"].replace("Z", "+00:00")
    ) - datetime.fromisoformat(grant["invited_at"].replace("Z", "+00:00"))
    assert timedelta(days=6, hours=23) < ttl <= timedelta(days=7)
    assert store.find_active_plugin_management_grant(bob["id"], plugin_id=p1["id"]) is None

    with pytest.raises(HTTPException) as duplicate:
        store.create_plugin_management_grant(alice["id"], bob["id"], "all_future", [])
    assert duplicate.value.status_code == 409
    assert duplicate.value.detail["code"] == "plugin_grant_conflict"

    updated = store.update_plugin_management_grant(
        grant["id"], alice["id"], scope="selected", plugin_ids=[p1["id"], p2["id"], p1["id"]]
    )
    assert updated["status"] == "pending"
    assert updated["plugin_ids"] == [p1["id"], p2["id"]]

    with pytest.raises(HTTPException) as wrong_actor:
        store.accept_plugin_management_grant(grant["id"], carol["id"])
    assert wrong_actor.value.status_code == 403

    active = store.accept_plugin_management_grant(grant["id"], bob["id"])
    assert active["status"] == "active" and active["accepted_at"]
    assert store.has_any_active_incoming_plugin_grant(bob["id"]) is True
    found = store.find_active_plugin_management_grant(
        bob["id"], owner_user_id=alice["id"], plugin_id=p1["id"]
    )
    assert found is not None and found["id"] == grant["id"]
    delegated = store.list_delegated_plugins_for_user(bob["id"])
    assert {item["id"] for item in delegated} == {p1["id"], p2["id"]}
    assert all(item["management_role"] == "collaborator" for item in delegated)

    if kind == "local":
        store.close()
        reloaded = LocalFileMarketStore(tmp_path / "market.json")
        reloaded.connect()
        persisted = reloaded.get_plugin_management_grant(grant["id"])
        assert persisted is not None and persisted["status"] == "active"
        assert persisted["plugin_ids"] == [p1["id"], p2["id"]]
        original_save = reloaded._save_locked
        pending = reloaded.create_plugin_management_grant(
            alice["id"], carol["id"], "all_future", []
        )

        def failing_save() -> None:
            raise OSError("disk full")

        reloaded._save_locked = failing_save  # type: ignore[method-assign]
        with pytest.raises(OSError, match="disk full"):
            reloaded.revoke_plugin_management_grant(pending["id"], alice["id"])
        reloaded._save_locked = original_save
        assert reloaded.get_plugin_management_grant(pending["id"])["status"] == "pending"
        reloaded.close()

    future_plugin = _register(alice, store, "astrbot_plugin_future")
    all_future = store.update_plugin_management_grant(
        grant["id"], alice["id"], scope="all_future", plugin_ids=[p1["id"]]
    )
    assert all_future["scope"] == "all_future" and all_future["plugin_ids"] == []
    assert (
        store.find_active_plugin_management_grant(bob["id"], plugin_id=future_plugin["id"])
        is not None
    )

    with pytest.raises(HTTPException) as clear_selected:
        store.update_plugin_management_grant(
            grant["id"], alice["id"], scope="selected", plugin_ids=[]
        )
    assert clear_selected.value.status_code == 400

    narrowed = store.update_plugin_management_grant(
        grant["id"], alice["id"], scope="selected", plugin_ids=[p2["id"]]
    )
    assert narrowed["status"] == "active"
    assert store.find_active_plugin_management_grant(bob["id"], plugin_id=p1["id"]) is None
    assert store.find_active_plugin_management_grant(bob["id"], plugin_id=p2["id"]) is not None

    left = store.leave_plugin_management_grant(grant["id"], bob["id"])
    assert left["status"] == "left" and left["ended_at"]
    assert store.has_any_active_incoming_plugin_grant(bob["id"]) is False

    expired_at = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    expired = store.create_plugin_management_grant(
        alice["id"], bob["id"], "all_future", [], expires_at=expired_at
    )
    assert store.get_plugin_management_grant(expired["id"])["status"] == "expired"
    with pytest.raises(HTTPException) as accept_expired:
        store.accept_plugin_management_grant(expired["id"], bob["id"])
    assert accept_expired.value.status_code == 409
    assert accept_expired.value.detail["code"] == "plugin_grant_expired"

    replacement = store.create_plugin_management_grant(
        alice["id"], bob["id"], "selected", [p1["id"]]
    )
    store.accept_plugin_management_grant(replacement["id"], bob["id"])
    store.get_plugin(p1["id"])["owner_user_id"] = carol["id"]
    assert store.find_active_plugin_management_grant(bob["id"], plugin_id=p1["id"]) is None
    assert store.list_delegated_plugins_for_user(bob["id"]) == []

    revoked = store.revoke_plugin_management_grant(replacement["id"], alice["id"])
    assert revoked["status"] == "revoked" and revoked["ended_at"]
    store.delete_user(bob["id"], carol["id"])
    assert store.get_plugin_management_grant(replacement["id"]) is None


class _FakeGrantTx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None


class _FakeGrantConnection:
    def __init__(self, *, live: bool = False, grant: dict | None = None) -> None:
        self.live = live
        self.grant = grant
        self.calls: list[tuple[str, tuple]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    def transaction(self):
        return _FakeGrantTx()

    async def execute(self, sql: str, *args):
        self.calls.append((" ".join(sql.split()), args))
        return "OK"

    async def executemany(self, sql: str, args):
        self.calls.append((" ".join(sql.split()), tuple(args)))
        return "OK"

    async def fetchval(self, sql: str, *args):
        self.calls.append((" ".join(sql.split()), args))
        if "SELECT id FROM market_users" in sql:
            return None
        if "SELECT true FROM plugin_management_grants" in sql:
            return self.live
        return None

    async def fetch(self, sql: str, *args):
        self.calls.append((" ".join(sql.split()), args))
        if "SELECT id FROM market_users" in sql:
            return [{"id": "alice"}, {"id": "bob"}]
        if "SELECT id FROM market_plugins WHERE owner_user_id" in sql:
            return [{"id": "p1"}]
        if "FROM plugin_management_grant_plugins" in sql:
            return [{"grant_id": "grant_1", "plugin_id": "p1"}]
        if "JOIN market_users ou" in sql:
            return [self.grant] if self.grant else []
        return []

    async def fetchrow(self, sql: str, *args):
        self.calls.append((" ".join(sql.split()), args))
        if "SELECT * FROM plugin_management_grants WHERE id=$1 FOR UPDATE" in sql:
            return self.grant
        if "INSERT INTO plugin_management_grants" in sql:
            return {"id": "grant_1"}
        if "JOIN market_users ou" in sql:
            return self.grant
        return None


def _pg_grant_row(**patch) -> dict:
    now = datetime.now(UTC)
    return {
        "id": "grant_1",
        "owner_user_id": "alice",
        "grantee_user_id": "bob",
        "scope": "selected",
        "status": "pending",
        "note": "",
        "invited_at": now,
        "expires_at": now + timedelta(days=7),
        "accepted_at": None,
        "ended_at": None,
        "updated_at": now,
        "owner_public_username": "alice",
        "owner_github_login": "alice",
        "owner_internal_username": "",
        "owner_github_name": "Alice",
        "owner_uploaded_avatar_url": "",
        "owner_avatar_url": "",
        "grantee_public_username": "bob",
        "grantee_github_login": "bob",
        "grantee_internal_username": "",
        "grantee_github_name": "Bob",
        "grantee_uploaded_avatar_url": "",
        "grantee_avatar_url": "",
        **patch,
    }


def test_postgres_plugin_grant_store_sql_and_mro_safety():
    private_pg = {
        name
        for name in vars(PostgresPluginGrantStore)
        if name.startswith("_") and not name.startswith("__")
    }
    assert private_pg
    assert private_pg.isdisjoint(vars(InMemoryMarketStore))
    assert private_pg.isdisjoint(vars(MemoryPluginGrantStore))
    assert issubclass(PgRedisMarketStore, PostgresPluginGrantStore)

    async def scenario() -> None:
        store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
        conn = _FakeGrantConnection(grant=_pg_grant_row())
        store.pool = SimpleNamespace(acquire=lambda: conn)  # type: ignore[assignment]
        created = await store.create_plugin_management_grant(
            "alice", "bob", "selected", ["p1"], "note"
        )
        assert created["id"] == "grant_1" and created["plugin_ids"] == ["p1"]
        sql_text = "\n".join(sql for sql, _ in conn.calls)
        assert "pg_advisory_xact_lock" in sql_text
        assert "INSERT INTO plugin_management_grants" in sql_text
        assert "INSERT INTO plugin_management_grant_plugins" in sql_text

        conflict_conn = _FakeGrantConnection(live=True)
        store.pool = SimpleNamespace(acquire=lambda: conflict_conn)  # type: ignore[assignment]
        with pytest.raises(HTTPException) as conflict:
            await store.create_plugin_management_grant("alice", "bob", "all_future", [])
        assert conflict.value.status_code == 409
        assert conflict.value.detail["code"] == "plugin_grant_conflict"

        expired_row = _pg_grant_row(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        expired_conn = _FakeGrantConnection(grant=expired_row)
        store.pool = SimpleNamespace(acquire=lambda: expired_conn)  # type: ignore[assignment]
        with pytest.raises(HTTPException) as expired:
            await store.accept_plugin_management_grant("grant_1", "bob")
        assert expired.value.detail["code"] == "plugin_grant_expired"
        assert any("SET status='expired'" in sql for sql, _ in expired_conn.calls)

        active_row = _pg_grant_row(status="active")
        active_conn = _FakeGrantConnection(grant=active_row)
        store.pool = SimpleNamespace(acquire=lambda: active_conn)  # type: ignore[assignment]
        updated = await store.update_plugin_management_grant(
            "grant_1", "alice", scope="selected", plugin_ids=["p1"]
        )
        assert updated["status"] == "active"
        assert any("FOR UPDATE" in sql for sql, _ in active_conn.calls)
        assert any("SET scope=$2, updated_at=now()" in sql for sql, _ in active_conn.calls)

    asyncio.run(scenario())


def _route_app(tmp_path, store=None, **overrides):
    cfg = load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "missing.env"),
            "ENABLE_DEV_AUTH": "true",
            "WEB_URL": "https://market.example.test",
            "EMAIL_PROVIDER": "disabled",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "PLUGIN_AUTO_APPROVE_ENABLED": "true",
            "DATABASE_URL": "postgresql://unused/market",
            "REDIS_URL": "redis://unused/0",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "artifacts"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "ARTIFACT_SUBMISSION_RPM": "0",
            **overrides,
        }
    )
    market_store = store or InMemoryMarketStore()
    app = create_app(cfg, market_store)
    return app, market_store


def _headers(login: str) -> dict[str, str]:
    return {"x-dev-github-login": login}


def _session_headers(app, store, user: dict) -> dict[str, str]:
    token = store.create_session(user["id"])["token"]
    return {"cookie": f"{app.state.settings.session_cookie_name}={token}"}


def _install_write_access_double(app, allowed_logins: set[str]) -> None:
    class RepositoryAccess:
        def __init__(self, store, settings, user, reference):
            self.user = user

        async def verify(self, repo: str, expected_repository_id: str = "") -> dict:
            owner = repo.rstrip("/").removesuffix(".git").rsplit("/", 2)[-2]
            if owner.lower() not in {name.lower() for name in allowed_logins}:
                raise HTTPException(403, "GitHub account lacks repository write access")
            return {
                "repo": repo,
                "id": expected_repository_id or "repo-fixture",
                "owner_id": "owner-fixture",
                "github_user_id": str(self.user.get("github_id") or self.user["id"]),
                "user_id": self.user["id"],
                "auth_reference": "fixture",
            }

    app.state.github_access_factory = RepositoryAccess


def _notifications(store, user_id: str) -> list[dict]:
    return store.list_notifications(user_id)


def test_invitation_routes_lifecycle_notifications_and_openapi(tmp_path):
    app, store = _route_app(tmp_path)
    alice = store.upsert_github_user({"id": "alice", "login": "alice", "name": "Alice"})
    bob = store.create_email_user(
        username="bob_internal", email="bob@example.test", password_hash="hash"
    )
    carol = store.upsert_github_user({"id": "carol", "login": "carol"})
    plugin = _register(alice, store)

    with TestClient(app) as client:
        anonymous = client.get("/openapi.json").json()
        assert GRANTS not in anonymous["paths"]

        created = client.post(
            GRANTS,
            headers=_headers("alice"),
            json={
                "grantee_username": "BOB_INTERNAL",
                "scope": "selected",
                "plugin_ids": [plugin["id"]],
                "note": "协助审核",
            },
        )
        assert created.status_code == 201, created.text
        grant = created.json()
        assert grant["grantee_user_id"] == bob["id"]
        assert grant["owner_username"] == "alice"
        assert grant["grantee_username"] == "bob_internal"
        assert grant["plugins"][0]["id"] == plugin["id"]
        assert grant["status"] == "pending"

        missing = client.post(
            GRANTS,
            headers=_headers("alice"),
            json={"grantee_username": "nobody", "scope": "all_future"},
        )
        assert missing.status_code == 404
        assert missing.json()["code"] == "user_not_found"

        bob_headers = _session_headers(app, store, bob)
        listed = client.get(GRANTS, headers=bob_headers).json()
        assert [item["id"] for item in listed["incoming"]] == [grant["id"]]
        assert listed["outgoing"] == []
        invite_notice = _notifications(store, bob["id"])[0]
        assert invite_notice["type"] == "plugin_grant_invited"
        assert invite_notice["metadata"]["action_path"] == (
            "/settings/personal?section=collaboration"
        )
        assert invite_notice["metadata"]["action_label"] == "协同管理"

        # Pending invitation grants no management power.
        assert client.get("/v1/me/plugins", headers=bob_headers).status_code == 403
        assert client.get("/v1/me/artifacts", headers=bob_headers).status_code == 403
        assert (
            client.patch(
                f"/v1/plugins/{plugin['id']}",
                headers=bob_headers,
                json={"display_name": "Nope"},
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/v1/plugins/{plugin['id']}/cdn",
                headers=bob_headers,
                json={"enabled": True},
            ).status_code
            == 403
        )
        assert (
            client.post(f"/v1/plugins/{plugin['id']}/unlist", headers=bob_headers).status_code
            == 403
        )

        # Ordinary user OpenAPI includes grant routes, while developer routes stay hidden.
        user_openapi = client.get("/openapi.json", headers=bob_headers).json()
        assert GRANTS in user_openapi["paths"]
        assert f"{GRANTS}/{{grant_id}}/accept" in user_openapi["paths"]
        assert "/v1/me/plugins" not in user_openapi["paths"]

        conflict = client.post(
            GRANTS,
            headers=_headers("alice"),
            json={"grantee_username": "bob_internal", "scope": "all_future"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "plugin_grant_conflict"

        accepted = client.post(f"{GRANTS}/{grant['id']}/accept", headers=bob_headers)
        assert accepted.status_code == 200
        assert accepted.json()["status"] == "active"
        assert _notifications(store, alice["id"])[0]["type"] == "plugin_grant_accepted"

        p2 = _register(alice, store, "astrbot_plugin_second")
        patched = client.patch(
            f"{GRANTS}/{grant['id']}",
            headers=_headers("alice"),
            json={"scope": "selected", "plugin_ids": [plugin["id"], p2["id"]]},
        )
        assert patched.status_code == 200
        assert _notifications(store, bob["id"])[0]["type"] == "plugin_grant_updated"

        emptied = client.patch(
            f"{GRANTS}/{grant['id']}",
            headers=_headers("alice"),
            json={"scope": "selected", "plugin_ids": []},
        )
        assert emptied.status_code == 400

        forbidden_edit = client.patch(
            f"{GRANTS}/{grant['id']}",
            headers=bob_headers,
            json={"scope": "all_future"},
        )
        assert forbidden_edit.status_code == 403
        forbidden_delete = client.delete(f"{GRANTS}/{grant['id']}", headers=bob_headers)
        assert forbidden_delete.status_code == 403

        left = client.post(f"{GRANTS}/{grant['id']}/leave", headers=bob_headers)
        assert left.status_code == 200 and left.json()["status"] == "left"
        assert _notifications(store, alice["id"])[0]["type"] == "plugin_grant_left"

        second = client.post(
            GRANTS,
            headers=_headers("alice"),
            json={"grantee_username": "bob_internal", "scope": "all_future"},
        ).json()
        declined = client.post(f"{GRANTS}/{second['id']}/decline", headers=bob_headers)
        assert declined.status_code == 200 and declined.json()["status"] == "declined"
        assert _notifications(store, alice["id"])[0]["type"] == "plugin_grant_declined"

        third = client.post(
            GRANTS,
            headers=_headers("alice"),
            json={"grantee_username": "carol", "scope": "all_future"},
        ).json()
        admin = store.upsert_github_user({"id": "admin-1", "login": "siteadmin"})
        store.update_user_role(admin["id"], "admin")
        revoked = client.delete(f"{GRANTS}/{third['id']}", headers=_headers("siteadmin"))
        assert revoked.status_code == 200 and revoked.json()["status"] == "revoked"
        assert _notifications(store, carol["id"])[0]["type"] == "plugin_grant_revoked"
        assert client.get(GRANTS, headers=_headers("carol")).status_code == 200
        assert client.get(GRANTS, headers=_headers("alice")).json()["outgoing"]


def test_selected_grant_permission_matrix(tmp_path, monkeypatch):
    app, store = _route_app(tmp_path)
    _install_write_access_double(app, {"alice", "bob"})
    alice = store.upsert_github_user({"id": "alice", "login": "alice"})
    bob = store.upsert_github_user({"id": "bob", "login": "bob"})
    p1 = _register(alice, store, "astrbot_plugin_demo")
    p2 = _register(alice, store, "astrbot_plugin_other")
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "selected", [p1["id"]])
    store.accept_plugin_management_grant(grant["id"], bob["id"])
    monkeypatch.setattr(
        "app.main.fetch_plugin_github_metadata",
        AsyncMock(return_value={"version": "v1.0.0"}),
    )

    with TestClient(app) as client:
        detail = client.get(f"/v1/plugins/{p1['id']}", headers=_headers("bob")).json()
        assert detail["can_manage"] is True and detail["management_role"] == "collaborator"
        other_detail = client.get(f"/v1/plugins/{p2['id']}", headers=_headers("bob")).json()
        assert other_detail["can_manage"] is False and other_detail["management_role"] == "none"

        edited = client.patch(
            f"/v1/plugins/{p1['id']}",
            headers=_headers("bob"),
            json={"display_name": "协作者更新", "tags": ["tool"], "category": "utility"},
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["display_name"] == "协作者更新"

        for repo_value in (p1["repo"], "https://github.com/bob/astrbot_plugin_demo"):
            forbidden_repo = client.patch(
                f"/v1/plugins/{p1['id']}",
                headers=_headers("bob"),
                json={"repo": repo_value},
            )
            assert forbidden_repo.status_code == 403
            assert forbidden_repo.json()["code"] == "collaborator_repo_change_forbidden"

        assert (
            client.patch(
                f"/v1/plugins/{p2['id']}", headers=_headers("bob"), json={"display_name": "x"}
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/v1/plugins/{p2['id']}/refresh-github", headers=_headers("bob")
            ).status_code
            == 403
        )

        refreshed = client.post(f"/v1/plugins/{p1['id']}/refresh-github", headers=_headers("bob"))
        assert refreshed.status_code == 200, refreshed.text

        store.update_plugin_status(p1["id"], "unlisted", None)
        requested = client.post(f"/v1/plugins/{p1['id']}/request-list", headers=_headers("bob"))
        assert requested.status_code == 200, requested.text

        unlisted = client.post(f"/v1/plugins/{p1['id']}/unlist", headers=_headers("bob"))
        assert unlisted.status_code == 200
        assert unlisted.json()["unlist_reason"] == "协作者主动下架"
        assert client.post(f"/v1/plugins/{p1['id']}/reindex", headers=_headers("bob")).json() == {
            "ok": True
        }

        cdn_on = client.patch(
            f"/v1/plugins/{p1['id']}/cdn", headers=_headers("bob"), json={"enabled": True}
        )
        assert cdn_on.status_code == 200, cdn_on.text
        assert cdn_on.json()["cdn_enabled"] is True

        whitelist = client.patch(
            f"/v1/plugins/{p1['id']}/cdn",
            headers=_headers("bob"),
            json={"enabled": True, "whitelist": True},
        )
        assert whitelist.status_code == 403
        assert whitelist.json()["code"] == "cdn_whitelist_admin_only"

        delegated_submit = client.post(
            "/v1/plugins/submissions",
            headers=_headers("bob"),
            json={
                "owner_user_id": alice["id"],
                "name": "astrbot_plugin_new",
                "repo": "https://github.com/alice/astrbot_plugin_new",
                "desc": "new",
                "author": "Alice",
            },
        )
        assert delegated_submit.status_code == 403
        assert delegated_submit.json()["code"] == "plugin_delegated_submission_forbidden"


def _app_transport_repos(*repos):
    class Remote:
        def __init__(self):
            self.repos = list(repos)

        def __call__(self, request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/access_tokens"):
                return httpx.Response(
                    201,
                    json={
                        "token": "installation-token",
                        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                    },
                )
            if path == "/installation/repositories":
                return httpx.Response(200, json={"repositories": self.repos})
            for item in self.repos:
                if path == "/repos/" + item["full_name"].lower():
                    return httpx.Response(200, json=item)
            return httpx.Response(404, json={})

    return httpx.MockTransport(Remote())


@pytest.mark.parametrize("use_app", [True, False])
def test_pure_email_collaborator_all_future_submit_and_cdn_sources(tmp_path, private_key, use_app):
    base_cfg = oauth_settings(tmp_path)
    cfg = app_settings(base_cfg, private_key).with_updates(
        enable_dev_auth=True,
        web_url="https://market.example.test",
        email_provider="disabled",
        plugin_auto_approve_enabled=True,
        database_url="postgresql://unused/market",
        redis_url="redis://unused/0",
    )
    cfg = replace(
        cfg,
        artifacts=replace(
            cfg.artifacts,
            enabled=True,
            local_root=str(tmp_path / "artifacts"),
            cdn_base_url="https://cdn.example.test",
            submission_rpm=0,
        ),
    )
    github._credentials.cache_clear()
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "11", "login": "alice", "name": "Alice"})
    bob = store.create_email_user(username="bob", email="bob@example.test", password_hash="hash")
    app = create_app(cfg, store)
    if use_app:
        raw = github_repo()
        extra = github_repo(
            id=77, name="astrbot_plugin_next", full_name="my-org/astrbot_plugin_next"
        )
        asyncio.run(install(store, alice, raw, [extra]))
        app.state.github_app_transport = _app_transport_repos(raw, extra)
    else:

        async def seed_oauth() -> dict:
            store.upsert_oauth_identity(
                user_id=bob["id"],
                provider="github",
                instance_url="https://github.com",
                provider_user_id="22",
                provider_login="bob",
            )
            session = store.create_session(bob["id"])
            await save_authorization(
                store, cfg, session["token"], bob["id"], "22", "bob", "bob-oauth-token"
            )
            return session

        def oauth_handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer bob-oauth-token"
            if request.url.path == "/repos/my-org/astrbot_plugin_next":
                return httpx.Response(
                    200,
                    json=github_repo(
                        id=77,
                        name="astrbot_plugin_next",
                        full_name="my-org/astrbot_plugin_next",
                        owner={"id": 10, "login": "my-org", "type": "Organization"},
                        permissions={"push": True},
                    ),
                )
            if request.url.path == "/repos/my-org/astrbot_plugin_demo":
                return httpx.Response(200, json=github_repo())
            return httpx.Response(404, json={})

        app.state.github_access_factory = lambda store_, cfg_, user_, ref_: GithubRepositoryAccess(
            store_, cfg_, user_, ref_, transport=httpx.MockTransport(oauth_handler)
        )
        store.create_session(alice["id"])

    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "all_future", [])
    with TestClient(app) as anonymous_client:
        token = store.create_session(bob["id"])["token"]
        anonymous_client.cookies.set(cfg.session_cookie_name, token)
        assert anonymous_client.get("/v1/me/plugins").status_code == 403
        assert anonymous_client.get("/v1/me/artifacts").status_code == 403

    metadata = AsyncMock(
        return_value={
            "version": "v1.0.0",
            "_has_root_main_py": True,
            "_review_source": ReviewSource(
                "https://github.com/my-org/astrbot_plugin_next",
                "default_branch",
                "main",
                "a" * 40,
                repo_external_id="77",
            ),
        }
    )

    bob_session = asyncio.run(seed_oauth()) if not use_app else None
    with TestClient(app) as client:
        token = store.create_session(bob["id"])["token"] if use_app else bob_session["token"]
        client.cookies.set(cfg.session_cookie_name, token)
        accepted = client.post(f"{GRANTS}/{grant['id']}/accept")
        assert accepted.status_code == 200

        mine = client.get("/v1/me/plugins")
        assert mine.status_code == 200
        assert mine.json()["items"] == []
        assert mine.json()["delegated_items"] == []
        workbench = client.get("/v1/me/artifacts")
        assert workbench.status_code == 200 and workbench.json()["items"] == []

        repos = client.get(f"{GRANTS}/{grant['id']}/repositories")
        assert repos.status_code == 200
        assert repos.json()["has_github_app_installations"] is use_app
        if use_app:
            assert {item["id"] for item in repos.json()["items"]} == {"21", "77"}
        else:
            assert repos.json()["items"] == []

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("app.main.fetch_plugin_github_metadata", metadata)

            async def public_request(request: httpx.Request) -> httpx.Response:
                assert request.method == "GET"
                assert request.url.host == "api.github.com"
                assert (
                    request.url.path == "/repos/my-org/astrbot_plugin_next/contents/metadata.yaml"
                )
                content = base64.b64encode(
                    "name: astrbot_plugin_next\ndesc: 协管预览简介\n".encode()
                ).decode()
                return httpx.Response(200, json={"content": content})

            mp.setattr(
                httpx.AsyncHTTPTransport,
                "handle_async_request",
                staticmethod(public_request),
            )
            preview = client.post(
                "/v1/plugins/submissions/metadata-preview",
                json={
                    "owner_user_id": alice["id"],
                    "repo": "https://github.com/my-org/astrbot_plugin_next",
                },
            )
            assert preview.status_code == 200, preview.text
            assert preview.json()["desc"] == "协管预览简介"
            submitted = client.post(
                "/v1/plugins/submissions",
                json={
                    "owner_user_id": alice["id"],
                    "name": "astrbot_plugin_next",
                    "repo": "https://github.com/my-org/astrbot_plugin_next",
                    "desc": "代主号提交",
                    "author": "Alice",
                    "cdn_enabled": True,
                },
            )
            assert submitted.status_code == 201, submitted.text
            plugin = submitted.json()
            assert plugin["owner_user_id"] == alice["id"]
            assert plugin["owner_github_login"] == "alice"
            assert plugin["cdn_enabled"] is True

            whitelist = client.post(
                "/v1/plugins/submissions",
                json={
                    "owner_user_id": alice["id"],
                    "name": "astrbot_plugin_next",
                    "repo": "https://github.com/my-org/astrbot_plugin_next",
                    "desc": "代主号提交",
                    "author": "Alice",
                    "cdn_whitelist": True,
                },
            )
            assert whitelist.status_code == 403
            assert whitelist.json()["code"] == "cdn_whitelist_admin_only"

        subscription = asyncio.run(CdnSubscriptions(store).get(plugin["id"]))
        proof = subscription["authorization"]
        assert proof["plugin_owner_user_id"] == alice["id"]
        if use_app:
            assert proof["user_id"] == alice["id"]
            assert proof["acting_user_id"] == bob["id"]
            assert proof["verification_method"] == "github_app"
            binding = store.get_active_git_repository_binding(proof["repo"])
            assert binding["user_id"] == alice["id"]
        else:
            assert proof["user_id"] == bob["id"]
            assert proof["management_grant_id"] == grant["id"]

        mine_after = client.get("/v1/me/plugins").json()
        assert [item["id"] for item in mine_after["delegated_items"]] == [plugin["id"]]


def test_cdn_collaborator_oauth_revocation_blocks_review_and_publication(tmp_path):
    cfg = oauth_settings(tmp_path).with_updates(
        enable_dev_auth=True,
        email_provider="disabled",
        plugin_auto_approve_enabled=True,
        database_url="postgresql://unused/market",
        redis_url="redis://unused/0",
    )
    cfg = replace(
        cfg,
        artifacts=replace(
            cfg.artifacts,
            enabled=True,
            local_root=str(tmp_path / "artifacts"),
            cdn_base_url="https://cdn.example.test",
            submission_rpm=0,
        ),
    )
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "1", "login": "alice"})
    bob = store.upsert_github_user({"id": "2", "login": "bob"})
    p1 = _register(alice, store, "astrbot_plugin_demo")
    p2 = _register(alice, store, "astrbot_plugin_keep")
    store.update_plugin_metadata(p1["id"], {"repo_version": "v1.0.0"})
    grant = store.create_plugin_management_grant(
        alice["id"], bob["id"], "selected", [p1["id"], p2["id"]]
    )
    store.accept_plugin_management_grant(grant["id"], bob["id"])

    async def seed() -> None:
        session = store.create_session(bob["id"])
        await save_authorization(store, cfg, session["token"], bob["id"], "2", "bob", "bob-token")

    asyncio.run(seed())
    app = create_app(cfg, store)

    def oauth_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=github_repo(
                full_name="alice/astrbot_plugin_demo",
                owner={"id": 1, "login": "alice", "type": "User"},
                permissions={"push": True},
            ),
        )

    app.state.github_access_factory = lambda store_, cfg_, user_, ref_: GithubRepositoryAccess(
        store_, cfg_, user_, ref_, transport=httpx.MockTransport(oauth_handler)
    )

    with TestClient(app) as client:
        service = app.state.artifact_runtime.service
        service.submit_review_source = AsyncMock(
            side_effect=AssertionError("Revoked grant must block CDN review")
        )
        client.cookies.set(cfg.session_cookie_name, store.create_session(bob["id"])["token"])
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "app.main.fetch_plugin_github_metadata",
                AsyncMock(
                    return_value={
                        "version": "v1.0.0",
                        "_review_source": ReviewSource(
                            "https://github.com/alice/astrbot_plugin_demo",
                            "default_branch",
                            "main",
                            "a" * 40,
                            repo_external_id="21",
                        ),
                    }
                ),
            )
            enabled = client.patch(f"/v1/plugins/{p1['id']}/cdn", json={"enabled": True})
            assert enabled.status_code == 200, enabled.text

        subscriptions = CdnSubscriptions(store)
        sub = asyncio.run(subscriptions.get(p1["id"]))
        proof = sub["authorization"]
        assert proof["user_id"] == bob["id"]
        assert proof["management_grant_id"] == grant["id"]
        assert "auth_reference" not in proof

        # Narrow the grant to remove p1 while keeping p2.
        narrowed = client.patch(
            f"{GRANTS}/{grant['id']}",
            headers=_session_headers(app, store, alice),
            json={"scope": "selected", "plugin_ids": [p2["id"]]},
        )
        assert narrowed.status_code == 200

        async def checks() -> None:
            with pytest.raises(HTTPException) as denied_sub:
                await verify_subscription(
                    store,
                    store.get_plugin(p1["id"]),
                    sub,
                    AsyncMock(),
                )
            assert denied_sub.value.status_code == 403
            assert denied_sub.value.detail["code"] == "plugin_management_grant_revoked"

            artifact = {
                "id": "artifact-revoked",
                "plugin_id": p1["id"],
                "submitted_by": bob["id"],
                "source_repo": p1["repo"],
                "review_status": "approved",
                "archive_sha256": "a" * 64,
                "submitted_by_snapshot": {
                    "repository_authorization": {**proof, "mode": "cdn_subscription"}
                },
            }
            repository = SimpleNamespace(
                get_artifact=AsyncMock(return_value=artifact),
                list_review_decisions=AsyncMock(return_value=[]),
            )
            req = request_for(store, cfg, SimpleNamespace(transport=None), repository)
            with pytest.raises(HTTPException) as denied_pub:
                await verify_publication_access(req, "artifact-revoked")
            assert denied_pub.value.detail["code"] == "plugin_management_grant_revoked"

            count = await process_cdn_reviews(app, repository_loader=AsyncMock())
            assert count == 1
            blocked = await subscriptions.get(p1["id"])
            assert blocked["state"] == "blocked"
            assert blocked["last_error_code"] == "plugin_management_grant_revoked"

        asyncio.run(checks())
        service.submit_review_source.assert_not_awaited()

        notices = _notifications(store, alice["id"])
        cdn_notice = next(item for item in notices if item["type"] == "plugin_grant_cdn_reconfirm")
        assert cdn_notice["metadata"]["action_path"] == "/settings/personal?section=collaboration"
        assert cdn_notice["metadata"]["plugin_ids"] == [p1["id"]]


def test_cdn_owner_github_app_survives_collaborator_leave(tmp_path, private_key):
    cfg = app_settings(oauth_settings(tmp_path), private_key)
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "11", "login": "alice"})
    bob = store.create_email_user(username="bob", email="bob@example.test", password_hash="hash")
    raw = github_repo(full_name="my-org/astrbot_plugin_demo")
    asyncio.run(install(store, alice, raw))
    p1 = _register(alice, store, "astrbot_plugin_demo", login="my-org")
    store.update_plugin_metadata(p1["id"], {"repo_external_id": "21"})
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "all_future", [])
    store.accept_plugin_management_grant(grant["id"], bob["id"])

    req = request_for(store, cfg, AppGithub(raw))

    async def scenario() -> None:
        plugin = store.get_plugin(p1["id"])
        proof = await require_plugin_repository_access(
            req, bob, plugin, PluginManagementAccess("collaborator", grant)
        )
        configured = await CdnSubscriptions(store).configure(
            p1["id"], enabled=True, actor=bob, authorization=proof
        )
        assert configured["cdn_enabled"] is True
        store.leave_plugin_management_grant(grant["id"], bob["id"])

        sub = await CdnSubscriptions(store).get(p1["id"])
        loader = AsyncMock(return_value=raw)
        actor, _ = await verify_subscription(
            store,
            store.get_plugin(p1["id"]),
            sub,
            None,
            settings=cfg,
            github_app_transport=req.app.state.github_app_transport,
        )
        assert actor["id"] == alice["id"]
        loader.assert_not_awaited()

        artifact = {
            "id": "a-delegated-app",
            "plugin_id": p1["id"],
            "submitted_by": bob["id"],
            "source_repo": p1["repo"],
            "review_status": "approved",
            "archive_sha256": "a" * 64,
            "submitted_by_snapshot": {
                "repository_authorization": {
                    **proof,
                    "mode": "cdn_subscription",
                    "plugin_owner_user_id": alice["id"],
                },
                "review_snapshot": {
                    "cdn_generation": configured["cdn_generation"],
                    "archive_sha256": "a" * 64,
                    "source_repo": p1["repo"],
                },
            },
        }
        decision = {
            "id": "d1",
            "action": "manual_approve",
            "source": "admin",
            "to_status": "approved",
            "reviewer_user_id": "admin-1",
            "metadata": {"archive_sha256": "a" * 64},
        }
        admin = store.upsert_github_user({"id": "admin-1", "login": "reviewer"})
        store.update_user_role(admin["id"], "admin")
        repository = SimpleNamespace(
            get_artifact=AsyncMock(return_value=artifact),
            list_review_decisions=AsyncMock(return_value=[decision]),
        )
        pub_req = request_for(store, cfg, AppGithub(raw), repository)
        receipt = await verify_publication_access(
            pub_req, "a-delegated-app", site_repository_loader=AsyncMock(return_value=raw)
        )
        assert receipt["owner_user_id"] == alice["id"]

    asyncio.run(scenario())


def test_collaborator_workbench_comments_supersedes_and_admin_self_approval(tmp_path):
    cfg = load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "missing.env"),
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "artifacts"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "ARTIFACT_SUBMISSION_RPM": "0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "DATABASE_URL": "postgresql://unused/market",
            "REDIS_URL": "redis://unused/0",
        }
    )
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "alice", "login": "alice"})
    bob = store.upsert_github_user({"id": "bob", "login": "bob"})
    reviewer = store.upsert_github_user({"id": "reviewer", "login": "reviewer"})
    reviewer = store.update_user_role(reviewer["id"], "admin")
    p1 = _register(alice, store, "astrbot_plugin_demo")
    store.update_plugin_metadata(p1["id"], {"repo_version": "v1.0.0"})
    app = create_app(cfg, store)
    install_github_access_double(app)
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "selected", [p1["id"]])
    store.accept_plugin_management_grant(grant["id"], bob["id"])

    with TestClient(app) as client:
        repository = app.state.artifact_runtime.repository
        artifact = asyncio.run(
            repository.create_artifact(
                {
                    "plugin_id": p1["id"],
                    "version": "v1.0.0",
                    "normalized_version": "1.0.0",
                    "source_type": "upload",
                    "source_repo": p1["repo"],
                    "archive_sha256": "a" * 64,
                    "tree_sha256": "d" * 64,
                    "size_bytes": 64,
                    "quarantine_key": "q/a.zip",
                    "submitted_by": alice["id"],
                }
            )
        )
        asyncio.run(repository.transition_review_status(artifact["id"], "prechecking"))
        asyncio.run(repository.transition_review_status(artifact["id"], "scanning"))
        asyncio.run(repository.transition_review_status(artifact["id"], "pending_review"))

        mine = client.get("/v1/me/artifacts", headers=_headers("bob"))
        assert mine.status_code == 200
        assert [item["id"] for item in mine.json()["items"]] == [artifact["id"]]
        detail = client.get(f"/v1/artifacts/{artifact['id']}", headers=_headers("bob"))
        assert detail.status_code == 200

        changed = asyncio.run(
            repository.create_artifact(
                {
                    "plugin_id": p1["id"],
                    "version": "v1.0.1",
                    "normalized_version": "1.0.1",
                    "source_type": "upload",
                    "source_repo": p1["repo"],
                    "archive_sha256": "b" * 64,
                    "size_bytes": 64,
                    "quarantine_key": "q/b.zip",
                    "submitted_by": alice["id"],
                }
            )
        )
        repository.artifacts[changed["id"]]["review_status"] = "changes_requested"
        service: ArtifactService = app.state.artifact_runtime.service
        superseded = asyncio.run(
            service._validated_supersedes(store.get_plugin(p1["id"]), bob, changed["id"])
        )
        assert superseded == changed["id"]

        # An admin who also collaborates on the plugin cannot approve it.
        admin_grant = store.create_plugin_management_grant(
            alice["id"], reviewer["id"], "selected", [p1["id"]]
        )
        store.accept_plugin_management_grant(admin_grant["id"], reviewer["id"])
        access = asyncio.run(
            resolve_plugin_management_access(store, reviewer, store.get_plugin(p1["id"]))
        )
        assert access.role == "admin"
        assert asyncio.run(
            has_active_plugin_management_grant(store, reviewer, store.get_plugin(p1["id"]))
        )

        manual = client.post(
            f"/v1/admin/artifacts/{artifact['id']}/review-action",
            headers=_headers("reviewer"),
            json={
                "action": "manual_approve",
                "reason": "self review",
                "archive_sha256": "a" * 64,
                "confirmed": True,
                "idempotency_key": "self-manual",
            },
        )
        assert manual.status_code == 403
        assert manual.json()["code"] == "self_approval_forbidden"

        approved = client.post(
            f"/v1/admin/artifacts/{artifact['id']}/approve",
            headers=_headers("reviewer"),
            json={"reason": "self review", "idempotency_key": "self-approve"},
        )
        assert approved.status_code == 403
        assert approved.json()["code"] == "self_approval_forbidden"

        with pytest.raises(ArtifactStateError, match="self_approval_forbidden"):
            asyncio.run(
                repository.approve_artifact(
                    artifact["id"],
                    reviewer=reviewer,
                    reason="self",
                    expected_version="v1.0.0",
                    expected_archive_sha256="a" * 64,
                    idempotency_key="self-direct",
                )
            )

        core = store.upsert_github_user({"id": "core", "login": "core"})
        store.update_user_role(core["id"], "core_admin")
        core_invite = store.create_plugin_management_grant(
            alice["id"], core["id"], "all_future", []
        )
        store.accept_plugin_management_grant(core_invite["id"], core["id"])
        core_ok = client.post(
            f"/v1/admin/artifacts/{artifact['id']}/review-action",
            headers=_headers("core"),
            json={
                "action": "manual_approve",
                "reason": "core admin override",
                "archive_sha256": "a" * 64,
                "confirmed": True,
                "idempotency_key": "core-manual",
            },
        )
        assert core_ok.status_code == 200, core_ok.text

        store.update_plugin_metadata(p1["id"], {"repo_version": "v1.0.2"})
        core_target = asyncio.run(
            repository.create_artifact(
                {
                    "plugin_id": p1["id"],
                    "version": "v1.0.2",
                    "normalized_version": "1.0.2",
                    "source_type": "upload",
                    "source_repo": p1["repo"],
                    "archive_sha256": "e" * 64,
                    "tree_sha256": "f" * 64,
                    "size_bytes": 64,
                    "quarantine_key": "q/e.zip",
                    "submitted_by": alice["id"],
                }
            )
        )
        for status in ("prechecking", "scanning", "pending_review"):
            asyncio.run(repository.transition_review_status(core_target["id"], status))
        for run_type in ("precheck", "static"):
            asyncio.run(
                repository.create_review_run(
                    {"artifact_id": core_target["id"], "type": run_type, "status": "succeeded"}
                )
            )
        core_approve = client.post(
            f"/v1/admin/artifacts/{core_target['id']}/approve",
            headers=_headers("core"),
            json={"reason": "core admin approve with grant", "idempotency_key": "core-approve"},
        )
        assert core_approve.status_code == 200, core_approve.text
        assert core_approve.json()["artifact"]["review_status"] == "approved"

        # Revoking the grant immediately hides the workbench artifact from the collaborator.
        store.revoke_plugin_management_grant(grant["id"], alice["id"])
        assert (
            client.get(f"/v1/artifacts/{artifact['id']}", headers=_headers("bob")).status_code
            == 403
        )
        assert client.get("/v1/me/artifacts", headers=_headers("bob")).json()["items"] == []


def test_collaborator_can_reply_to_review_comments_and_upload_versions(tmp_path):
    cfg = load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "missing.env"),
            "ENABLE_DEV_AUTH": "true",
            "ARTIFACTS_ENABLED": "true",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "artifacts"),
            "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
            "ARTIFACT_SUBMISSION_RPM": "0",
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            "DATABASE_URL": "postgresql://unused/market",
            "REDIS_URL": "redis://unused/0",
        }
    )
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "alice", "login": "alice"})
    bob = store.upsert_github_user({"id": "bob", "login": "bob"})
    reviewer = store.upsert_github_user({"id": "reviewer", "login": "reviewer"})
    store.update_user_role(reviewer["id"], "admin")
    p1 = _register(alice, store, "astrbot_plugin_demo")
    store.update_plugin_metadata(p1["id"], {"repo_version": "v1.0.0"})
    app = create_app(cfg, store)
    _install_write_access_double(app, {"alice", "bob"})
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "selected", [p1["id"]])
    store.accept_plugin_management_grant(grant["id"], bob["id"])

    with TestClient(app) as client:
        repository = app.state.artifact_runtime.repository
        storage = app.state.artifact_runtime.storage
        artifact = asyncio.run(
            repository.create_artifact(
                {
                    "plugin_id": p1["id"],
                    "version": "v1.0.0",
                    "normalized_version": "1.0.0",
                    "source_type": "upload",
                    "source_repo": p1["repo"],
                    "archive_sha256": "c" * 64,
                    "size_bytes": 64,
                    "quarantine_key": "q/c.zip",
                    "submitted_by": alice["id"],
                }
            )
        )
        from app.artifacts.diff import ArtifactDiffService, manifest_tree_sha256
        from app.artifacts.storage import build_content_key

        async def seed_thread():
            file_id = "file_main"
            content = b"VALUE = 1\n"
            await storage.put_text_content(build_content_key(artifact["id"], file_id), content)
            manifest = [
                {
                    "id": file_id,
                    "path": "main.py",
                    "language": "python",
                    "mime_type": "text/x-python",
                    "sha256": __import__("hashlib").sha256(content).hexdigest(),
                    "size_bytes": len(content),
                    "line_count": 1,
                    "is_text": True,
                    "content_key": build_content_key(artifact["id"], file_id),
                }
            ]
            await repository.replace_artifact_files(
                artifact["id"], manifest, manifest_tree_sha256(manifest)
            )
            current = await repository.get_artifact(artifact["id"])
            await ArtifactDiffService().build(
                artifact=current, repository=repository, storage=storage
            )
            return (await repository.list_artifact_files(artifact["id"]))[0]

        file_row = asyncio.run(seed_thread())
        thread = client.post(
            f"/v1/admin/artifacts/{artifact['id']}/comments",
            headers={**_headers("reviewer"), "idempotency-key": "thread-1"},
            json={
                "file_id": file_row["id"],
                "side": "current",
                "line_start": 1,
                "line_end": 1,
                "body": "请补充注释",
            },
        )
        assert thread.status_code == 201, thread.text
        thread_id = thread.json()["comment"]["id"]
        version = thread.json()["comment"]["version"]

        reply = client.post(
            f"/v1/artifacts/{artifact['id']}/comments/{thread_id}/replies",
            headers={**_headers("bob"), "idempotency-key": "reply-1"},
            json={"expected_version": version, "body": "已补充"},
        )
        assert reply.status_code == 200, reply.text
        events = reply.json()["comment"]["events"]
        assert events[-1]["actor_role"] == "author"

        addressed = client.post(
            f"/v1/artifacts/{artifact['id']}/comments/{thread_id}/author-addressed",
            headers={**_headers("bob"), "idempotency-key": "addressed-1"},
            json={"expected_version": version + 1, "body": ""},
        )
        assert addressed.status_code == 200, addressed.text

        uploaded = client.post(
            f"/v1/plugins/{p1['id']}/artifacts/upload",
            headers=_headers("bob"),
            files={"file": ("plugin.zip", plugin_zip(version="v1.0.1"), "application/zip")},
        )
        assert uploaded.status_code == 202, uploaded.text
        assert uploaded.json()["artifact"]["submitted_by"] == bob["id"]
        stored = repository.artifacts[uploaded.json()["artifact"]["id"]]
        snapshot = stored["submitted_by_snapshot"]
        assert snapshot["repository_authorization"]["management_grant_id"] == grant["id"]
        assert snapshot["repository_authorization"]["plugin_owner_user_id"] == alice["id"]


def test_collaborator_media_proxy_rereview_consent_and_account_merge(tmp_path, private_key):
    from app.artifacts.author_rereview import _authorize
    from app.artifacts.author_rereview_store import Consent
    from test_github_app_authorization import Github as AppGithub

    cfg = load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "missing.env"),
            "ENABLE_DEV_AUTH": "true",
            "OAUTH_CREDENTIAL_KEY": "test-oauth-credential-master-key-01",
        }
    )
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "11", "login": "alice"})
    bob = store.upsert_github_user({"id": "22", "login": "bob"})
    store.upsert_github_user({"id": "33", "login": "carol"})
    dave = store.upsert_github_user({"id": "44", "login": "dave"})
    plugin = store.register_plugin(
        alice,
        {
            "name": "astrbot_plugin_demo",
            "desc": "demo",
            "author": "Alice",
            "repo": "https://gitlab.com/alice/astrbot_plugin_demo",
        },
    )
    png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xcf\xc0"
        b"\xf0\x1f\x00\x05\x00\x01\xff\x89\x99=\x1d\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    adapter = SimpleNamespace(fetch_raw_file=AsyncMock(return_value=png))
    app = create_app(cfg, store)
    app.state.git_provider_adapter_factory = lambda *_: adapter
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "selected", [plugin["id"]])
    store.accept_plugin_management_grant(grant["id"], bob["id"])

    with TestClient(app) as client:
        url = f"/v1/plugins/{plugin['id']}/logo"
        assert client.get(url, headers=_headers("bob")).status_code == 200
        assert client.get(url, headers=_headers("alice")).status_code == 200
        assert client.get(url, headers=_headers("carol")).status_code == 404

    # Author rereview consent accepts an active collaborator and snapshots their actor identity.
    app_proof = {
        "id": "21",
        "owner_id": "10",
        "user_id": alice["id"],
        "plugin_owner_user_id": alice["id"],
        "provider": "github",
        "repo": "https://github.com/my-org/astrbot_plugin_demo",
        "normalized_repo": "https://github.com/my-org/astrbot_plugin_demo",
        "installation_id": "40",
        "verification_method": "github_app",
        "verified_at": datetime.now(UTC).isoformat(),
    }
    gh_plugin = {
        **plugin,
        "repo": "https://github.com/my-org/astrbot_plugin_demo",
        "repo_provider": "github",
        "normalized_repo": "https://github.com/my-org/astrbot_plugin_demo",
        "repo_external_id": "21",
        "cdn_enabled": True,
        "cdn_generation": 1,
    }
    raw = github_repo(full_name="my-org/astrbot_plugin_demo")
    asyncio.run(install(store, alice, raw))
    binding = store.upsert_git_repository_binding(
        alice["id"],
        normalized_repo="https://github.com/my-org/astrbot_plugin_demo",
        repo_url="https://github.com/my-org/astrbot_plugin_demo",
        provider="github",
        repo_external_id="21",
        owner_id="10",
        installation_id="40",
        verification_method="github_app",
    )
    app_proof["binding_generation"] = binding["binding_generation"]
    subscription = {
        "plugin_id": gh_plugin["id"],
        "generation": 1,
        "state": "queued",
        "authorization": app_proof,
    }
    consent = Consent.from_plugin(
        gh_plugin, bob["id"], subscription, owner_user_id=alice["id"], grant_id=grant["id"]
    )
    remote = AppGithub(raw)
    cfg_app = app_settings(cfg, private_key)
    req = request_for(store, cfg_app, remote)
    req.app.state.github_app_transport = remote.transport
    snapshot, _ = asyncio.run(
        _authorize(
            req,
            bob,
            gh_plugin,
            subscription,
            consent,
            PluginManagementAccess("collaborator", grant),
        )
    )
    assert snapshot["user_id"] == alice["id"]
    assert snapshot["acting_user_id"] == bob["id"]

    # Merging an account removes its grants, matching ON DELETE CASCADE.
    store.merge_user_into_user(bob["id"], dave["id"])
    assert store.get_plugin_management_grant(grant["id"]) is None


def test_admin_collaborator_can_toggle_cdn_but_not_whitelist(tmp_path):
    from app.auth import can_configure_plugin_cdn_async

    app, store = _route_app(tmp_path)
    _install_write_access_double(app, {"alice", "bob"})
    alice = store.upsert_github_user({"id": "alice", "login": "alice"})
    bob = store.upsert_github_user({"id": "bob", "login": "bob"})
    bob = store.update_user_role(bob["id"], "admin")
    plugin = _register(alice, store, "astrbot_plugin_demo")
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "selected", [plugin["id"]])
    store.accept_plugin_management_grant(grant["id"], bob["id"])
    assert asyncio.run(can_configure_plugin_cdn_async(store, bob, plugin)) is True

    with TestClient(app) as client:
        enabled = client.patch(
            f"/v1/plugins/{plugin['id']}/cdn",
            headers=_headers("bob"),
            json={"enabled": True},
        )
        assert enabled.status_code == 200, enabled.text
        assert enabled.json()["cdn_enabled"] is True

        whitelist = client.patch(
            f"/v1/plugins/{plugin['id']}/cdn",
            headers=_headers("bob"),
            json={"enabled": True, "whitelist": True},
        )
        assert whitelist.status_code == 403
        assert whitelist.json()["code"] == "cdn_whitelist_admin_only"


def test_revoked_collaborator_artifacts_hidden_and_legacy_submitter_fallback():
    from app.artifacts.comments import _is_author
    from app.artifacts.repository import InMemoryArtifactRepository
    from app.artifacts.service import ArtifactServiceError

    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "alice", "login": "alice"})
    bob = store.upsert_github_user({"id": "bob", "login": "bob"})
    plugin = _register(alice, store, "astrbot_plugin_demo")
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "selected", [plugin["id"]])
    store.accept_plugin_management_grant(grant["id"], bob["id"])
    repository = InMemoryArtifactRepository(store)
    service = ArtifactService(
        repository=repository, storage=None, github=None, max_upload_bytes=100
    )

    async def scenario() -> None:
        delegated = await repository.create_artifact(
            {
                "plugin_id": plugin["id"],
                "version": "v1.0.0",
                "normalized_version": "1.0.0",
                "source_type": "upload",
                "source_repo": plugin["repo"],
                "archive_sha256": "a" * 64,
                "size_bytes": 10,
                "quarantine_key": "q/a.zip",
                "submitted_by": bob["id"],
            }
        )
        repository.artifacts[delegated["id"]]["review_status"] = "changes_requested"
        assert [a["id"] for a in await repository.list_user_artifacts(bob["id"], 50, 0)] == [
            delegated["id"]
        ]
        assert _is_author(bob, {"owner_user_id": alice["id"], "submitted_by": bob["id"]}) is False
        assert _is_author(bob, {"owner_user_id": "", "submitted_by": bob["id"]}) is True
        store.get_plugin(plugin["id"])["owner_user_id"] = ""
        legacy_plugin = {**plugin, "owner_user_id": ""}
        assert (
            await service._validated_supersedes(legacy_plugin, bob, delegated["id"])
            == delegated["id"]
        )
        store.get_plugin(plugin["id"])["owner_user_id"] = alice["id"]

        store.revoke_plugin_management_grant(grant["id"], alice["id"])
        assert await repository.list_user_artifacts(bob["id"], 50, 0) == []
        assert _is_author(bob, {"owner_user_id": alice["id"], "submitted_by": bob["id"]}) is False
        with pytest.raises(ArtifactServiceError) as forbidden:
            await service._validated_supersedes(plugin, bob, delegated["id"])
        assert forbidden.value.status_code == 403

    asyncio.run(scenario())


def test_author_rereview_keeps_fresh_collaborator_binding_generation(tmp_path):
    from app.artifacts.author_rereview import _authorize
    from app.artifacts.author_rereview_store import Consent

    cfg = oauth_settings(tmp_path)
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "1", "login": "alice"})
    bob = store.upsert_github_user({"id": "2", "login": "bob"})
    plugin = _register(alice, store, "astrbot_plugin_demo")
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "all_future", [])
    store.accept_plugin_management_grant(grant["id"], bob["id"])

    async def seed() -> None:
        store.upsert_oauth_identity(
            user_id=bob["id"],
            provider="github",
            instance_url="https://github.com",
            provider_user_id="2",
            provider_login="bob",
        )
        old_binding = store.upsert_git_repository_binding(
            alice["id"],
            normalized_repo=plugin["repo"],
            repo_url=plugin["repo"],
            provider="github",
            repo_external_id="21",
            owner_id="1",
        )
        assert old_binding["binding_generation"] == 1
        store.revoke_git_repository_binding(old_binding["id"], revoked_by=alice["id"])
        session = store.create_session(bob["id"])
        await save_authorization(store, cfg, session["token"], bob["id"], "2", "bob", "bob-token")
        fresh = store.upsert_git_repository_binding(
            bob["id"],
            normalized_repo=plugin["repo"],
            repo_url=plugin["repo"],
            provider="github",
            repo_external_id="21",
            owner_id="1",
        )
        assert fresh["binding_generation"] == 2

        cdn_plugin = {**plugin, "cdn_enabled": True, "cdn_generation": 1}
        consent = Consent.from_plugin(
            cdn_plugin,
            bob["id"],
            {
                "generation": 1,
                "state": "submitted",
                "authorization": {
                    "id": "21",
                    "owner_id": "1",
                    "user_id": alice["id"],
                    "plugin_owner_user_id": alice["id"],
                    "repo": plugin["repo"],
                    "provider": "github",
                    "binding_generation": 1,
                },
            },
            owner_user_id=alice["id"],
            grant_id=grant["id"],
        )
        req = request_for(store, cfg, SimpleNamespace(transport=None))
        req.cookies[cfg.session_cookie_name] = session["token"]
        req.app.state.github_access_factory = lambda s, c, u, r: GithubRepositoryAccess(
            s,
            c,
            u,
            r,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json=github_repo(
                        full_name="alice/astrbot_plugin_demo",
                        owner={"id": 1, "login": "alice", "type": "User"},
                        permissions={"push": True},
                    ),
                )
            ),
        )
        snapshot, _ = await _authorize(
            req,
            bob,
            cdn_plugin,
            {"generation": 1, "state": "submitted", "authorization": consent.authorization},
            consent,
            PluginManagementAccess("collaborator", grant),
        )
        assert snapshot["binding_generation"] == 2
        assert snapshot["management_grant_id"] == grant["id"]

    asyncio.run(seed())


def test_pg_lock_order_in_transaction_review_and_case_insensitive_delegated_lock():
    from app.artifacts.manual_review import _pg_has_collaborator_grant
    from app.cdn import _lock_delegated_grant

    async def scenario() -> None:
        store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
        active = _pg_grant_row(status="active")
        conn = _FakeGrantConnection(grant=active)
        store.pool = SimpleNamespace(acquire=lambda: conn)  # type: ignore[assignment]
        await store.update_plugin_management_grant(
            "grant_1", "alice", scope="selected", plugin_ids=["p1"]
        )
        assert not any("pg_advisory_xact_lock" in sql for sql, _ in conn.calls)

        review_conn = _FakeGrantConnection()

        async def fetchval(sql: str, *args):
            review_conn.calls.append((" ".join(sql.split()), args))
            return True

        review_conn.fetchval = fetchval  # type: ignore[method-assign]
        assert await _pg_has_collaborator_grant(
            review_conn,
            {"owner_user_id": "alice", "plugin_id": "p1"},
            {"id": "bob", "role": "admin"},
        )
        assert "g.status='active'" in review_conn.calls[0][0]

        class LockConn:
            def __init__(self) -> None:
                self.args = None
                self.sql = ""

            async def fetchrow(self, sql: str, *args):
                self.sql = " ".join(sql.split())
                self.args = args
                return {"id": "grant_1"}

        lock_conn = LockConn()
        await _lock_delegated_grant(
            lock_conn,
            {"management_grant_id": "grant_1", "user_id": "bob"},
            "https://github.com/Alice/Demo",
            plugin_id="p1",
        )
        assert "lower(p.normalized_repo)=lower($3)" in lock_conn.sql
        assert "($4::text IS NULL OR p.id=$4)" in lock_conn.sql
        assert lock_conn.args == ("grant_1", "bob", "https://github.com/Alice/Demo", "p1")

    asyncio.run(scenario())


def test_local_store_reads_skip_disk_write_unless_expired(tmp_path):
    path = tmp_path / "market.json"
    store = LocalFileMarketStore(path)
    store.connect()
    alice = store.upsert_github_user({"id": "alice", "login": "alice"})
    bob = store.create_email_user(username="bob", email="bob@example.test", password_hash="hash")
    store.create_plugin_management_grant(alice["id"], bob["id"], "all_future", [])

    writes = 0
    original_save = store._save_locked

    def counting_save() -> None:
        nonlocal writes
        writes += 1
        original_save()

    store._save_locked = counting_save  # type: ignore[method-assign]
    store.list_plugin_management_grants(bob["id"])
    assert writes == 0
    store.close()
    assert writes == 1

    store._save_locked = original_save
    reloaded = LocalFileMarketStore(path)
    reloaded.connect()
    grant_id = next(iter(reloaded.state["pluginManagementGrants"]))
    reloaded.state["pluginManagementGrants"][grant_id]["expires_at"] = (
        (datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    )
    reloaded._save_locked = counting_save  # type: ignore[method-assign]
    assert reloaded.get_plugin_management_grant(grant_id)["status"] == "expired"
    assert writes == 2


def test_email_notification_names_admin_emergency_revoke_and_private_user_flags(tmp_path):
    app, store = _route_app(tmp_path)
    alice = store.upsert_github_user({"id": "alice", "login": "alice", "name": "Alice"})
    bob = store.create_email_user(username="bob", email="bob@example.test", password_hash="hash")
    bob = store.update_user_profile(bob["id"], {"github_name": "Bob Mail"})
    admin = store.upsert_github_user({"id": "admin", "login": "siteadmin", "name": "Site Admin"})
    admin = store.update_user_role(admin["id"], "admin")

    with TestClient(app) as client:
        created = client.post(
            GRANTS,
            headers=_headers("alice"),
            json={"grantee_username": "bob", "scope": "all_future"},
        ).json()
        invite_notice = _notifications(store, bob["id"])[0]
        assert invite_notice["body"].startswith("alice ")

        me_before = client.get("/v1/me", headers=_session_headers(app, store, bob)).json()
        assert me_before["has_delegated_plugins"] is False
        assert me_before["can_submit_plugin"] is False

        client.post(f"{GRANTS}/{created['id']}/accept", headers=_session_headers(app, store, bob))
        me_active = client.get("/v1/me", headers=_session_headers(app, store, bob)).json()
        assert me_active["has_delegated_plugins"] is True
        assert me_active["can_submit_plugin"] is True
        assert _notifications(store, alice["id"])[0]["body"].startswith("Bob Mail ")

        revoked = client.delete(
            f"{GRANTS}/{created['id']}", headers=_session_headers(app, store, admin)
        )
        assert revoked.status_code == 200
        bob_notice = _notifications(store, bob["id"])[0]
        alice_notice = _notifications(store, alice["id"])[0]
        assert bob_notice["type"] == "plugin_grant_revoked"
        assert "Site Admin" in bob_notice["body"]
        assert alice_notice["type"] == "plugin_grant_revoked"
        assert "Site Admin" in alice_notice["body"]
        assert "Bob Mail" in alice_notice["body"]

        me_revoked = client.get("/v1/me", headers=_session_headers(app, store, bob)).json()
        assert me_revoked["has_delegated_plugins"] is False
        assert me_revoked["can_submit_plugin"] is False
        assert admin["role"] == "admin"


def test_pg_delegated_plugins_use_plugin_from_record_normalization():
    now = datetime.now(UTC)
    plugin_row = {
        "id": "p1",
        "name": "astrbot_plugin_demo",
        "display_name": "Demo",
        "desc_text": "原始描述",
        "author": "Alice",
        "repo": "https://github.com/alice/astrbot_plugin_demo",
        "repo_provider": "github",
        "repo_external_id": "21",
        "normalized_repo": "github.com/alice/astrbot_plugin_demo",
        "owner_user_id": "alice",
        "owner_github_login": "alice",
        "owner_username": "alice",
        "status": "listed",
        "tags": [],
        "stars": 0,
        "likes": 0,
        "comments_count": 0,
        "metadata": {"cdn_enabled": True, "repo_version": "v1.2.0"},
        "category": "utility",
        "category_source": "user",
        "created_at": now,
        "updated_at": now,
        "version_updated_at": now,
    }
    grant_row = _pg_grant_row(status="active", scope="all_future")

    class PluginPool:
        async def fetch(self, sql: str, *args):
            assert "JOIN market_users ou" in sql
            return [grant_row]

        def acquire(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def fetch_plugins(self, sql: str, *args):
            if "FROM plugin_management_grant_plugins" in sql:
                return []
            if "FROM market_plugins" in sql:
                assert "desc" not in plugin_row
                return [plugin_row]
            return []

        async def fetchrow(self, sql: str, *args):
            return None

    pool = PluginPool()
    original_fetch = pool.fetch

    async def dispatch_fetch(sql: str, *args):
        if "JOIN market_users ou" in sql:
            return await original_fetch(sql, *args)
        return await pool.fetch_plugins(sql, *args)

    pool.fetch = dispatch_fetch  # type: ignore[method-assign]
    store = PgRedisMarketStore("postgresql://unused", "redis://unused", 60)
    store.pool = pool  # type: ignore[assignment]

    async def scenario() -> None:
        items = await store.list_delegated_plugins_for_user("bob")
        assert len(items) == 1
        item = items[0]
        assert item["desc"] == "原始描述"
        assert "desc_text" not in item
        assert item["repo_version"] == "v1.2.0"
        assert item["cdn_enabled"] is True
        assert item["management_role"] == "collaborator"
        assert item["delegated_owner_username"] == "alice"

    asyncio.run(scenario())


def test_collaborator_with_own_github_app_falls_back_to_personal_oauth(tmp_path, private_key):
    cfg = app_settings(oauth_settings(tmp_path), private_key).with_updates(
        enable_dev_auth=True,
        web_url="https://market.example.test",
        email_provider="disabled",
        plugin_auto_approve_enabled=True,
        database_url="postgresql://unused/market",
        redis_url="redis://unused/0",
    )
    cfg = replace(
        cfg,
        artifacts=replace(
            cfg.artifacts,
            enabled=True,
            local_root=str(tmp_path / "artifacts"),
            cdn_base_url="https://cdn.example.test",
            submission_rpm=0,
        ),
    )
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "11", "login": "alice", "name": "Alice"})
    bob = store.upsert_github_user({"id": "22", "login": "bob", "name": "Bob"})
    plugin = _register(alice, store, "astrbot_plugin_demo", login="my-org")
    store.update_plugin_metadata(plugin["id"], {"repo_version": "v1.0.0"})
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "all_future", [])
    store.accept_plugin_management_grant(grant["id"], bob["id"])

    # Bob has his own GitHub App installation covering the repo, while Alice has none.
    raw = github_repo(full_name="my-org/astrbot_plugin_demo")
    asyncio.run(install(store, bob, raw))

    async def seed_oauth() -> dict:
        session = store.create_session(bob["id"])
        await save_authorization(store, cfg, session["token"], bob["id"], "22", "bob", "bob-token")
        return session

    bob_session = asyncio.run(seed_oauth())
    app = create_app(cfg, store)
    app.state.github_app_transport = _app_transport_repos(raw)

    def oauth_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer bob-token"
        return httpx.Response(
            200,
            json=github_repo(
                full_name="my-org/astrbot_plugin_demo",
                owner={"id": 10, "login": "my-org", "type": "Organization"},
                permissions={"push": True},
            ),
        )

    app.state.github_access_factory = lambda s, c, u, r: GithubRepositoryAccess(
        s, c, u, r, transport=httpx.MockTransport(oauth_handler)
    )

    with TestClient(app) as client:
        client.cookies.set(cfg.session_cookie_name, bob_session["token"])
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "app.main.fetch_plugin_github_metadata",
                AsyncMock(
                    return_value={
                        "version": "v1.0.0",
                        "_review_source": ReviewSource(
                            "https://github.com/my-org/astrbot_plugin_demo",
                            "default_branch",
                            "main",
                            "a" * 40,
                            repo_external_id="21",
                        ),
                    }
                ),
            )
            cdn_on = client.patch(f"/v1/plugins/{plugin['id']}/cdn", json={"enabled": True})
            assert cdn_on.status_code == 200, cdn_on.text
            sub = asyncio.run(CdnSubscriptions(store).get(plugin["id"]))
            assert sub["authorization"]["auth_source"] == "oauth"
            assert sub["authorization"]["management_grant_id"] == grant["id"]

            submitted = client.post(
                "/v1/plugins/submissions",
                json={
                    "owner_user_id": alice["id"],
                    "name": "astrbot_plugin_demo",
                    "repo": "https://github.com/my-org/astrbot_plugin_demo",
                    "desc": "代提交 CDN 插件",
                    "author": "Alice",
                    "cdn_enabled": True,
                },
            )
            assert submitted.status_code == 201, submitted.text
            created = submitted.json()
            assert created["owner_user_id"] == alice["id"]
            created_sub = asyncio.run(CdnSubscriptions(store).get(created["id"]))
            assert created_sub["authorization"]["auth_source"] == "oauth"
            assert created_sub["authorization"]["verification_method"] == "oauth"
            assert created_sub["authorization"]["management_grant_id"] == grant["id"]


def test_rereview_consent_supports_collaborator_oauth_subscription_and_revocation():
    from app.artifacts.author_rereview_store import Consent, _locked_target
    from app.artifacts.whitelist import matches_authorized_repository
    from app.plugin_grant_store import require_active_delegated_grant

    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "1", "login": "alice"})
    bob = store.upsert_github_user({"id": "2", "login": "bob"})
    plugin = _register(alice, store, "astrbot_plugin_demo")
    store.update_plugin_metadata(
        plugin["id"],
        {
            "repo_external_id": "21",
            "cdn_enabled": True,
            "cdn_generation": 1,
        },
    )
    plugin = store.get_plugin(plugin["id"])
    grant = store.create_plugin_management_grant(alice["id"], bob["id"], "all_future", [])
    store.accept_plugin_management_grant(grant["id"], bob["id"])

    oauth_proof = {
        "id": "21",
        "owner_id": "1",
        "user_id": bob["id"],
        "plugin_owner_user_id": alice["id"],
        "repo": plugin["repo"],
        "normalized_repo": plugin["repo"],
        "provider": "github",
        "verification_method": "oauth",
        "management_grant_id": grant["id"],
        "binding_generation": 1,
        "github_user_id": "2",
    }
    subscription = {
        "plugin_id": plugin["id"],
        "generation": 1,
        "state": "submitted",
        "authorization": oauth_proof,
    }

    # Whitelist matching stays strict and does not accept delegated OAuth snapshots.
    assert matches_authorized_repository(oauth_proof, plugin["repo"], alice["id"], "21") is False
    collaborator_consent = Consent.from_plugin(
        plugin, bob["id"], subscription, owner_user_id=alice["id"], grant_id=grant["id"]
    )
    owner_consent = Consent.from_plugin(
        plugin, alice["id"], subscription, owner_user_id=alice["id"]
    )
    assert collaborator_consent.actor_id == bob["id"]
    assert owner_consent.actor_id == alice["id"]

    with pytest.raises(HTTPException) as missing_grant:
        Consent.from_plugin(
            plugin,
            alice["id"],
            {
                **subscription,
                "authorization": {
                    k: v for k, v in oauth_proof.items() if k != "management_grant_id"
                },
            },
            owner_user_id=alice["id"],
        )
    assert missing_grant.value.detail["code"] == "cdn_authorization_required"

    class RereviewDb:
        def __init__(self) -> None:
            self.grant_active = True
            self.identity_args = None

        async def fetchrow(self, sql: str, *args):
            if "FROM plugin_artifacts a JOIN market_plugins p" in sql:
                return {
                    "id": "a1",
                    "plugin_id": plugin["id"],
                    "owner_user_id": alice["id"],
                    "source_repo": plugin["repo"],
                    "repo": plugin["repo"],
                    "repo_provider": "github",
                    "normalized_repo": plugin["normalized_repo"],
                    "repo_external_id": "21",
                    "cdn": {"cdn_enabled": True, "cdn_generation": 1},
                }
            if "FROM plugin_cdn_subscriptions" in sql:
                return {
                    "generation": 1,
                    "state": "submitted",
                    "authorization": oauth_proof,
                }
            if "FROM market_git_repository_bindings" in sql:
                return {
                    "user_id": alice["id"],
                    "binding_generation": 3,
                    "repo_external_id": "21",
                    "owner_id": "1",
                    "provider": "github",
                    "verification_method": "oauth",
                    "installation_id": "",
                    "revoked_at": None,
                    "repo_url": plugin["repo"],
                }
            return None

        async def fetchval(self, sql: str, *args):
            if "FROM plugin_management_grants" in sql:
                return True if self.grant_active else None
            if "FROM market_oauth_identities" in sql:
                self.identity_args = args
                return "identity-1"
            return None

        async def execute(self, sql: str, *args):
            return "OK"

    owner_proof = {
        **oauth_proof,
        "user_id": alice["id"],
        "github_user_id": "1",
        "binding_generation": 3,
    }
    db = RereviewDb()
    asyncio.run(_locked_target(db, "a1", owner_consent, actor_proof=owner_proof))
    assert db.identity_args == (alice["id"], "github", "https://github.com", "1")

    db.grant_active = False
    with pytest.raises(HTTPException) as revoked_lock:
        asyncio.run(_locked_target(db, "a1", owner_consent, actor_proof=owner_proof))
    assert revoked_lock.value.status_code == 403
    assert revoked_lock.value.detail["code"] == "plugin_management_grant_revoked"

    store.revoke_plugin_management_grant(grant["id"], alice["id"])
    with pytest.raises(HTTPException) as revoked_guard:
        asyncio.run(require_active_delegated_grant(store, plugin, oauth_proof))
    assert revoked_guard.value.detail["code"] == "plugin_management_grant_revoked"
