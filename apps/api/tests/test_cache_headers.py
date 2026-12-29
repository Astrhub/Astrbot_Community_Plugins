"""Origin Cache-Control classification for static assets, feeds, APIs and plugin grants."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.main import cache_control_for_path, create_app
from app.store import InMemoryMarketStore

pytestmark = pytest.mark.unit


def test_cache_control_classifies_static_html_feeds_and_apis() -> None:
    assert cache_control_for_path("/assets/index-a1b2c3.js") == (
        "public, max-age=31536000, immutable"
    )
    assert cache_control_for_path("/", "text/html") == "public, max-age=0, must-revalidate"
    assert (
        cache_control_for_path("/missing", "text/html", 404) == "public, max-age=0, must-revalidate"
    )
    assert cache_control_for_path("/missing.json", "application/json", 404) == "private, no-store"
    for path in ("/og-cover.png", "/logo.webp", "/font/lexend.woff2"):
        assert cache_control_for_path(path) == "public, max-age=3600"
    for path in (
        "/plugins.json",
        "/plugins-md5.json",
        "/v1/astrbot/plugins",
        "/v1/astrbot/plugins.json",
        "/v1/astrbot/plugins-md5.json",
    ):
        assert cache_control_for_path(path) == "public, max-age=300"
    for path in ("/sitemap.xml", "/robots.txt", "/llms.txt"):
        assert cache_control_for_path(path) == "public, max-age=3600"
    for path in (
        "/v1/me",
        "/v1/me/plugins",
        "/v1/me/artifacts",
        "/v1/me/plugin-grants",
        "/v1/me/plugin-grants/grant_1",
        "/v1/me/plugin-grants/grant_1/accept",
        "/v1/me/plugin-grants/grant_1/decline",
        "/v1/me/plugin-grants/grant_1/leave",
        "/v1/me/plugin-grants/grant_1/repositories",
    ):
        assert cache_control_for_path(path) == "private, no-store"


def test_plugin_grant_routes_always_emit_private_no_store(tmp_path) -> None:
    settings = load_settings(
        {
            "APP_ENV_FILE": str(tmp_path / "missing.env"),
            "ENABLE_DEV_AUTH": "true",
            "WEB_URL": "https://market.example.test",
        }
    )
    store = InMemoryMarketStore()
    owner = store.upsert_github_user({"id": "owner-1", "login": "alice"})
    grantee = store.upsert_github_user({"id": "user-1", "login": "bob"})
    outsider = store.upsert_github_user({"id": "user-2", "login": "carol"})
    plugin = store.register_plugin(
        owner,
        {
            "name": "astrbot_plugin_demo",
            "display_name": "Demo",
            "desc": "demo",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_demo",
        },
    )
    app = create_app(settings, store)
    with TestClient(app) as client:
        anonymous = client.get("/v1/me/plugin-grants")
        assert anonymous.status_code == 401
        assert anonymous.headers["cache-control"] == "private, no-store"

        owner_headers = {"x-dev-github-login": owner["github_login"]}
        grantee_headers = {"x-dev-github-login": grantee["github_login"]}
        outsider_headers = {"x-dev-github-login": outsider["github_login"]}

        created = client.post(
            "/v1/me/plugin-grants",
            headers=owner_headers,
            json={
                "grantee_username": "bob",
                "scope": "selected",
                "plugin_ids": [plugin["id"]],
            },
        )
        assert created.status_code == 201
        assert created.headers["cache-control"] == "private, no-store"
        grant_id = created.json()["id"]

        checks = [
            client.get("/v1/me/plugin-grants", headers=owner_headers),
            client.get("/v1/me/plugin-grants", headers=grantee_headers),
            client.patch(
                f"/v1/me/plugin-grants/{grant_id}",
                headers=owner_headers,
                json={"scope": "all_future", "plugin_ids": []},
            ),
            client.patch(
                f"/v1/me/plugin-grants/{grant_id}",
                headers=grantee_headers,
                json={"scope": "selected", "plugin_ids": [plugin["id"]]},
            ),
            client.get(f"/v1/me/plugin-grants/{grant_id}/repositories", headers=grantee_headers),
            client.post(f"/v1/me/plugin-grants/{grant_id}/accept", headers=outsider_headers),
            client.post(f"/v1/me/plugin-grants/{grant_id}/decline", headers=outsider_headers),
            client.post(f"/v1/me/plugin-grants/{grant_id}/leave", headers=owner_headers),
            client.get("/v1/me/plugin-grants/grant_missing/repositories", headers=grantee_headers),
            client.delete("/v1/me/plugin-grants/grant_missing", headers=owner_headers),
        ]
        for response in checks:
            assert response.headers["cache-control"] == "private, no-store"

        accepted = client.post(f"/v1/me/plugin-grants/{grant_id}/accept", headers=grantee_headers)
        assert accepted.status_code == 200
        assert accepted.headers["cache-control"] == "private, no-store"

        repos = client.get(f"/v1/me/plugin-grants/{grant_id}/repositories", headers=grantee_headers)
        assert repos.status_code == 200
        assert repos.headers["cache-control"] == "private, no-store"

        left = client.post(f"/v1/me/plugin-grants/{grant_id}/leave", headers=grantee_headers)
        assert left.status_code == 200
        assert left.headers["cache-control"] == "private, no-store"

        declined = client.post(f"/v1/me/plugin-grants/{grant_id}/decline", headers=grantee_headers)
        assert declined.status_code == 409
        assert declined.headers["cache-control"] == "private, no-store"

        second = client.post(
            "/v1/me/plugin-grants",
            headers=owner_headers,
            json={"grantee_username": "bob", "scope": "all_future"},
        )
        assert second.status_code == 201
        assert second.headers["cache-control"] == "private, no-store"
        revoked = client.delete(
            f"/v1/me/plugin-grants/{second.json()['id']}", headers=owner_headers
        )
        assert revoked.status_code == 200
        assert revoked.headers["cache-control"] == "private, no-store"
