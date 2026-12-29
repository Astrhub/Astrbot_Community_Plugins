"""Tests for backend multi-field BM25 plugin search index and route."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.plugin_search import (
    MAX_QUERY_LENGTH,
    PluginSearchIndex,
    compute_plugins_search_fingerprint,
    tokenize_document_text,
    tokenize_query_clause,
)
from app.store import InMemoryMarketStore

pytestmark = pytest.mark.unit


def _plugin(plugin_id: str, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": plugin_id,
        "name": f"astrbot_plugin_{plugin_id}",
        "display_name": plugin_id,
        "short_desc": "",
        "desc": "",
        "author": "dev",
        "owner_username": "dev",
        "owner_github_login": "dev",
        "repo": "https://github.com/dev/repo",
        "tags": [],
        "category": "other",
        "status": "listed",
    }
    base.update(overrides)
    return base


def test_direct_chinese_compound_match_without_synonym_or_unigram_noise() -> None:
    schedule = _plugin("schedule", display_name="课表查询助手")
    noise = _plugin("noise", display_name="今天不查表")
    index = PluginSearchIndex([schedule, noise])

    assert "课表" in tokenize_document_text("课表查询助手")[0]
    assert tokenize_query_clause("课表") == ["课表"]
    assert tokenize_query_clause("课") == ["课"]

    items = index.search("课表")
    assert [item["id"] for item in items] == ["schedule"]

    single_char_items = index.search("课")
    assert [item["id"] for item in single_char_items] == ["schedule"]


def test_multi_term_and_field_weight_ranking() -> None:
    in_title = _plugin("title", display_name="翻译小助手", desc="辅助插件")
    in_tag = _plugin("tag", display_name="通用工具", tags=["翻译"], desc="辅助插件")
    in_desc = _plugin("desc", display_name="日常工具", desc="内置翻译功能用于转换语种")
    index = PluginSearchIndex([in_desc, in_tag, in_title])

    assert [item["id"] for item in index.search("翻译")] == ["title", "tag", "desc"]

    both = _plugin("both", display_name="群管助手", desc="自动清理刷屏消息并禁言")
    one = _plugin("one", display_name="天气推送", desc="支持群内自动播报天气")
    multi_index = PluginSearchIndex([one, both])

    multi_ids = [item["id"] for item in multi_index.search("群管 自动")]
    assert multi_ids[0] == "both"
    assert "one" in multi_ids


def test_public_id_english_prefix_synonyms_and_single_doc() -> None:
    exact = _plugin("trans", name="astrbot_trans", display_name="Trans Tool")
    prefixed = _plugin(
        "translator",
        name="astrbot_translator",
        display_name="Translator",
        desc="Translate text messages",
    )
    by_public_id = _plugin(
        "pub_id_lookup_88",
        name="astrbot_plugin_generic",
        display_name="通用扩展",
    )
    direct = _plugin("draw_direct", display_name="AI 画图生成器")
    synonym = _plugin("draw_synonym", display_name="Stable Diffusion 生图插件")

    index = PluginSearchIndex([prefixed, exact, by_public_id, synonym, direct])

    prefix_ids = [item["id"] for item in index.search("trans")]
    assert prefix_ids.index("trans") < prefix_ids.index("translator")

    assert [item["id"] for item in index.search("pub_id_lookup_88")] == ["pub_id_lookup_88"]

    syn_ids = [item["id"] for item in index.search("画图")]
    assert syn_ids.index("draw_direct") < syn_ids.index("draw_synonym")

    single = PluginSearchIndex([_plugin("solo", display_name="唯一天气插件")])
    solo_items = single.search("天气")
    assert len(solo_items) == 1
    assert solo_items[0]["score"] > 0


def test_truncates_large_descriptions_and_long_queries_and_excludes_private_or_repo_noise() -> None:
    tail_keyword_desc = ("背景说明。" * 400) + "尾部神秘关键词"
    plugin = _plugin(
        "p1",
        display_name="课表插件",
        desc=tail_keyword_desc,
        owner_user_id="usr_internal_secret_999",
        repo="https://github.com/secretorg/astrbot_plugin_hiddenurl",
    )
    index = PluginSearchIndex([plugin])

    assert index.search("尾部神秘关键词") == []
    assert index.search("usr_internal_secret_999") == []
    assert index.search("hiddenurl") == []
    assert index.search("github") == []

    long_query = "课表 " * 100
    assert len(long_query) > MAX_QUERY_LENGTH
    assert [item["id"] for item in index.search(long_query)] == ["p1"]


def test_search_route_category_filter_and_cache_invalidation() -> None:
    store = InMemoryMarketStore()
    owner = store.upsert_github_user({"id": "1", "login": "alice", "name": "Alice"})

    p1 = store.register_plugin(
        owner,
        {
            "name": "astrbot_plugin_schedule",
            "display_name": "课表查询",
            "desc": "查询每日课表",
            "author": "alice",
            "repo": "https://github.com/alice/astrbot_plugin_schedule",
            "category": "utility",
            "tags": ["校园"],
        },
    )
    p2 = store.register_plugin(
        owner,
        {
            "name": "astrbot_plugin_schedule_card",
            "display_name": "课表图片",
            "desc": "生成课表卡片",
            "author": "alice",
            "repo": "https://github.com/alice/astrbot_plugin_schedule_card",
            "category": "media",
            "tags": ["图片"],
        },
    )
    p3 = store.register_plugin(
        owner,
        {
            "name": "astrbot_plugin_unlisted_schedule",
            "display_name": "未上架课表",
            "desc": "课表草稿",
            "author": "alice",
            "repo": "https://github.com/alice/astrbot_plugin_unlisted_schedule",
            "category": "utility",
        },
    )
    store.update_plugin_status(p1["id"], "listed", None)
    store.update_plugin_status(p2["id"], "listed", None)
    assert p3["status"] == "pending"

    app = create_app(store=store)
    client = TestClient(app)

    empty = client.get("/v1/plugins/search", params={"q": "   "})
    assert empty.status_code == 200
    assert empty.headers["cache-control"] == "private, no-store"
    assert empty.json() == {"query": "", "total": 0, "items": []}

    resp = client.get("/v1/plugins/search", params={"q": "课表", "category": "media"})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "private, no-store"
    payload = resp.json()
    assert payload["query"] == "课表"
    assert payload["total"] == 1
    assert [item["id"] for item in payload["items"]] == [p2["id"]]

    before_fp = compute_plugins_search_fingerprint(store.list_public_plugins())
    store.update_plugin_metadata(p1["id"], {"display_name": "日程与考勤"})
    after_fp = compute_plugins_search_fingerprint(store.list_public_plugins())
    assert before_fp != after_fp

    refreshed = client.get("/v1/plugins/search", params={"q": "考勤"})
    assert refreshed.status_code == 200
    assert [item["id"] for item in refreshed.json()["items"]] == [p1["id"]]
