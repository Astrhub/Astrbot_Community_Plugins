from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest

from app.git_sources.credentials import CredentialStore
from app.git_sources.models import OAuthTokenSet
from app.store import PgRedisMarketStore
from test_advanced_artifact_postgres import pg_connection, seed_market
from tests.support.services import isolated_database


TEST_MASTER_KEY = "test-oauth-postgres-master-key-32bytes"


@asynccontextmanager
async def oauth_schema() -> AsyncIterator[tuple[PgRedisMarketStore, asyncpg.Connection]]:
    async with (
        isolated_database() as url,
        pg_connection(url) as connection,
    ):
        await seed_market(connection)
        store = PgRedisMarketStore(url, "redis://unused", 60)
        async with asyncpg.create_pool(
            url, min_size=1, max_size=2, init=store._init_connection
        ) as pool:
            store.pool = pool
            yield store, connection


@pytest.mark.integration
def test_gitlab_oauth_timestamps_against_postgres() -> None:
    async def scenario() -> None:
        async with oauth_schema() as (store, connection):
            expires_at = datetime.now(UTC).replace(microsecond=972883) + timedelta(hours=2)
            expires_text = expires_at.isoformat().replace("+00:00", "Z")
            credentials = CredentialStore(store, TEST_MASTER_KEY)
            credential_ref = await credentials.save_token_set(
                user_id="owner-1",
                token_set=OAuthTokenSet(
                    provider="gitlab",
                    access_token="access-token",
                    refresh_token="refresh-token",
                    scope="read_user read_api read_repository",
                    expires_at=expires_text,
                    provider_user_id="gitlab-100",
                    provider_login="alice-gitlab",
                ),
            )

            credential = await connection.fetchrow(
                "SELECT expires_at FROM market_oauth_credentials WHERE credential_ref = $1",
                credential_ref,
            )
            assert credential is not None
            assert credential["expires_at"] == expires_at

            for hours in (0, 1):
                identity_expires = expires_at + timedelta(hours=hours)
                identity_expires_text = identity_expires.isoformat().replace("+00:00", "Z")
                identity = await store.upsert_oauth_identity(
                    "owner-1",
                    provider="gitlab",
                    instance_url="https://gitlab.com",
                    provider_user_id="gitlab-100",
                    provider_login="alice-gitlab",
                    credential_ref=credential_ref,
                    expires_at=identity_expires_text,
                )
                assert identity["expires_at"] == identity_expires_text

            rotated_at = datetime.now(UTC).replace(microsecond=123456)
            rotated_expires = expires_at + timedelta(hours=2)
            rotated = await store.update_oauth_identity_rotation(
                identity["id"],
                credential_ref=credential_ref,
                expires_at=rotated_expires.isoformat().replace("+00:00", "Z"),
                rotation_status="rotated",
                token_refreshed_at=rotated_at.isoformat().replace("+00:00", "Z"),
            )
            assert rotated is not None
            assert rotated["expires_at"] == rotated_expires.isoformat().replace("+00:00", "Z")
            assert rotated["token_refreshed_at"] == rotated_at.isoformat().replace("+00:00", "Z")

            with pytest.raises(ValueError, match="Invalid OAuth timestamp"):
                await store.upsert_oauth_credential(
                    "cred_invalid",
                    user_id="owner-1",
                    provider="gitlab",
                    ciphertext="invalid",
                    expires_at="not-a-timestamp",
                )

            verified_at = datetime.now(UTC).replace(microsecond=654321)
            verified_text = verified_at.isoformat()
            inserted = await store.upsert_git_repository_binding(
                "owner-1",
                normalized_repo="github.com/alice/astrbot_plugin_demo",
                repo_url="https://github.com/alice/astrbot_plugin_demo",
                provider="github",
                instance_url="https://github.com",
                repo_external_id="21",
                owner_id="10",
                permission_level="write",
                verification_method="oauth",
                credential_ref=credential_ref,
                verified_at=verified_text,
            )
            assert inserted["verified_at"] == verified_at.isoformat().replace("+00:00", "Z")

            updated_verified = verified_at + timedelta(minutes=5)
            updated = await store.upsert_git_repository_binding(
                "owner-1",
                normalized_repo="github.com/alice/astrbot_plugin_demo",
                repo_url="https://github.com/alice/astrbot_plugin_demo",
                provider="github",
                instance_url="https://github.com",
                repo_external_id="21",
                owner_id="10",
                permission_level="write",
                verification_method="oauth",
                credential_ref=credential_ref,
                verified_at=updated_verified.isoformat().replace("+00:00", "Z"),
            )
            assert updated["verified_at"] == updated_verified.isoformat().replace("+00:00", "Z")
            with pytest.raises(ValueError, match="Invalid OAuth timestamp"):
                await store.upsert_git_repository_binding(
                    "owner-1",
                    normalized_repo="github.com/alice/astrbot_plugin_demo",
                    repo_url="https://github.com/alice/astrbot_plugin_demo",
                    provider="github",
                    verified_at="not-a-timestamp",
                )

            email_verified = datetime.now(UTC).replace(microsecond=111111)
            created_user = await store.create_email_user(
                username="pg_email_user",
                email="pg_email@example.com",
                password_hash="hash-1",
                email_verified_at=email_verified.isoformat().replace("+00:00", "Z"),
            )
            assert created_user["email_verified_at"] == email_verified.isoformat().replace(
                "+00:00", "Z"
            )

            await store.set_user_password(
                created_user["id"], "hash-2", verify_email_at="2026-11-27T07:11:00+08:00"
            )
            assert await connection.fetchval(
                "SELECT email_verified_at FROM market_users WHERE id = $1", created_user["id"]
            ) == datetime(2026, 11, 26, 23, 11, tzinfo=UTC)

            email_verified_2 = email_verified + timedelta(minutes=1)
            updated_email = await store.update_user_email(
                created_user["id"],
                "pg_email_2@example.com",
                email_verified_at=email_verified_2.isoformat().replace("+00:00", "Z"),
            )
            assert updated_email is not None
            assert updated_email["email_verified_at"] == email_verified_2.isoformat().replace(
                "+00:00", "Z"
            )

            mute_until = email_verified + timedelta(days=1)
            muted = await store.mute_user(
                created_user["id"],
                mute_until.isoformat(),
                "owner-1",
                "spam",
            )
            assert muted is not None
            assert muted["muted_until"] == mute_until.isoformat().replace("+00:00", "Z")

            stored_cred = await store.get_oauth_credential(credential_ref)
            assert stored_cred is not None
            assert (
                await store.invalidate_oauth_credential(
                    identity["id"],
                    credential_ref,
                    expected_ciphertext="stale-ciphertext",
                )
                is False
            )
            assert await store.get_oauth_credential(credential_ref) == stored_cred
            assert (
                await connection.fetchval(
                    "SELECT rotation_status FROM market_oauth_identities WHERE id = $1",
                    identity["id"],
                )
                == "rotated"
            )
            assert (
                await store.invalidate_oauth_credential(
                    identity["id"],
                    credential_ref,
                    expected_ciphertext=str(stored_cred["ciphertext"]),
                )
                is True
            )
            assert await store.get_oauth_credential(credential_ref) is None
            identities_after = await store.list_oauth_identities("owner-1")
            updated_identity = next(
                item for item in identities_after if item["id"] == identity["id"]
            )
            assert updated_identity["rotation_status"] == "reauth_required"

    asyncio.run(scenario())


