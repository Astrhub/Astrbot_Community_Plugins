from __future__ import annotations

import asyncio

import pytest
import asyncpg

from app.store import PgRedisMarketStore
from test_advanced_artifact_postgres import seed_market
from tests.support.services import isolated_database

pytestmark = pytest.mark.integration


async def run_download_count_scenario() -> None:
    async with isolated_database() as url:
        seed_connection = await asyncpg.connect(url)
        try:
            await seed_market(seed_connection)

            store = PgRedisMarketStore(url, "redis://unused", 60)
            store.pool = await asyncpg.create_pool(
                url,
                min_size=2,
                max_size=8,
                init=store._init_connection,
            )
            try:
                same_requester = await asyncio.gather(
                    *(store.record_plugin_download("plugin-1", "requester-1") for _ in range(8))
                )
                assert sum(same_requester) == 1
                assert await store.record_plugin_download("plugin-1", "requester-1") is False

                distinct_requesters = await asyncio.gather(
                    *(
                        store.record_plugin_download("plugin-1", f"requester-{index}")
                        for index in range(2, 14)
                    )
                )
                assert all(distinct_requesters)

                plugin = await store.get_plugin("plugin-1")
                assert plugin is not None
                assert plugin["download_count"] == 13

                await seed_connection.execute(
                    """
                    UPDATE market_plugin_download_windows
                       SET window_started_at = now() - interval '61 seconds'
                     WHERE plugin_id = 'plugin-1' AND requester_hash = 'requester-1'
                    """
                )
                assert await store.record_plugin_download("plugin-1", "requester-1") is True

                await store.update_plugin_metadata("plugin-1", {"display_name": "Updated"})
                plugin = await store.get_plugin("plugin-1")
                assert plugin is not None
                assert plugin["display_name"] == "Updated"
                assert plugin["download_count"] == 14

                metadata = await seed_connection.fetchval(
                    "SELECT metadata FROM market_plugins WHERE id = 'plugin-1'"
                )
                assert "download_count" not in metadata
                assert await store.record_plugin_download("missing", "requester-1") is False
            finally:
                if store.pool:
                    await store.pool.close()
        finally:
            await seed_connection.close()


def test_download_count_business_rules_against_latest_postgres_schema() -> None:
    asyncio.run(run_download_count_scenario())
