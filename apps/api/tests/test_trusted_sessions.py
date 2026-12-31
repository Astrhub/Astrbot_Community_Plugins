from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from redis.exceptions import ConnectionError as RedisConnectionError

import app.main as main_module
from app.config import (
    DEFAULT_SESSION_MAX_AGE_SECONDS,
    DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS,
    MAX_COOKIE_MAX_AGE_SECONDS,
    load_settings,
)
from app.git_sources.models import OAuthTokenSet, OAuthUserProfile
from app.sessions import hash_session_token, parse_device_label, session_ttl_for
from app.store import InMemoryMarketStore, LocalFileMarketStore, PgRedisMarketStore
from tests.support.accounts import fixture_password_hash


TEST_CREDENTIAL_KEY = "trusted-session-test-master-key-123456"


def _make_app(
    env_overrides: dict[str, str] | None = None,
    *,
    store: InMemoryMarketStore | None = None,
) -> tuple[TestClient, InMemoryMarketStore]:
    env = {
        "PUBLIC_LOGIN_ENABLED": "true",
        "EMAIL_REGISTRATION_ENABLED": "true",
        "EMAIL_VERIFICATION_REQUIRED": "false",
        "GITHUB_LOGIN_ENABLED": "true",
        "GITHUB_CLIENT_ID": "gh-client",
        "GITHUB_CLIENT_SECRET": "gh-secret",
        "GITHUB_CALLBACK_URL": "https://market.example.com/v1/auth/github/callback",
        "GITLAB_LOGIN_ENABLED": "true",
        "GITLAB_CLIENT_ID": "gl-client",
        "GITLAB_CLIENT_SECRET": "gl-secret",
        "GITLAB_CALLBACK_URL": "https://market.example.com/v1/auth/oauth/gitlab/callback",
        "OAUTH_CREDENTIAL_KEY": TEST_CREDENTIAL_KEY,
        "WEB_URL": "https://market.example.com",
        "ENABLE_DEV_AUTH": "false",
        "ARTIFACTS_ENABLED": "false",
    }
    if env_overrides:
        env.update(env_overrides)
    settings = load_settings(env)
    backing = store or InMemoryMarketStore(session_ttl_seconds=settings.session_max_age_seconds)
    app = main_module.create_app(settings=settings, store=backing)
    return TestClient(app), backing


def _app(client: TestClient) -> FastAPI:
    app = client.app
    assert isinstance(app, FastAPI)
    return app


def _require_record(record: dict[str, Any] | None) -> dict[str, Any]:
    if record is None:
        raise AssertionError("Expected store record")
    return record


