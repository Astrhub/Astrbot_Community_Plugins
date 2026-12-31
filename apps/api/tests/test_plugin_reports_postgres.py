import asyncio
from collections import Counter
from datetime import datetime
from math import ceil

import asyncpg
import httpx
import pytest

from app.main import create_app
from app.plugin_reports import PluginReportSubmission
from test_git_oauth_postgres import oauth_schema as market_schema

pytestmark = pytest.mark.integration

REASON = "举报说明请保留原始记录与发生时间。" * 2
PAYLOAD = {"category": "privacy", "reason": REASON}
FIRST = "/v1/plugins/plugin-1/reports"
SECOND = "/v1/plugins/plugin-2/reports"
QUEUE = "/v1/admin/plugin-reports"


def test_concurrent_reports_and_resolutions_over_http() -> None:
    asyncio.run(concurrent_reports())


async def concurrent_reports() -> None:
    async with market_schema() as (store, db):
        app = create_app(store=store)
        cookie = app.state.settings.session_cookie_name
        sessions = [await store.create_session(uid) for uid in ("owner-1", "owner-1", "reviewer-1")]
        first, second, admin = [{"Cookie": f"{cookie}={s['token']}"} for s in sessions]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            pending = await client.post(FIRST, json=PAYLOAD, headers=first)
            assert pending.status_code == 404
            await db.execute("UPDATE market_plugins SET status = 'listed' WHERE id = 'plugin-1'")
            await db.execute(
                """INSERT INTO market_plugins
                       (id, name, display_name, desc_text, author, repo,
                        owner_user_id, owner_github_login, status)
                   VALUES ('plugin-2', 'astrbot_plugin_second', 'Second', 'Second', 'Reviewer',
                           'https://github.com/reviewer/second', 'reviewer-1', 'reviewer', 'listed')
                """
            )
            # A rejected database insert must leave every daily slot available.
            await db.execute("ALTER TABLE market_plugin_reports ADD CHECK (category <> 'spam')")
            with pytest.raises(asyncpg.CheckViolationError):
                await store.create_plugin_report(
                    "plugin-1", "owner-1", PluginReportSubmission(category="spam", reason=REASON)
                )

            assert (await client.post(FIRST, json=PAYLOAD, headers=first)).status_code == 201
            assert (await client.post(SECOND, json=PAYLOAD, headers=second)).status_code == 201
            submissions = [
                client.post(path, json=PAYLOAD, headers=headers)
                for path, headers in [(FIRST, first), (SECOND, second)] * 5
            ]
            concurrent = await asyncio.gather(*submissions)
            assert Counter(r.status_code for r in concurrent) == {201: 3, 429: 7}
            rows = await db.fetch("SELECT * FROM market_plugin_reports")
            assert len(rows) == 5
            assert {row["plugin_id"] for row in rows} == {"plugin-1", "plugin-2"}
            assert {row["reporter_id"] for row in rows} == {"owner-1"}
            assert (await client.post(FIRST, json=PAYLOAD, headers=admin)).status_code == 201

            report_id = rows[0]["id"]
            decisions = [
                client.patch(
                    f"{QUEUE}/{report_id}",
                    headers=admin,
                    json={"status": status, "resolution_note": note},
                )
                for status, note in (("upheld", "核查属实"), ("dismissed", "证据不足"))
            ]
            responses = await asyncio.gather(*decisions)
            assert sorted(r.status_code for r in responses) == [200, 409]
            winner = next(r.json() for r in responses if r.status_code == 200)
            loser = next(r.json() for r in responses if r.status_code == 409)
            assert loser["code"] == "plugin_report_already_resolved"
            assert winner["resolved_by"] == "reviewer-1"
            page = await client.get(QUEUE, params={"status": winner["status"]}, headers=admin)
            assert page.json() == {"items": [winner], "total": 1, "limit": 20, "offset": 0}
            listed = await db.fetchval(
                "SELECT count(*) FROM market_plugins WHERE status = 'listed'"
            )
            assert listed == 2
            assert await db.fetchval("SELECT count(*) FROM market_notifications") == 0
            assert await db.fetchval("SELECT count(*) FROM artifact_jobs") == 0
            assert await db.fetchval("SELECT count(*) FROM outbox_events") == 0
            limited = await client.post(SECOND, json=PAYLOAD, headers=first)
            assert limited.status_code == 429
            assert limited.json()["code"] == "plugin_report_rate_limited"
            assert limited.headers["cache-control"] == "private, no-store"
            await db.execute("UPDATE market_plugins SET status = 'unlisted' WHERE id = 'plugin-1'")
            assert (await client.post(FIRST, json=PAYLOAD, headers=admin)).status_code == 404


def test_beijing_midnight_window_and_retry_after_over_http() -> None:
    asyncio.run(midnight_window())


async def midnight_window() -> None:
    async with market_schema() as (store, db):
        await db.execute("UPDATE market_plugins SET status = 'listed' WHERE id = 'plugin-1'")
        midnight = await db.fetchval("SELECT date_trunc('day', clock_timestamp(), 'Asia/Shanghai')")
        assert isinstance(midnight, datetime)
        await db.execute(
            """INSERT INTO market_plugin_reports
                   (id, plugin_id, plugin_name, category, reason, reporter_id, created_at)
               SELECT n::text, 'plugin-1', 'astrbot_plugin_advanced', 'privacy', $1, 'owner-1', $2
               FROM generate_series(1,5) n""",
            REASON,
            midnight,
        )
        app = create_app(store=store)
        session = await store.create_session("owner-1")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={app.state.settings.session_cookie_name: session["token"]},
        ) as client:
            before = await db.fetchval("SELECT clock_timestamp()")
            assert isinstance(before, datetime)
            limited = await client.post(FIRST, json=PAYLOAD)
            after = await db.fetchval("SELECT clock_timestamp()")
            assert isinstance(after, datetime)
            assert limited.status_code == 429
            assert limited.json()["code"] == "plugin_report_rate_limited"
            retry_after = int(limited.headers["retry-after"])
            next_midnight = await db.fetchval(
                "SELECT $1::timestamptz + interval '24 hours'", midnight
            )
            assert isinstance(next_midnight, datetime)
            assert ceil((next_midnight - after).total_seconds()) <= retry_after
            assert retry_after <= ceil((next_midnight - before).total_seconds())

            await db.execute(
                """UPDATE market_plugin_reports SET created_at = created_at - interval '1 microsecond'
                   WHERE id = '1'"""
            )
            assert (await client.post(FIRST, json=PAYLOAD)).status_code == 201
            assert (await client.post(FIRST, json=PAYLOAD)).status_code == 429
            assert await db.fetchval("SELECT count(*) FROM market_plugin_reports") == 6
