"""Tests for composite default ranking, silent view tracking, and search boosting."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.config import load_settings
from app.plugin_ranking import (
    VIEW_RATE_LIMIT_RPM,
    PluginRankingSignals,
    compute_plugin_ranking_score,
    sort_plugins_by_default_ranking,
)
from app.seo_render import clear_template_cache
from app.store import InMemoryMarketStore, LocalFileMarketStore

pytestmark = pytest.mark.unit

BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"

MINIMAL_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="UTF-8" />
    <!-- SSR_HEAD_START -->
    <title>Default</title>
    <!-- SSR_HEAD_END -->
  </head>
  <body>
    <div id="app"><!-- SSR_BODY --></div>
  </body>
</html>
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _register_listed_plugin(
    store: InMemoryMarketStore,
    owner: dict[str, Any],
    *,
    name: str,
    display_name: str,
    desc: str = "功能丰富的社区插件描述文本",
    category: str = "utility",
    tags: list[str] | None = None,
    stars: int = 0,
    likes: int = 0,
    comments_count: int = 0,
    download_count: int = 0,
    logo: str = "",
    readme_url: str = "",
    version_updated_at: datetime | None = None,
    listed_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    plugin = store.register_plugin(
        owner,
        {
            "name": name,
            "display_name": display_name,
            "desc": desc,
            "author": owner.get("public_username") or owner.get("github_login") or "dev",
            "repo": f"https://github.com/dev/{name}",
            "category": category,
            "tags": tags if tags is not None else ["utility"],
        },
    )
    store.update_plugin_status(plugin["id"], "listed", None)
    for item in store.state["plugins"]:
        if item["id"] == plugin["id"]:
            item["stars"] = stars
            item["likes"] = likes
            item["comments_count"] = comments_count
            item["download_count"] = download_count
            item["logo"] = logo
            item["readme_url"] = readme_url
            item["version_updated_at"] = _iso(version_updated_at or now - timedelta(days=120))
            item["listed_at"] = _iso(listed_at or now - timedelta(days=120))
            item["created_at"] = _iso(listed_at or now - timedelta(days=120))
            item["updated_at"] = _iso(updated_at or now - timedelta(days=120))
            return dict(item)
    raise AssertionError("plugin missing after registration")


def test_composite_score_balances_popularity_trend_recency_cdn_cap_and_ignores_updated_at() -> None:
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    base = {
        "id": "p_base",
        "stars": 20,
        "likes": 5,
        "comments_count": 3,
        "download_count": 0,
        "logo": "https://example.test/logo.png",
        "readme_url": "https://example.test/README.md",
        "desc": "稳定的社区插件工具",
        "tags": ["tool"],
        "category": "utility",
        "version_updated_at": _iso(now - timedelta(days=30)),
        "listed_at": _iso(now - timedelta(days=90)),
        "updated_at": _iso(now - timedelta(days=90)),
    }
    synced_only = {**base, "id": "p_synced", "updated_at": _iso(now)}
    assert compute_plugin_ranking_score(base, now=now) == compute_plugin_ranking_score(
        synced_only, now=now
    )

    # CDN download_count gives only a lightly capped bonus (<= 0.60).
    cdn_100 = {**base, "download_count": 100}
    cdn_100k = {**base, "download_count": 100_000}
    bonus_100 = compute_plugin_ranking_score(cdn_100, now=now) - compute_plugin_ranking_score(
        base, now=now
    )
    bonus_100k = compute_plugin_ranking_score(cdn_100k, now=now) - compute_plugin_ranking_score(
        base, now=now
    )
    assert 0.4 < bonus_100 <= 0.60
    assert bonus_100k == pytest.approx(0.60)

    # 30-day trend (recent likes/comments/views) elevates an active rising plugin above a stale one.
    stale_popular = {
        **base,
        "id": "stale",
        "stars": 80,
        "likes": 8,
        "version_updated_at": _iso(now - timedelta(days=400)),
        "listed_at": _iso(now - timedelta(days=450)),
    }
    rising_plugin = {
        **base,
        "id": "rising",
        "stars": 18,
        "likes": 8,
        "version_updated_at": _iso(now - timedelta(days=3)),
        "listed_at": _iso(now - timedelta(days=20)),
    }
    ordered = sort_plugins_by_default_ranking(
        [stale_popular, rising_plugin],
        {
            "stale": PluginRankingSignals(),
            "rising": PluginRankingSignals(recent_likes=8, recent_comments=4, recent_views=80),
        },
        now=now,
    )
    assert [item["id"] for item in ordered] == ["rising", "stale"]


def test_default_listing_and_ssr_use_composite_ranking_and_ignore_background_updated_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text(MINIMAL_INDEX_HTML, encoding="utf-8")
    monkeypatch.setattr(main_module, "MARKET_WEB_DIST", dist)
    clear_template_cache()

    store = InMemoryMarketStore()
    owner = store.upsert_github_user({"id": "1", "login": "alice", "name": "Alice"})
    now = datetime.now(UTC)

    low_recently_synced = _register_listed_plugin(
        store,
        owner,
        name="astrbot_plugin_synced",
        display_name="刚被后台同步的低热度插件",
        stars=0,
        likes=0,
        version_updated_at=now - timedelta(days=180),
        listed_at=now - timedelta(days=180),
        updated_at=now,
    )
    high_active = _register_listed_plugin(
        store,
        owner,
        name="astrbot_plugin_flagship",
        display_name="高人气活跃插件",
        stars=120,
        likes=20,
        comments_count=8,
        logo="https://example.test/flagship.png",
        readme_url="https://example.test/README.md",
        version_updated_at=now - timedelta(days=5),
        listed_at=now - timedelta(days=60),
        updated_at=now - timedelta(days=30),
    )
    mid_trending = _register_listed_plugin(
        store,
        owner,
        name="astrbot_plugin_trending",
        display_name="近期上升插件",
        stars=12,
        likes=3,
        version_updated_at=now - timedelta(days=15),
        listed_at=now - timedelta(days=25),
        updated_at=now - timedelta(days=20),
    )

    app = main_module.create_app(
        settings=load_settings({"WEB_URL": "https://market.example.test"}),
        store=store,
    )
    client = TestClient(app)

    # Touching metadata without changing version bumps updated_at, not default rank.
    store.update_plugin_metadata(
        low_recently_synced["id"],
        {"github_sync_status": "success", "github_synced_at": _iso(now)},
    )

    resp = client.get("/v1/plugins")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert [item["id"] for item in items] == [
        high_active["id"],
        mid_trending["id"],
        low_recently_synced["id"],
    ]

    # Internal ranking and view fields are never exposed in public payloads.
    for item in items:
        assert "ranking_score" not in item
        assert "recent_views" not in item
        assert "views" not in item

    # SSR homepage uses the same default ranking order.
    home = client.get("/")
    assert home.status_code == 200
    flagship_pos = home.text.index("astrbot_plugin_flagship")
    trending_pos = home.text.index("astrbot_plugin_trending")
    synced_pos = home.text.index("astrbot_plugin_synced")
    assert flagship_pos < trending_pos < synced_pos


def test_silent_view_beacon_deduplicates_filters_bots_and_stays_private() -> None:
    store = InMemoryMarketStore()
    owner = store.upsert_github_user({"id": "1", "login": "alice", "name": "Alice"})
    now = datetime.now(UTC)

    plugin_a = _register_listed_plugin(
        store,
        owner,
        name="astrbot_plugin_alpha",
        display_name="Alpha 插件",
        version_updated_at=now - timedelta(days=90),
        listed_at=now - timedelta(days=90),
    )
    plugin_b = _register_listed_plugin(
        store,
        owner,
        name="astrbot_plugin_beta",
        display_name="Beta 插件",
        version_updated_at=now - timedelta(days=90),
        listed_at=now - timedelta(days=90),
    )
    unlisted = store.register_plugin(
        owner,
        {
            "name": "astrbot_plugin_draft",
            "display_name": "草稿插件",
            "desc": "未上架插件",
            "author": "alice",
            "repo": "https://github.com/dev/astrbot_plugin_draft",
        },
    )

    app = main_module.create_app(store=store)
    client = TestClient(app)

    # Not exposed in OpenAPI.
    schema_paths = client.get("/openapi.json").json().get("paths", {})
    assert "/v1/plugins/{plugin_id}/view" not in schema_paths

    plugin_b_before = store.get_plugin(plugin_b["id"])
    assert plugin_b_before is not None
    updated_before = plugin_b_before["updated_at"]

    # Bots, missing UA, and cross-site beacons are ignored silently.
    for headers in (
        {"User-Agent": "Googlebot/2.1 (+http://www.google.com/bot.html)"},
        {"User-Agent": "curl/8.5.0"},
        {"User-Agent": "python-httpx/0.28.1"},
        {"User-Agent": ""},
        {"User-Agent": BROWSER_UA, "Sec-Fetch-Site": "cross-site"},
    ):
        resp = client.post(f"/v1/plugins/{plugin_b['id']}/view", headers=headers)
        assert resp.status_code == 204
        assert resp.text == ""
        assert resp.headers["cache-control"] == "private, no-store"

    assert store.list_plugin_ranking_signals()[plugin_b["id"]].recent_views == 0

    # Unlisted and missing plugins return 204 without recording.
    for target_id in (unlisted["id"], "nonexistent-plugin"):
        resp = client.post(
            f"/v1/plugins/{target_id}/view",
            headers={"User-Agent": BROWSER_UA},
        )
        assert resp.status_code == 204
    assert unlisted["id"] not in store.state["pluginDailyViews"]

    # Same visitor hitting repeatedly on the same day counts once.
    for _ in range(3):
        resp = client.post(
            f"/v1/plugins/{plugin_b['id']}/view",
            headers={"User-Agent": BROWSER_UA, "X-Forwarded-For": "198.51.100.10"},
        )
        assert resp.status_code == 204
    assert store.list_plugin_ranking_signals()[plugin_b["id"]].recent_views == 1

    # Distinct visitors accumulate views and lift plugin_b ahead of identical plugin_a.
    for idx in range(2, 8):
        resp = client.post(
            f"/v1/plugins/{plugin_b['id']}/view",
            headers={"User-Agent": f"{BROWSER_UA} Visitor/{idx}"},
        )
        assert resp.status_code == 204
    assert store.list_plugin_ranking_signals()[plugin_b["id"]].recent_views == 7
    plugin_b_after = store.get_plugin(plugin_b["id"])
    assert plugin_b_after is not None
    assert plugin_b_after["updated_at"] == updated_before

    listed_ids = [item["id"] for item in client.get("/v1/plugins").json()["items"]]
    assert listed_ids == [plugin_b["id"], plugin_a["id"]]

    # Rate limit caps excessive bursts from one visitor while returning 204 silently.
    for idx in range(VIEW_RATE_LIMIT_RPM + 15):
        resp = client.post(
            f"/v1/plugins/{plugin_a['id']}/view",
            headers={"User-Agent": f"{BROWSER_UA} Burst/{idx}"},
        )
        assert resp.status_code == 204
    assert store.list_plugin_ranking_signals()[plugin_a["id"]].recent_views < VIEW_RATE_LIMIT_RPM


def test_search_applies_mild_ranking_boost_while_preserving_bm25_relevance() -> None:
    store = InMemoryMarketStore()
    owner = store.upsert_github_user({"id": "1", "login": "alice", "name": "Alice"})
    now = datetime.now(UTC)

    # Identical text match: higher composite score should rank ahead.
    quiet_match = _register_listed_plugin(
        store,
        owner,
        name="astrbot_plugin_weather_a",
        display_name="天气查询工具",
        desc="支持查询城市实时天气预报",
        stars=0,
        likes=0,
        version_updated_at=now - timedelta(days=300),
        listed_at=now - timedelta(days=300),
    )
    popular_match = _register_listed_plugin(
        store,
        owner,
        name="astrbot_plugin_weather_b",
        display_name="天气查询工具",
        desc="支持查询城市实时天气预报",
        stars=150,
        likes=25,
        logo="https://example.test/w.png",
        readme_url="https://example.test/README.md",
        version_updated_at=now - timedelta(days=2),
        listed_at=now - timedelta(days=30),
    )
    # Weak description-only hit with huge popularity must NOT overtake direct title matches.
    weak_desc_popular = _register_listed_plugin(
        store,
        owner,
        name="astrbot_plugin_mega_hub",
        display_name="全能群管中心",
        desc="提供群管理、签到和附带天气提醒功能",
        stars=5000,
        likes=300,
        download_count=50000,
        logo="https://example.test/mega.png",
        readme_url="https://example.test/README.md",
        version_updated_at=now - timedelta(days=1),
        listed_at=now - timedelta(days=10),
    )

    app = main_module.create_app(store=store)
    client = TestClient(app)

    resp = client.get("/v1/plugins/search", params={"q": "天气查询"})
    assert resp.status_code == 200
    ids = [item["id"] for item in resp.json()["items"]]
    assert ids[:2] == [popular_match["id"], quiet_match["id"]]
    if weak_desc_popular["id"] in ids:
        assert ids.index(quiet_match["id"]) < ids.index(weak_desc_popular["id"])


def test_local_file_store_persists_daily_views_and_prunes_expired_visitors(tmp_path: Path) -> None:
    data_path = tmp_path / "market.json"
    store = LocalFileMarketStore(data_path)
    store.connect()
    owner = store.upsert_github_user({"id": "1", "login": "alice", "name": "Alice"})
    plugin = _register_listed_plugin(
        store,
        owner,
        name="astrbot_plugin_persisted",
        display_name="持久化插件",
    )
    today = datetime.now(UTC).date()
    old_day = today - timedelta(days=40)

    assert store.record_plugin_view(plugin["id"], "hash-old", view_date=old_day) is True
    assert store.record_plugin_view(plugin["id"], "hash-today", view_date=today) is True
    assert store.record_plugin_view(plugin["id"], "hash-today", view_date=today) is False
    assert store.prune_plugin_view_visitors(35) == 1

    reloaded = LocalFileMarketStore(data_path)
    reloaded.connect()
    signals = reloaded.list_plugin_ranking_signals(30)
    assert signals[plugin["id"]].recent_views == 1
    assert f"{old_day.isoformat()}:{plugin['id']}" not in reloaded.state["pluginViewVisitors"]
    assert f"{today.isoformat()}:{plugin['id']}" in reloaded.state["pluginViewVisitors"]