@pytest.mark.integration
def test_pg_store_invalidate_oauth_credential_rolls_back_if_identity_update_fails() -> None:
    async def scenario() -> None:
        async with oauth_schema() as (store, connection):
            await store.upsert_oauth_credential(
                "cred-1", user_id="owner-1", provider="github", ciphertext="cipher-v2"
            )
            identity = await store.upsert_oauth_identity(
                "owner-1",
                provider="github",
                instance_url="https://github.com",
                provider_user_id="100",
                provider_login="alice",
                credential_ref="cred-1",
            )
            await connection.execute(
                "ALTER TABLE market_oauth_identities ADD CONSTRAINT test_reject_rotation "
                "CHECK (rotation_status <> 'reauth_required')"
            )
            with pytest.raises(asyncpg.CheckViolationError) as error:
                await store.invalidate_oauth_credential(
                    identity["id"], "cred-1", expected_ciphertext="cipher-v2"
                )
            assert getattr(error.value, "constraint_name", None) == "test_reject_rotation"
            assert (
                await connection.fetchval(
                    "SELECT ciphertext FROM market_oauth_credentials WHERE credential_ref = 'cred-1'"
                )
                == "cipher-v2"
            )
            assert (
                await connection.fetchval(
                    "SELECT rotation_status FROM market_oauth_identities WHERE id = $1",
                    identity["id"],
                )
                == identity["rotation_status"]
            )

    asyncio.run(scenario())