def _cookie_max_age(response: Any, cookie_name: str) -> int | None:
    headers = response.headers.get_list("set-cookie")
    for header in headers:
        if not header.startswith(f"{cookie_name}="):
            continue
        match = re.search(r"Max-Age=(\d+)", header, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
    return None


@pytest.mark.unit
def test_parse_device_label_and_config_bounds() -> None:
    assert (
        parse_device_label(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0"
        )
        == "Edge · Windows"
    )
    assert (
        parse_device_label(
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
        )
        == "Safari · iPhone"
    )
    assert parse_device_label("") == "未知设备"

    clamped = load_settings({"TRUSTED_SESSION_MAX_AGE_SECONDS": str(60 * 60 * 24 * 999)})
    assert clamped.session_max_age_seconds == DEFAULT_SESSION_MAX_AGE_SECONDS
    assert clamped.trusted_session_max_age_seconds == MAX_COOKIE_MAX_AGE_SECONDS

    shorter_trusted = load_settings(
        {
            "SESSION_MAX_AGE_SECONDS": "604800",
            "TRUSTED_SESSION_MAX_AGE_SECONDS": "86400",
        }
    )
    assert session_ttl_for(shorter_trusted, trusted=False) == 604800
    assert session_ttl_for(shorter_trusted, trusted=True) == 86400


@pytest.mark.unit
def test_password_login_cookie_duration_regular_vs_trusted_and_core_admin() -> None:
    client, store = _make_app()
    cookie_name = _app(client).state.settings.session_cookie_name
    store.create_internal_admin("rootadmin", fixture_password_hash("adminpass123"))
    store.create_email_user(
        username="alice",
        email="alice@example.com",
        password_hash=fixture_password_hash("alicepass123"),
    )

    regular = client.post(
        "/v1/auth/internal/login",
        json={"username": "alice", "password": "alicepass123"},
        headers={"user-agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/131.0"},
    )
    assert regular.status_code == 200
    assert _cookie_max_age(regular, cookie_name) == DEFAULT_SESSION_MAX_AGE_SECONDS
    regular_session = regular.json()["session"]
    assert regular_session["trusted"] is False
    assert regular_session["device_label"] == "Firefox · Linux"
    assert "token" not in regular_session
    assert "token_hash" not in regular_session

    trusted_client = TestClient(_app(client))
    trusted = trusted_client.post(
        "/v1/auth/internal/login",
        json={"username": "rootadmin", "password": "adminpass123", "trust_device": True},
        headers={
            "user-agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        },
    )
    assert trusted.status_code == 200
    assert _cookie_max_age(trusted, cookie_name) == DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS
    trusted_session = trusted.json()["session"]
    assert trusted_session["trusted"] is True
    assert trusted_session["device_label"] == "Chrome · macOS"
    assert "token" not in trusted_session

    # Only SHA-256 hashes are kept in store state.
    assert all("token" not in item and item["token_hash"] for item in store.state["sessions"])

    session_check = trusted_client.get("/v1/auth/session")
    assert session_check.status_code == 200
    assert session_check.json()["session"]["trusted"] is True
    assert session_check.json()["session"]["is_current"] is True


@pytest.mark.unit
def test_email_direct_register_honors_trust_device() -> None:
    client, _store = _make_app()
    cookie_name = _app(client).state.settings.session_cookie_name

    res = client.post(
        "/v1/auth/email/register",
        json={
            "username": "newdev",
            "email": "newdev@example.com",
            "password": "password123",
            "trust_device": True,
        },
    )
    assert res.status_code == 201
    assert _cookie_max_age(res, cookie_name) == DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS
    assert res.json()["session"]["trusted"] is True
    assert "token" not in res.json()["session"]


@pytest.mark.unit
def test_fixed_absolute_expiry_is_not_extended_on_access() -> None:
    store = InMemoryMarketStore(session_ttl_seconds=60)
    user = store.create_email_user(
        username="bob",
        email="bob@example.com",
        password_hash=fixture_password_hash("password123"),
    )
    created = store.create_session(user["id"], trusted=False, ttl_seconds=120)
    initial_expires_at = created["expires_at"]

    assert store.get_user_by_session(created["token"]) is not None
    stored = store.state["sessions"][0]
    assert stored["expires_at"] == initial_expires_at

    # Expire the session and verify access fails immediately.
    stored["expires_at"] = (
        (datetime.now(UTC) - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
    )
    assert store.get_user_by_session(created["token"]) is None
    assert store.state["sessions"] == []


@pytest.mark.unit
def test_github_and_third_party_oauth_trust_device_and_bind_preserves_session(
    monkeypatch: Any,
) -> None:
    client, store = _make_app()
    cfg = _app(client).state.settings
    cookie_name = cfg.session_cookie_name

    async def fake_exchange(_settings: Any, _code: str) -> str:
        return "gho_fake_token"

    async def fake_profile(_token: str) -> dict[str, Any]:
        return {"id": 1001, "login": "octo", "name": "Octo", "email": "octo@example.com"}

    monkeypatch.setattr(main_module, "exchange_github_code", fake_exchange)
    monkeypatch.setattr(main_module, "fetch_github_profile", fake_profile)

    # 1. Login via GitHub with trust_device=1
    login_resp = client.get(
        "/v1/auth/oauth/github/login?next=/submit&trust_device=1",
        follow_redirects=False,
    )
    assert login_resp.status_code == 302
    assert "trust_device=1" in login_resp.headers["location"]

    gh_login = client.get(login_resp.headers["location"], follow_redirects=False)
    assert gh_login.status_code in {302, 307}
    state = client.cookies[cfg.oauth_state_cookie_name]
    assert client.cookies["github_oauth_trust_device"] == "1"

    cb = client.get(f"/v1/auth/github/callback?code=abc&state={state}", follow_redirects=False)
    assert cb.status_code in {302, 307}
    assert _cookie_max_age(cb, cookie_name) == DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS
    trusted_token = client.cookies[cookie_name]
    assert trusted_token
    assert _require_record(store.get_session_by_token(trusted_token))["trusted"] is True

    # 2. Already logged-in user binds GitLab without trust_device -> must preserve 1-year session!
    class FakeGitLabAdapter:
        def build_authorize_url(self, *, state: str) -> str:
            return f"https://gitlab.com/oauth/authorize?state={state}"

        async def exchange_code(self, code: str) -> OAuthTokenSet:
            return OAuthTokenSet(
                provider="gitlab",
                access_token="gl_token",
                refresh_token="gl_refresh",
                scope="read_user",
                provider_user_id="9001",
                provider_login="octo_gl",
            )

        async def fetch_user_profile(self, access_token: str) -> OAuthUserProfile:
            return OAuthUserProfile(
                provider="gitlab",
                instance_url="https://gitlab.com",
                provider_user_id="9001",
                provider_login="octo_gl",
                display_name="Octo GL",
                email="octo@example.com",
            )

    _app(client).state.git_provider_adapter_factory = lambda _settings, _provider: (
        FakeGitLabAdapter()
    )
    gl_start = client.get(
        "/v1/auth/oauth/gitlab/login?next=/settings/personal", follow_redirects=False
    )
    assert gl_start.status_code == 302
    gl_state = client.cookies[f"{cfg.oauth_state_cookie_name}_gitlab"]
    gl_cb = client.get(
        f"/v1/auth/oauth/gitlab/callback?code=glcode&state={gl_state}",
        follow_redirects=False,
    )
    assert gl_cb.status_code == 302
    assert client.cookies[cookie_name] == trusted_token
    sessions = client.get("/v1/me/sessions").json()["items"]
    assert len(sessions) == 1
    assert sessions[0]["trusted"] is True


@pytest.mark.unit
def test_session_management_endpoints_ownership_cache_headers_and_openapi() -> None:
    client_a1, store = _make_app()
    alice = store.create_email_user(
        username="alice",
        email="alice@example.com",
        password_hash=fixture_password_hash("password123"),
    )
    store.create_email_user(
        username="bob",
        email="bob@example.com",
        password_hash=fixture_password_hash("password123"),
    )

    # Alice logs in on 3 devices (1 trusted, 2 regular)
    r1 = client_a1.post(
        "/v1/auth/internal/login",
        json={"username": "alice", "password": "password123", "trust_device": True},
        headers={"user-agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/131.0.0.0"},
    )
    assert r1.status_code == 200
    a1_id = r1.json()["session"]["id"]

    client_a2 = TestClient(_app(client_a1))
    r2 = client_a2.post(
        "/v1/auth/internal/login",
        json={"username": "alice", "password": "password123", "trust_device": False},
        headers={"user-agent": "Mozilla/5.0 (Android 14) Chrome/131.0.0.0"},
    )
    assert r2.status_code == 200
    a2_id = r2.json()["session"]["id"]

    client_a3 = TestClient(_app(client_a1))
    r3 = client_a3.post(
        "/v1/auth/internal/login",
        json={"username": "alice", "password": "password123", "trust_device": True},
    )
    assert r3.status_code == 200

    # List sessions from device 1
    listing = client_a1.get("/v1/me/sessions")
    assert listing.status_code == 200
    assert listing.headers["cache-control"] == "private, no-store"
    items = listing.json()["items"]
    assert len(items) == 3
    by_id = {item["id"]: item for item in items}
    assert by_id[a1_id]["is_current"] is True
    assert by_id[a1_id]["trusted"] is True
    assert by_id[a2_id]["is_current"] is False
    assert by_id[a2_id]["trusted"] is False
    assert all("token" not in item and "token_hash" not in item for item in items)

    # Bob cannot revoke Alice's session
    client_bob = TestClient(_app(client_a1))
    assert (
        client_bob.post(
            "/v1/auth/internal/login",
            json={"username": "bob", "password": "password123"},
        ).status_code
        == 200
    )
    forbidden = client_bob.delete(f"/v1/me/sessions/{a2_id}")
    assert forbidden.status_code == 404
    assert client_a2.get("/v1/me").status_code == 200

    # Cross-site requests to session-revocation endpoints are rejected even with valid cookies
    evil_revoke_others = client_a1.post(
        "/v1/me/sessions/revoke-others",
        headers={"origin": "https://evil.example"},
    )
    assert evil_revoke_others.status_code == 403
    assert evil_revoke_others.json()["code"] == "untrusted_origin"

    null_origin_revoke = client_a1.post(
        "/v1/me/sessions/revoke-others",
        headers={"origin": "null"},
    )
    assert null_origin_revoke.status_code == 403

    cross_site_fetch = client_a1.delete(
        f"/v1/me/sessions/{a2_id}",
        headers={"sec-fetch-site": "cross-site"},
    )
    assert cross_site_fetch.status_code == 403
    assert client_a2.get("/v1/me").status_code == 200

    # Trusted origin matching WEB_URL succeeds, and expired sessions are excluded from revoked_count
    expired_session = store.create_session(alice["id"], ttl_seconds=60)
    expired_record = store._find_session_by_token_hash(expired_session["token_hash"])
    assert expired_record is not None
    expired_record["expires_at"] = (
        (datetime.now(UTC) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    )

    # Alice revokes device 2
    revoked_other = client_a1.delete(
        f"/v1/me/sessions/{a2_id}",
        headers={"origin": "https://market.example.com"},
    )
    assert revoked_other.status_code == 200
    assert revoked_other.headers["cache-control"] == "private, no-store"
    assert revoked_other.json() == {"revoked": True, "is_current": False}
    assert client_a2.get("/v1/me").status_code == 401
    assert client_a1.get("/v1/me").status_code == 200

    # Alice revokes all other sessions (kicks device 3, excludes already-expired session from count)
    revoked_others = client_a1.post(
        "/v1/me/sessions/revoke-others",
        headers={"origin": "https://market.example.com"},
    )
    assert revoked_others.status_code == 200
    assert revoked_others.headers["cache-control"] == "private, no-store"
    assert revoked_others.json() == {"revoked_count": 1}
    assert client_a3.get("/v1/me").status_code == 401
    assert len(client_a1.get("/v1/me/sessions").json()["items"]) == 1

    # OpenAPI hides /v1/me/sessions from guests, exposes to authenticated users
    anon_client = TestClient(_app(client_a1))
    public_openapi = anon_client.get("/openapi.json").json()
    assert "/v1/me/sessions" not in public_openapi["paths"]
    user_openapi = client_a1.get("/openapi.json").json()
    assert "/v1/me/sessions" in user_openapi["paths"]

    # Password change revokes other devices and keeps current device's trusted status
    client_a4 = TestClient(_app(client_a1))
    assert (
        client_a4.post(
            "/v1/auth/internal/login",
            json={"username": "alice", "password": "password123", "trust_device": True},
        ).status_code
        == 200
    )
    cookie_name = _app(client_a1).state.settings.session_cookie_name
    pw_resp = client_a1.post(
        "/v1/me/password",
        json={"current_password": "password123", "new_password": "newpassword456"},
    )
    assert pw_resp.status_code == 200
    assert _cookie_max_age(pw_resp, cookie_name) == DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS
    assert client_a4.get("/v1/me").status_code == 401
    remaining = client_a1.get("/v1/me/sessions").json()["items"]
    assert len(remaining) == 1
    assert remaining[0]["trusted"] is True
    assert remaining[0]["is_current"] is True

    # Revoking current device clears cookie and logs out
    revoke_self = client_a1.delete(f"/v1/me/sessions/{remaining[0]['id']}")
    assert revoke_self.status_code == 200
    assert revoke_self.json() == {"revoked": True, "is_current": True}
    assert client_a1.get("/v1/me").status_code == 401
    assert alice["id"]


@pytest.mark.unit
def test_local_file_store_migrates_legacy_sessions_and_persists_trusted_devices(
    tmp_path: Path,
) -> None:
    data_path = tmp_path / "market-state.json"
    store = LocalFileMarketStore(data_path, session_ttl_seconds=60)
    store.connect()
    admin = store.create_internal_admin("owner", fixture_password_hash("password123"))
    trusted = store.create_session(
        admin["id"],
        trusted=True,
        ttl_seconds=DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS,
        user_agent="Mozilla/5.0 (Windows NT 10.0) Chrome/131.0.0.0",
        ip_address="127.0.0.1",
    )
    store.close()

    # Inject a legacy plaintext session without expires_at to verify migration on load.
    raw = json.loads(data_path.read_text(encoding="utf-8"))
    created_iso = (datetime.now(UTC) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    raw["sessions"].append(
        {
            "token": "sess_legacy_token_abc",
            "user_id": admin["id"],
            "session_version": 1,
            "created_at": created_iso,
            "last_seen_at": created_iso,
        }
    )
    data_path.write_text(json.dumps(raw), encoding="utf-8")

    # connect() must immediately scrub plaintext tokens and persist fixed expires_at on disk.
    reloaded = LocalFileMarketStore(data_path, session_ttl_seconds=3600)
    reloaded.connect()
    scrubbed_on_boot = json.loads(data_path.read_text(encoding="utf-8"))
    assert all("token" not in item for item in scrubbed_on_boot["sessions"])
    assert all(item.get("expires_at") for item in scrubbed_on_boot["sessions"])

    assert reloaded.get_user_by_session(trusted["token"]) is not None
    assert reloaded.get_user_by_session("sess_legacy_token_abc") is not None
    listed = reloaded.list_user_sessions(admin["id"])
    assert len(listed) == 2
    assert any(item["trusted"] is True for item in listed)

    # Legacy session expires based on immutable created_at even if last_seen_at is fresh.
    legacy_record = reloaded._find_session_by_token_hash(
        hash_session_token("sess_legacy_token_abc")
    )
    assert legacy_record is not None
    legacy_record.pop("expires_at", None)
    legacy_record["created_at"] = (
        (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    )
    legacy_record["last_seen_at"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    assert reloaded.get_user_by_session("sess_legacy_token_abc") is None

    # Re-create an active second session and confirm revoke_other_user_sessions removes only it.
    extra = reloaded.create_session(admin["id"], trusted=False, ttl_seconds=3600)
    revoked_count = reloaded.revoke_other_user_sessions(admin["id"], trusted["token"])
    assert revoked_count == 1
    assert reloaded.get_user_by_session(extra["token"]) is None
    assert reloaded.get_user_by_session(trusted["token"]) is not None

    persisted = json.loads(data_path.read_text(encoding="utf-8"))
    assert len(persisted["sessions"]) == 1
    assert "token" not in persisted["sessions"][0]
    assert persisted["sessions"][0]["token_hash"] == hash_session_token(trusted["token"])


@pytest.mark.integration
def test_pg_redis_store_pg_authoritative_sessions_legacy_migration_and_redis_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import AsyncExitStack
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from test_advanced_artifact_postgres import pg_connection
    from tests.support.services import isolated_database, redis_url

    async def run() -> None:
        async with AsyncExitStack() as stack:
            url = await stack.enter_async_context(isolated_database())
            store = PgRedisMarketStore(url, redis_url(), DEFAULT_SESSION_MAX_AGE_SECONDS)
            stack.push_async_callback(store.close)
            await store.connect()
            assert store.redis is not None
            db = await stack.enter_async_context(pg_connection(url))
            user = await store.create_email_user(
                username="alice", email="alice@example.test", password_hash="old-hash"
            )
            uid = user["id"]
            token = f"sess_{uuid4().hex}"
            key = store._legacy_session_key(token)
            stack.push_async_callback(store.redis.delete, key)
            created_at = datetime.now(UTC).isoformat()
            legacy = json.dumps(
                {
                    "token": token,
                    "user_id": uid,
                    "session_version": user["session_version"],
                    "created_at": created_at,
                    "last_seen_at": created_at,
                }
            )
            orphan = json.dumps({**json.loads(legacy), "user_id": "deleted"})
            await store.redis.set(key, orphan, ex=300)
            assert await store.get_user_by_session(token, read_only=True) is None
            assert await store.redis.get(key) == orphan
            assert await store.get_session_by_token(token) is None
            assert await store.redis.get(key) is None

            await store.redis.set(key, legacy, ex=300)
            readonly = await store.get_user_by_session(token, read_only=True)
            assert readonly and readonly["id"] == uid
            assert await db.fetchval("SELECT count(*) FROM market_user_sessions") == 0
            assert await store.redis.get(key) == legacy

            # A revoked PostgreSQL session must take precedence over a stale Redis copy.
            revoked = await store.create_session(uid, token=token)
            await store.revoke_user_session(uid, revoked["id"])
            assert await store.get_user_by_session(token, read_only=True) is None
            assert await store.get_session_by_token(token) is None
            assert await store.redis.get(key) == legacy
            await db.execute("DELETE FROM market_user_sessions WHERE id = $1", revoked["id"])
            migrated = await store.get_user_by_session(token)
            assert migrated and migrated["id"] == uid
            assert await store.redis.get(key) is None
            assert await db.fetchval(
                "SELECT token_hash FROM market_user_sessions WHERE user_id = $1", uid
            ) == hash_session_token(token)
            assert len(await store.list_user_sessions(uid)) == 1

            # Only this store's cache client fails; PostgreSQL remains authoritative.
            with monkeypatch.context() as outage:
                unavailable = AsyncMock(side_effect=RedisConnectionError("redis unavailable"))
                outage.setattr(store.redis, "execute_command", unavailable)
                trusted = await store.create_session(
                    uid,
                    trusted=True,
                    ttl_seconds=DEFAULT_TRUSTED_SESSION_MAX_AGE_SECONDS,
                    user_agent="Mozilla/5.0 (Windows NT 10.0) Chrome/131.0.0.0",
                    ip_address="203.0.113.10",
                )
                assert (
                    _require_record(await store.get_user_by_session(trusted["token"]))["id"] == uid
                )
                await db.execute(
                    "INSERT INTO market_user_sessions (id, user_id, token_hash, expires_at) "
                    "VALUES ('expired', $1, $2, now() - interval '1 day')",
                    uid,
                    hash_session_token("sess_expired_raw"),
                )
                assert await store.revoke_other_user_sessions(uid, trusted["token"]) == 1
                assert await store.get_user_by_session(token) is None
                assert await db.fetchval(
                    "SELECT revoked_at IS NULL FROM market_user_sessions WHERE id = 'expired'"
                )
                assert (
                    _require_record(await store.get_user_by_session(trusted["token"]))["id"] == uid
                )
                updated = await store.set_user_password(uid, "new-hash", bump_session_version=True)
                assert updated and updated["session_version"] == user["session_version"] + 1
                assert await store.get_user_by_session(trusted["token"]) is None
                unavailable.assert_awaited()

            fresh = await store.create_session(uid, trusted=True, ttl_seconds=3600)
            rows = await db.fetch("SELECT id FROM market_user_sessions WHERE user_id = $1", uid)
            assert [row["id"] for row in rows] == [fresh["id"]]
            await db.execute(
                "UPDATE market_user_sessions SET last_seen_at = now() - interval '1 hour' "
                "WHERE id = $1",
                fresh["id"],
            )
            load_session = store._load_active_session_by_token

            async def revoke_after_read(raw_token: str, *, read_only: bool = False):
                loaded = await load_session(raw_token, read_only=read_only)
                assert loaded is not None
                await db.execute(
                    "UPDATE market_user_sessions SET revoked_at = now() WHERE id = $1", fresh["id"]
                )
                return loaded

            with monkeypatch.context() as race:
                race.setattr(store, "_load_active_session_by_token", revoke_after_read)
                assert await store.get_user_by_session(fresh["token"]) is None

    asyncio.run(run())
