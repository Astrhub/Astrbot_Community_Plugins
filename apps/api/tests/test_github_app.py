import asyncio
import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from starlette.requests import Request
from starlette.types import Scope

from app import github_app as github
from app.config import load_settings
from app.github_app_routes import STATE_COOKIE
from app.main import create_app
from app.openapi_filter import filter_openapi_by_role
from app.store import LocalFileMarketStore

pytestmark = pytest.mark.unit

INSTALL = "/v1/auth/github-app/install"
CALLBACK = "/v1/auth/github-app/callback"
INSTALLATIONS = "/v1/me/github-app/installations"
ONE = INSTALLATIONS + "/17"
HOOK = "/v1/webhooks/github-app"
REPO = "https://github.com/team/astrbot_plugin_demo"


def _request_for(app: FastAPI) -> Request:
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


def check(response, status=200):
    assert response.headers["cache-control"] == "private, no-store"
    assert response.status_code == status, response.text
    return response


def _error_code(detail: object) -> str:
    assert isinstance(detail, dict)
    code = detail["code"]
    assert isinstance(code, str)
    return code


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def settings(tmp_path, key):
    github._credentials.cache_clear()
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "absent.env"),
            "WEB_URL": "https://market.example",
            "GITHUB_APP_ENABLED": "true",
            "GITHUB_APP_ID": "9",
            "GITHUB_APP_SLUG": "test-market",
            "GITHUB_APP_CLIENT_ID": "test-client",
            "GITHUB_APP_CLIENT_SECRET": "test-secret",
            "GITHUB_APP_WEBHOOK_SECRET": "test-hook",
            "GITHUB_APP_PRIVATE_KEY": pem.decode(),
            "GITHUB_APP_CALLBACK_URL": "https://market.example" + CALLBACK,
        }
    )


def repository(rid=81, name="astrbot_plugin_demo", **changes):
    return {
        "id": rid,
        "name": name,
        "full_name": "Team/" + name,
        "owner": {"id": 21, "login": "Team", "type": "Organization"},
        "default_branch": "main",
        "private": False,
        "archived": False,
        "disabled": False,
        **changes,
    }


