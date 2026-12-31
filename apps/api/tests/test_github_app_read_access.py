"""Check credential selection for metadata and the GitHub release download boundary."""

import asyncio
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.artifacts.github_source import GithubSourceClient, GithubSourceError, ResolvedGithubSource
from app.config import load_settings
from app.main import create_app, github_repository_read_token
from app.store import InMemoryMarketStore

pytestmark = pytest.mark.unit


REPO = "https://github.com/team/astrbot_plugin_example"


def test_data_reads_prefer_installation_token_and_retain_site_fallback():
    async def run():
        pool_token, app_token = secrets.token_hex(), secrets.token_hex()
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        settings = load_settings(
            {
                "GITHUB_API_TOKEN": pool_token,
                "GITHUB_APP_ENABLED": "true",
                "GITHUB_APP_ID": "12",
                "GITHUB_APP_SLUG": "market",
                "GITHUB_APP_CLIENT_ID": "demo",
                "GITHUB_APP_CLIENT_SECRET": secrets.token_hex(),
                "GITHUB_APP_PRIVATE_KEY": key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ).decode(),
            }
        )
        store = InMemoryMarketStore()
        app = create_app(settings, store)
        user = store.create_email_user(
            username="team",
            email="team@example.test",
            password_hash="test",
            email_verified_at=None,
        )
        assert await github_repository_read_token(app, REPO) == pool_token
        store.upsert_github_app_installation(
            {
                "installation_id": "23",
                "app_id": "12",
                "linked_user_id": user["id"],
                "account_id": "5",
                "account_login": "team",
                "account_type": "Organization",
                "repository_selection": "selected",
                "status": "active",
            },
            repos=[
                {
                    "repo_external_id": "20",
                    "owner_id": "5",
                    "normalized_repo": REPO,
                    "full_name": "team/astrbot_plugin_example",
                    "is_private": False,
                    "is_archived": False,
                    "active": True,
                }
            ],
        )
        app.state.github_app_transport = httpx.MockTransport(lambda _: httpx.Response(503))
        assert await github_repository_read_token(app, REPO) == pool_token
        app.state.github_app_transport = httpx.MockTransport(
            lambda _: httpx.Response(
                201,
                json={
                    "token": app_token,
                    "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                },
            )
        )
        assert await github_repository_read_token(app, REPO) == app_token
        store.revoke_github_app_installation("23", reason="unlinked")
        assert await github_repository_read_token(app, REPO) == pool_token

    asyncio.run(run())


def test_release_asset_token_stays_on_github_api_and_requires_public_repository():
    async def run():
        token = secrets.token_hex()
        full_name = REPO.removeprefix("https://github.com/")
        owner, repo_name = full_name.split("/", 1)
        source = ResolvedGithubSource(
            REPO,
            owner,
            repo_name,
            "v1.0",
            "a" * 40,
            release_asset_id=17,
            repo_external_id="20",
        )
        private = False
        downloads = []

        async def token_for(repo: str, allow_site_token: bool) -> str:
            assert repo == REPO and not allow_site_token
            return token

        def respond(request):
            if request.url.host != "api.github.com":
                assert "authorization" not in request.headers
                downloads.append(request.url.host)
                return httpx.Response(200, content=b"zip")
            assert request.headers["authorization"] == "Bearer " + token
            if request.url.path.endswith("/releases/assets/17"):
                return httpx.Response(
                    302, headers={"Location": "https://objects.example.test/archive"}
                )
            assert request.url.path == f"/repos/{full_name}"
            return httpx.Response(
                200,
                json={
                    "id": 20,
                    "full_name": full_name,
                    "private": private,
                    "archived": False,
                },
            )

        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(transport=transport) as api:
            client = GithubSourceClient(client=api, token_loader=token_for)
            old_archive_client = client.archive_client
            await old_archive_client.aclose()
            archive_patch = patch.object(
                client,
                "archive_client",
                new=httpx.AsyncClient(transport=transport, follow_redirects=True),
            )
            archive_patch.start()
            try:
                assert b"".join([part async for part in client.stream_archive(source)]) == b"zip"
                branch = replace(source, release_asset_id=0)
                assert b"".join([part async for part in client.stream_archive(branch)]) == b"zip"
                private = True
                with pytest.raises(GithubSourceError, match="附件所属仓库已变化"):
                    _ = [part async for part in client.stream_archive(source)]
                assert downloads == ["objects.example.test", "codeload.github.com"]
            finally:
                await client.close()
                archive_patch.stop()

    asyncio.run(run())
