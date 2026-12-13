"""PostgreSQL integration tests for plugin view tracking and 30-day ranking signals."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from app.schema_migrations import apply_schema_migrations, discover_schema_migrations
from test_git_oauth_postgres import oauth_schema as market_schema


def test_plugin_ranking_views_migration_dedupe_rolling_window_and_pruning() -> None:
    async def scenario() -> None:
        async with market_schema() as (store, connection):
            migrations = discover_schema_migrations("app.migrations")
            selected = next(
                item for item in migrations if item.version.endswith("_plugin_ranking_views")
            )
            assert await apply_schema_migrations(connection, [selected]) == []

            await connection.execute(
                "UPDATE market_plugins SET status = 'listed' WHERE id = 'plugin-1'"
            )
            await connection.execute(
                """
                INSERT INTO market_plugins (
                    id, name, display_name, desc_text, author, repo,
                    owner_user_id, owner_github_login, status
                ) VALUES (
                    'plugin-unlisted', 'astrbot_plugin_unlisted', 'Unlisted', 'Unlisted',
                    'Alice', 'https://github.com/alice/unlisted', 'owner-1', 'alice', 'unlisted'
                )
                """
            )
            updated_before = await connection.fetchval(
                "SELECT updated_at FROM market_plugins WHERE id = 'plugin-1'"
            )

            today = datetime.now(UTC).date()
            same_visitor = await asyncio.gather(
                *(
                    store.record_plugin_view("plugin-1", "visitor-dup", view_date=today)
                    for _ in range(8)
                )
            )
            assert sum(same_visitor) == 1
            assert (
                await store.record_plugin_view("plugin-1", "visitor-dup", view_date=today) is False
            )
            assert (
                await store.record_plugin_view("plugin-unlisted", "visitor-1", view_date=today)
                is False
            )
            assert (
                await store.record_plugin_view("missing-plugin", "visitor-1", view_date=today)
                is False
            )

            distinct = await asyncio.gather(
                *(
                    store.record_plugin_view("plugin-1", f"visitor-{idx}", view_date=today)
                    for idx in range(2, 7)
                )
            )
            assert all(distinct)

            # Old views (> 30 days) must not count toward 30-day rolling window, and > 35d visitors get pruned.
            old_day = today - timedelta(days=40)
            assert (
                await store.record_plugin_view("plugin-1", "visitor-old", view_date=old_day) is True
            )

            # Seed recent vs old likes and comments (including deleted comment).
            await connection.execute(
                """
                INSERT INTO market_plugin_likes (plugin_id, user_id, created_at)
                VALUES
                    ('plugin-1', 'owner-1', now() - interval '5 days'),
                    ('plugin-1', 'reviewer-1', now() - interval '45 days')
                """
            )
            await connection.execute(
                """
                INSERT INTO market_comments (id, plugin_id, user_id, body, deleted, created_at)
                VALUES
                    ('c-recent-1', 'plugin-1', 'owner-1', 'recent ok', false, now() - interval '2 days'),
                    ('c-recent-del', 'plugin-1', 'owner-1', 'deleted', true, now() - interval '1 day'),
                    ('c-old', 'plugin-1', 'reviewer-1', 'old comment', false, now() - interval '50 days')
                """
            )

            signals = await store.list_plugin_ranking_signals(30)
            assert set(signals) == {"plugin-1"}
            assert signals["plugin-1"].recent_views == 6
            assert signals["plugin-1"].recent_likes == 1
            assert signals["plugin-1"].recent_comments == 1

            updated_after = await connection.fetchval(
                "SELECT updated_at FROM market_plugins WHERE id = 'plugin-1'"
            )
            assert updated_after == updated_before

            pruned = await store.prune_plugin_view_visitors(35)
            assert pruned == 1
            remaining_visitors = await connection.fetchval(
                "SELECT count(*) FROM market_plugin_view_visitors WHERE plugin_id = 'plugin-1'"
            )
            assert remaining_visitors == 6
            # Daily summary rows stay intact after visitor dedupe pruning.
            daily_rows = await connection.fetchval(
                "SELECT count(*) FROM market_plugin_daily_views WHERE plugin_id = 'plugin-1'"
            )
            assert daily_rows == 2

    asyncio.run(scenario())