class GitHub:
    def __init__(self):
        self.actor = {"id": 11, "login": "alice"}
        self.installation = {
            "id": 17,
            "app_id": 9,
            "account": {"id": 21, "login": "Team", "type": "Organization"},
            "repository_selection": "selected",
            "permissions": {"contents": "read"},
            "suspended_at": None,
        }
        self.visible = [dict(self.installation)]
        self.membership = {"state": "active", "role": "admin", "organization": {"id": 21}}
        self.repo = repository()
        self.repos = [self.repo]
        self.installation_status = 200
        self.list_status = 200
        self.on_list = None
        self.paths = []
        self.mints = 0

    def __call__(self, request):
        path = request.url.path
        self.paths.append(path)
        if path == "/login/oauth/access_token":
            assert request.method == "POST" and request.url.host == "github.com"
            form = parse_qs(request.content.decode())
            assert form == {
                "client_id": ["test-client"],
                "client_secret": ["test-secret"],
                "code": ["valid"],
                "redirect_uri": ["https://market.example" + CALLBACK],
            }
            return httpx.Response(200, json={"access_token": "user-test-token"})
        assert request.url.host == "api.github.com"
        bearer = request.headers["authorization"].removeprefix("Bearer ")
        if path.startswith("/user"):
            assert bearer == "user-test-token"
            if path == "/user":
                return httpx.Response(200, json=self.actor)
            if path == "/user/installations":
                page = int(request.url.params["page"])
                if page == 1:
                    return httpx.Response(
                        200,
                        json={"installations": [{"id": 999}]},
                        headers={
                            "Link": '<https://api.github.com/user/installations?page=2>; rel="next"'
                        },
                    )
                assert page == 2
                return httpx.Response(200, json={"installations": self.visible})
            assert path == "/user/memberships/orgs/Team"
            return httpx.Response(200, json=self.membership)
        if path.startswith("/app/"):
            assert len(bearer.split(".")) == 3
            if path == "/app/installations/17":
                return httpx.Response(self.installation_status, json=self.installation)
            assert path == "/app/installations/17/access_tokens" and request.method == "POST"
            self.mints += 1
            return httpx.Response(
                201,
                json={
                    "token": "installation-test-token",
                    "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                },
            )
        assert bearer == "installation-test-token"
        if path == "/installation/repositories":
            if self.on_list:
                self.on_list()
            return httpx.Response(self.list_status, json={"repositories": self.repos})
        assert path == "/repos/team/astrbot_plugin_demo"
        return httpx.Response(200, json=self.repo)


@pytest.fixture
def market(settings, tmp_path):
    store = LocalFileMarketStore(tmp_path / "market.json")
    store.connect()
    remote = GitHub()
    app = create_app(settings, store)
    app.state.github_app_transport = httpx.MockTransport(remote)
    client = TestClient(app, follow_redirects=False)
    user = store.upsert_github_user({"id": "11", "login": "alice"})
    token = store.create_session(user["id"])["token"]
    client.cookies.set(settings.session_cookie_name, token)
    yield SimpleNamespace(
        client=client,
        remote=remote,
        store=store,
        settings=settings,
        app=app,
        user=user,
        token=token,
    )
    client.close()


def start(market, **params):
    response = check(market.client.get(INSTALL, params=params), 302)
    target = urlsplit(response.headers["location"])
    assert (target.scheme, target.netloc, target.path) == (
        "https",
        "github.com",
        "/apps/test-market/installations/new",
    )
    state = parse_qs(target.query)["state"][0]
    assert response.cookies[STATE_COOKIE] == state
    return state


def callback(market, state):
    return market.client.get(
        CALLBACK, params={"code": "valid", "installation_id": "17", "state": state}
    )


def link(market, **params):
    return check(callback(market, start(market, **params)), 302)


def hook(market, event, action, *, delivery=None, **fields):
    body = json.dumps(
        {"installation": {"id": 17, "app_id": 9}, "action": action, **fields}
    ).encode()
    signature = hmac.new(b"test-hook", body, hashlib.sha256).hexdigest()
    return market.client.post(
        HOOK,
        content=body,
        headers={
            "X-GitHub-Delivery": delivery or action,
            "X-GitHub-Event": event,
            "X-Hub-Signature-256": "sha256=" + signature,
        },
    )


def test_install_and_callback_require_a_real_session(market):
    market.client.cookies.clear()
    for path in (INSTALL, CALLBACK + "?setup_action=request", INSTALLATIONS):
        check(
            market.client.get(
                path, headers={"Authorization": "Bearer test-key", "X-Dev-Github-Login": "alice"}
            ),
            401,
        )
    market.client.cookies.set(market.settings.session_cookie_name, "invalid-session")
    check(market.client.get(INSTALL), 401)
    assert not market.remote.paths


def test_runtime_options_override_stale_worker_settings(market):
    from app.github_authorization import require_repository_access

    link(market)
    assert market.app.state.settings.github_app_enabled is True
    assert market.app.state.settings.github_app_slug == "test-market"

    # Simulate another worker saving options while this worker keeps its in-memory settings.
    market.store.upsert_options(
        {"GITHUB_APP_ENABLED": "false", "GITHUB_APP_SLUG": "runtime-market"}
    )
    assert market.app.state.settings.github_app_enabled is True

    disabled = check(market.client.get(INSTALL), 403)
    assert disabled.json()["code"] == "github_app_disabled"
    repos = check(market.client.get("/v1/me/github/repositories"), 409)
    assert repos.json()["code"] == "github_authorization_required"

    request = _request_for(market.app)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(require_repository_access(request, market.user, REPO))
    assert exc.value.status_code == 409
    assert _error_code(exc.value.detail) == "github_authorization_required"

    market.store.upsert_options({"GITHUB_APP_ENABLED": "true"})
    response = check(market.client.get(INSTALL), 302)
    assert urlsplit(response.headers["location"]).path == "/apps/runtime-market/installations/new"

    repos = check(market.client.get("/v1/me/github/repositories"))
    assert [(item["repo"], item["auth_source"]) for item in repos.json()["items"]] == [
        (REPO, "github_app")
    ]
    proof = asyncio.run(require_repository_access(request, market.user, REPO))
    assert (proof["auth_source"], proof["installation_id"]) == ("github_app", "17")


def test_forget_installation_token_ignores_unconfigured_settings(settings):
    github._credentials.cache_clear()
    unconfigured = settings.with_updates(github_app_id="", github_app_private_key="")
    github.forget_installation_token(unconfigured, "17")
    assert github._credentials.cache_info().currsize == 0


def test_request_hint_and_missing_state_do_not_write(market):
    path = market.store.data_path
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    start(market, next="/submit?step=2&tab=app")
    response = check(market.client.get(CALLBACK, params={"setup_action": "request"}), 302)
    assert (
        response.headers["location"]
        == "https://market.example/submit?github_app_status=pending_approval"
    )
    check(market.client.get(CALLBACK, params={"installation_id": 17, "code": "valid"}), 400)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert market.remote.paths == []


def test_state_is_random_session_bound_and_consumed_once(market):
    state = start(market)
    new_state = start(market, return_to="/submit?tab=mine&github_app_status=old")
    assert state != new_state
    check(callback(market, state), 400)
    name = market.settings.session_cookie_name
    market.client.cookies.set(name, market.store.create_session(market.user["id"])["token"])
    check(callback(market, new_state), 400)
    other = market.store.upsert_github_user({"id": "22", "login": "other"})
    market.client.cookies.set(name, market.store.create_session(other["id"])["token"])
    check(callback(market, new_state), 400)
    assert market.remote.paths == []
    market.client.cookies.set(name, market.token)
    response = check(callback(market, new_state), 302)
    assert (
        response.headers["location"] == "https://market.example/submit?github_app_status=connected"
    )
    assert market.remote.paths.count("/user/installations") == 2
    market.client.cookies.set(STATE_COOKIE, new_state)
    check(callback(market, new_state), 400)
    assert market.remote.paths.count("/login/oauth/access_token") == 1


def test_state_expiry_and_return_path_allowlist(market, monkeypatch):
    from app import github_app_routes as routes

    state = start(market, return_to="https://outside.example/submit?tab=mine")
    monkeypatch.setattr(
        routes,
        "time",
        SimpleNamespace(time=lambda: int(state.split(".")[0]) + routes.STATE_TTL + 1),
    )
    check(callback(market, state), 400)
    response = check(market.client.get(CALLBACK + "?setup_action=request"), 302)
    assert (
        response.headers["location"]
        == "https://market.example/settings/personal?github_app_status=pending_approval"
    )
    assert not market.remote.paths


@pytest.mark.parametrize(
    "case",
    [
        "not_installed",
        "wrong_person",
        "member",
        "inactive",
        "other_org",
        "other_live_account",
        "suspended",
        "foreign_app",
    ],
)
def test_actor_or_account_mismatch_never_claims_installation(market, case):
    r = market.remote
    if case == "not_installed":
        r.visible.clear()
    elif case == "wrong_person":
        r.visible[0]["account"]["type"] = "User"
        r.visible[0]["permissions"] = {"push": True, "admin": True}
    elif case == "member":
        r.membership["role"] = "member"
    elif case == "inactive":
        r.membership["state"] = "pending"
    elif case == "other_org":
        r.membership["organization"]["id"] = 78
    elif case == "other_live_account":
        r.installation["account"] = {**r.installation["account"], "id": 99}
    elif case == "suspended":
        r.installation["suspended_at"] = "2026-01-01T00:00:00Z"
    elif case == "foreign_app":
        r.installation["app_id"] = 888
    response = check(callback(market, start(market)), 403)
    assert response.json()["code"] == "github_app_installation_forbidden"
    assert market.store.get_github_app_installation("17") is None
    assert r.mints == 0


def test_personal_installation_matches_actor_without_org_membership(market):
    account = market.remote.installation["account"]
    account.update(id=11, type="User", login="alice")
    link(market)
    row = market.store.get_github_app_installation("17")
    assert (row["account_id"], row["installed_by_github_id"], row["installed_by_github_login"]) == (
        "11",
        "11",
        "alice",
    )
    assert "/user/memberships/orgs/Team" not in market.remote.paths


def test_installation_list_sync_conflict_unlink_and_reclaim(market):
    remote, store = market.remote, market.store
    remote.repos += [
        repository(82, private=True),
        repository(83, archived=True),
        repository(84, disabled=True),
        repository(85, "not_a_plugin"),
        repository(86, owner={"id": 32}),
    ]
    link(market)
    result = check(market.client.get(INSTALLATIONS)).json()
    assert [i["installation_id"] for i in result["items"]] == ["17"]
    assert [r["full_name"] for r in result["repositories"]] == ["Team/astrbot_plugin_demo"]
    remote.repos = [repository(87, "astrbot_plugin_next")]
    check(market.client.post(ONE + "/sync"))
    assert [r["repo_external_id"] for r in store.list_user_github_app_repos(market.user["id"])] == [
        "87"
    ]
    other = store.upsert_github_user({"id": "22", "login": "other"})
    other_token = store.create_session(other["id"])["token"]
    name = market.settings.session_cookie_name
    market.client.cookies.set(name, other_token)
    check(callback(market, start(market)), 409)
    check(market.client.delete(ONE), 404)
    check(market.client.post(ONE + "/sync"), 404)
    market.client.cookies.set(name, market.token)
    check(market.client.delete(ONE))
    assert store.list_user_github_app_repos(market.user["id"]) == []
    assert store.get_github_app_installation("17")["status"] == "revoked"
    check(hook(market, "installation", "unsuspend"))
    assert store.get_github_app_installation("17")["status"] == "revoked"
    market.client.cookies.set(name, other_token)
    link(market)
    assert store.get_github_app_installation("17")["linked_user_id"] == other["id"]
    text = store.data_path.read_text()
    assert "installation-test-token" not in text and "user-test-token" not in text


def test_live_restored_installation_can_be_claimed_when_local_row_is_suspended(market):
    link(market)
    check(hook(market, "installation", "suspend"))
    other = market.store.upsert_github_user({"id": "22", "login": "other"})
    market.client.cookies.set(
        market.settings.session_cookie_name, market.store.create_session(other["id"])["token"]
    )
    link(market)
    row = market.store.get_github_app_installation("17")
    assert (row["status"], row["linked_user_id"]) == ("active", other["id"])


def test_openapi_filters_management_and_omits_webhook(market):
    schema = market.app.openapi()
    paths = {
        INSTALL,
        CALLBACK,
        INSTALLATIONS,
        INSTALLATIONS + "/{installation_id}",
        INSTALLATIONS + "/{installation_id}/sync",
    }
    assert paths <= filter_openapi_by_role(schema, "user")["paths"].keys()
    assert paths.isdisjoint(filter_openapi_by_role(schema, "public")["paths"])
    assert HOOK not in schema["paths"]


def test_webhook_authentication_before_delivery_record(market):
    headers = {"X-GitHub-Event": "installation", "X-GitHub-Delivery": "example"}
    for signature in (None, "sha256=00"):
        if signature:
            headers["X-Hub-Signature-256"] = signature
        check(market.client.post(HOOK, content=b"{}", headers=headers), 401)
    market.app.state.settings = market.settings.with_updates(github_app_webhook_secret="")
    check(hook(market, "installation", "suspend"), 401)
    assert not market.store.state["githubAppDeliveries"]


def bind_repo(market):
    return market.store.upsert_git_repository_binding(
        market.user["id"],
        normalized_repo=REPO,
        repo_url=REPO,
        provider="github",
        repo_external_id="81",
        owner_id="21",
        verification_method="github_app",
        installation_id="17",
    )


def test_webhook_delta_uses_live_data_and_retries_failed_delivery(market):
    link(market)
    bind_repo(market)
    market.remote.repos = [repository(99, "astrbot_plugin_new"), repository(100, private=True)]
    market.remote.list_status = 502
    fields = {"repositories_added": [{"id": 99}, {"id": 100}], "repositories_removed": [{"id": 81}]}
    check(hook(market, "installation_repositories", "added", **fields), 503)
    assert market.store.list_user_github_app_repos(market.user["id"]) == []
    assert market.store.list_git_repository_bindings(include_revoked=True)[0]["revoked_at"]
    market.remote.list_status = 200
    check(hook(market, "installation_repositories", "added", **fields))
    assert [
        r["repo_external_id"] for r in market.store.list_github_app_installation_repos("17")
    ] == ["99"]
    n = len(market.remote.paths)
    assert check(hook(market, "installation_repositories", "added", **fields)).json()["duplicate"]
    assert len(market.remote.paths) == n


@pytest.mark.parametrize("source", ["webhook", "sync"])
def test_suspend_resume_delete_preserve_revocation(market, source):
    link(market)
    bind_repo(market)
    for status, action in [
        ("suspended", "suspend"),
        ("active", "unsuspend"),
        ("deleted", "deleted"),
    ]:
        market.remote.installation["suspended_at"] = (
            "2026-01-01T00:00:00Z" if status == "suspended" else None
        )
        market.remote.installation_status = 404 if status == "deleted" else 200
        response = (
            hook(market, "installation", action)
            if source == "webhook"
            else market.client.post(ONE + "/sync")
        )
        check(response)
        assert market.store.get_github_app_installation("17")["status"] == status
        assert bool(market.store.list_user_github_app_repos(market.user["id"])) == (
            status == "active"
        )
        assert market.store.list_git_repository_bindings(include_revoked=True)[0]["revoked_at"]
    check(hook(market, "installation", "unsuspend", delivery="late"))
    check(market.client.delete(ONE))
    assert market.store.get_github_app_installation("17")["status"] == "deleted"


def test_removed_webhook_revokes_without_github_network(market):
    link(market)
    bind_repo(market)
    calls = list(market.remote.paths)
    check(hook(market, "installation_repositories", "removed", repositories_removed=[{"id": 81}]))
    assert market.remote.paths == calls
    assert not market.store.list_user_github_app_repos(market.user["id"])
    assert market.store.list_git_repository_bindings(include_revoked=True)[0]["revoked_at"]


@pytest.mark.parametrize("previously_revoked", [False, True])
def test_late_claim_cannot_overwrite_a_concurrent_suspension(market, previously_revoked):
    if previously_revoked:
        link(market)
        check(market.client.delete(ONE))

    def claim_then_suspend():
        previous = market.store.get_github_app_installation("17")
        market.store.upsert_github_app_installation(
            {
                "installation_id": "17",
                "app_id": "9",
                "account_id": "21",
                "account_login": "Team",
                "account_type": "Organization",
                "linked_user_id": market.user["id"],
                "repository_selection": "selected",
            },
            repos=[],
            expected_updated_at=previous["updated_at"] if previous else None,
        )
        market.store.revoke_github_app_installation("17", status="suspended", reason="suspended")

    market.remote.on_list = claim_then_suspend
    check(callback(market, start(market)), 409)
    assert market.store.get_github_app_installation("17")["status"] == "suspended"
    assert not market.store.list_user_github_app_repos(market.user["id"])


def test_inflight_sync_cannot_undo_simultaneous_unlink(market):
    link(market)
    market.remote.on_list = lambda: market.store.revoke_github_app_installation(
        "17", linked_user_id=market.user["id"]
    )
    check(market.client.post(ONE + "/sync"), 409)
    assert market.store.get_github_app_installation("17")["status"] == "revoked"
    assert not market.store.list_user_github_app_repos(market.user["id"])


@pytest.mark.parametrize(
    "fmt", [serialization.PrivateFormat.TraditionalOpenSSL, serialization.PrivateFormat.PKCS8]
)
def test_rs256_signature_and_both_token_refresh_windows(key, settings, fmt, monkeypatch):
    pem = key.private_bytes(serialization.Encoding.PEM, fmt, serialization.NoEncryption()).decode()
    settings = settings.with_updates(github_app_private_key=pem)
    now = 1_800_000_000
    monkeypatch.setattr(github, "time", SimpleNamespace(time=lambda: now))
    jwts = []

    def decode(value):
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

    async def mint(request):
        await asyncio.sleep(0)
        assert request.method == "POST" and request.url.path.endswith("/access_tokens")
        jwt = request.headers["authorization"].removeprefix("Bearer ")
        header, claims, signature = jwt.split(".")
        key.public_key().verify(
            decode(signature), f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        assert json.loads(decode(header))["alg"] == "RS256"
        claims = json.loads(decode(claims))
        assert claims["iss"] == "9" and claims["iat"] <= now < claims["exp"] <= now + 600
        jwts.append(jwt)
        return httpx.Response(
            201,
            json={
                "token": f"mint-{len(jwts)}",
                "expires_at": datetime.fromtimestamp(now + 3600, UTC).isoformat(),
            },
        )

    async def run():
        nonlocal now
        transport = httpx.MockTransport(mint)

        async def token(iid):
            return await github.get_installation_token(settings, iid, transport=transport)

        assert await asyncio.gather(token("17"), token("17")) == ["mint-1", "mint-1"]
        assert await token("18") == "mint-2"
        assert jwts[0] == jwts[1]
        cached = github._app(settings)
        assert "mint-1" not in repr(cached.installations["17"])
        for value in ("PRIVATE KEY-----", jwts[0], "mint-1", "mint-2"):
            assert value not in repr(cached)
        now += 500
        assert await token("19") == "mint-3" and jwts[2] != jwts[1]
        now += 2799
        assert await token("17") == "mint-1"
        now += 1
        assert await token("17") == "mint-4"
        github.forget_installation_token(settings, "17")
        assert await token("17") == "mint-5"

    asyncio.run(run())


def test_inflight_token_mint_cannot_refill_revoked_cache(settings):
    async def run():
        started, finish = asyncio.Event(), asyncio.Event()
        calls = 0

        async def mint(request):
            nonlocal calls
            calls += 1
            started.set()
            await finish.wait()
            return httpx.Response(
                201,
                json={
                    "token": f"token-{calls}",
                    "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                },
            )

        transport = httpx.MockTransport(mint)
        task = asyncio.create_task(
            github.get_installation_token(settings, "17", transport=transport)
        )
        await started.wait()
        github.forget_installation_token(settings, "17")
        finish.set()
        with pytest.raises(HTTPException) as error:
            await task
        assert error.value.status_code == 403
        assert await github.get_installation_token(settings, "17", transport=transport) == "token-2"

    asyncio.run(run())


def test_raw_and_proof_require_current_installation_membership(settings):
    remote = GitHub()
    options = {"transport": httpx.MockTransport(remote)}
    args = (settings, "17", REPO, "81")
    raw = asyncio.run(github.fetch_installation_repository_data(*args, **options))
    assert raw == remote.repo and raw["default_branch"] == "main"
    proof = asyncio.run(github.verify_installation_repository(*args, **options))
    assert (
        proof["id"],
        proof["repo_external_id"],
        proof["owner_id"],
        proof["installation_id"],
    ) == ("81", "81", "21", "17")
    assert proof["repo"] == proof["normalized_repo"] == REPO
    assert proof["full_name"] == raw["full_name"] and proof["verification_method"] == "github_app"
    assert proof["permission_level"] == "read"
    assert datetime.fromisoformat(proof["verified_at"]).utcoffset() == timedelta(0)
    assert "token" not in json.dumps(proof)
    with pytest.raises(HTTPException) as error:
        asyncio.run(github.verify_installation_repository(settings, "17", REPO, "82", **options))
    assert error.value.status_code == 409
    for rows in (
        [],
        [repository(99)],
        [repository(owner={"id": 42})],
        [repository(archived=True)],
        [repository(name="astrbot_plugin_other")],
    ):
        remote.repos = rows
        with pytest.raises(HTTPException) as error:
            asyncio.run(github.fetch_installation_repository_data(*args, **options))
        assert error.value.status_code == 403
