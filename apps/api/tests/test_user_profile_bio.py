from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import load_settings
from app.main import create_app
from app.store import InMemoryMarketStore, LocalFileMarketStore

pytestmark = pytest.mark.unit


def _auth_client(store: InMemoryMarketStore, user: dict) -> TestClient:
    settings = load_settings({"ENABLE_DEV_AUTH": "false"})
    app = create_app(settings=settings, store=store)
    session = store.create_session(user["id"])
    client = TestClient(app)
    client.cookies.set(settings.session_cookie_name, session["token"])
    return client


def test_update_profile_saves_normalizes_and_clears_bio() -> None:
    store = InMemoryMarketStore()
    alice = store.upsert_github_user({"id": "1001", "login": "alice_bio", "name": "Alice"})

    with _auth_client(store, alice) as client:
        raw_bio = "  维护 **AstrBot** 插件\r\n访问 [博客](https://alice.dev)  "
        patch_resp = client.patch("/v1/me/profile", json={"bio": raw_bio})
        assert patch_resp.status_code == 200
        expected_bio = "维护 **AstrBot** 插件\n访问 [博客](https://alice.dev)"
        assert patch_resp.json()["bio"] == expected_bio

        me_resp = client.get("/v1/me")
        assert me_resp.status_code == 200
        assert me_resp.json()["bio"] == expected_bio

        author_resp = client.get("/v1/authors/alice_bio/plugins")
        assert author_resp.status_code == 200
        assert author_resp.json()["bio"] == expected_bio

        clear_resp = client.patch("/v1/me/profile", json={"bio": "   "})
        assert clear_resp.status_code == 200
        assert clear_resp.json()["bio"] == ""

        after_clear = client.get("/v1/authors/alice_bio/plugins")
        assert after_clear.status_code == 200
        assert after_clear.json()["bio"] == ""


def test_update_profile_validates_bio_length_and_control_characters() -> None:
    store = InMemoryMarketStore()
    bob = store.upsert_github_user({"id": "1002", "login": "bob_bio", "name": "Bob"})

    with _auth_client(store, bob) as client:
        exact_500 = "a" * 500
        ok_resp = client.patch("/v1/me/profile", json={"bio": exact_500})
        assert ok_resp.status_code == 200
        assert ok_resp.json()["bio"] == exact_500

        too_long = client.patch("/v1/me/profile", json={"bio": "a" * 501})
        assert too_long.status_code == 400
        assert "500" in too_long.json()["error"]

        with_nul = client.patch("/v1/me/profile", json={"bio": "hello\x00world"})
        assert with_nul.status_code == 400
        assert "控制字符" in with_nul.json()["error"]

        with_tab_and_newline = client.patch("/v1/me/profile", json={"bio": "- 第一行\n\t- 缩进项"})
        assert with_tab_and_newline.status_code == 200
        assert with_tab_and_newline.json()["bio"] == "- 第一行\n\t- 缩进项"


def test_local_file_store_persists_user_bio(tmp_path: Path) -> None:
    state_file = tmp_path / "market-state.json"
    store = LocalFileMarketStore(state_file)
    store.connect()
    user = store.upsert_github_user({"id": "1003", "login": "file_author", "name": "File Author"})
    store.update_user_profile(user["id"], {"bio": "长期维护 `astrbot_plugin_tools`"})

    reloaded = LocalFileMarketStore(state_file)
    reloaded.connect()
    saved = reloaded.get_user_by_id(user["id"])
    assert saved is not None
    assert saved["bio"] == "长期维护 `astrbot_plugin_tools`"


def test_merge_user_into_user_carries_over_bio_only_when_target_empty() -> None:
    store = InMemoryMarketStore()
    source = store.upsert_github_user({"id": "2001", "login": "source_bio"})
    target_empty = store.upsert_github_user({"id": "2002", "login": "target_empty_bio"})
    store.update_user_profile(source["id"], {"bio": "来自原账号的简介"})

    merged = store.merge_user_into_user(source["id"], target_empty["id"])
    assert merged is not None
    assert merged["bio"] == "来自原账号的简介"

    source_two = store.upsert_github_user({"id": "2003", "login": "source_bio_two"})
    store.update_user_profile(source_two["id"], {"bio": "不应覆盖目标账号"})
    merged_again = store.merge_user_into_user(source_two["id"], target_empty["id"])
    assert merged_again is not None
    assert merged_again["bio"] == "来自原账号的简介"
