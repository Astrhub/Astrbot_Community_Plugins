from __future__ import annotations

import base64
import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.main as main_module
from app.artifacts.archive import ArchivePrechecker, PrecheckError
from app.auth import Role
from app.config import load_settings
from app.store import InMemoryMarketStore
from tests.github_access_helpers import install_github_access_double
from tests.support.http import use_async_client

pytestmark = pytest.mark.unit

RESERVED_RECORD_FIELDS = {
    "plugin_id",
    "market_plugin_id",
    "market_plugin_identifier",
    "root_dir_name",
    "local_plugin_name",
    "install_method",
    "registry_url",
    "registry_name",
    "installed_at",
}
DEPRECATED_RECORD_FIELDS = {"support_platform", "platform"}


def make_client(**env_overrides: str) -> TestClient:
    settings = load_settings(
        {
            "ENABLE_DEV_AUTH": "true",
            "GITHUB_METADATA_SYNC_ENABLED": "true",
            "PLUGIN_AUTO_APPROVE_ENABLED": "true",
            **env_overrides,
        }
    )
    app = main_module.create_app(settings=settings, store=InMemoryMarketStore())
    install_github_access_double(app)
    return TestClient(app)


def _app(client: TestClient) -> FastAPI:
    app = client.app
    assert isinstance(app, FastAPI)
    return app


def test_plugins_json_follows_astrbot_2026_06_27_schema_and_stable_md5(monkeypatch) -> None:
    client = make_client(
        SITE_NAME="Astrhub Community",
        SITE_DESCRIPTION="Community plugin market",
        WEB_URL="https://plugins.eloina.cn/",
    )
    client.get("/v1/auth/debug-login?login=alice")

    metadata_yaml = "\n".join(
        [
            "name: astrbot_plugin_weather",
            "display_name: Weather Helper",
            "short_desc: Compact weather summary",
            "desc: Full weather plugin description",
            "author: Alice",
            "version: 1.4.2",
            "repo: https://github.com/alice/astrbot_plugin_weather",
            "astrbot_version: '>=4.26.2'",
            "support_platforms:",
            "  - aiocqhttp",
            "tags: [weather, daily]",
        ]
    )
    zh_i18n = {
        "metadata": {
            "display_name": "天气助手",
            "short_desc": "一句话查天气",
            "desc": "查询天气并提供出行建议",
        },
        "config": {"api_key": {"description": "不应进入市场 feed"}},
        "views": {"settings": {"title": "不应进入市场 feed"}},
    }
    en_i18n = {
        "metadata": {
            "display_name": "Weather Helper",
            "short_desc": "Quick weather lookup",
        }
    }

    class FakeResponse:
        def __init__(self, status_code: int, data: object) -> None:
            self.status_code = status_code
            self._data = data
            self.headers: dict[str, str] = {}

        def json(self) -> object:
            return self._data

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get(self, url: str, **kwargs) -> FakeResponse:
            if url == "https://api.github.com/repos/alice/astrbot_plugin_weather":
                return FakeResponse(
                    200,
                    {
                        "stargazers_count": 27,
                        "updated_at": "2026-11-20T08:30:00Z",
                        "default_branch": "main",
                    },
                )
            if url.endswith("/contents/metadata.yaml"):
                return FakeResponse(
                    200,
                    {"content": base64.b64encode(metadata_yaml.encode("utf-8")).decode("ascii")},
                )
            if url.endswith("/contents"):
                return FakeResponse(
                    200,
                    [
                        {"name": "metadata.yaml", "type": "file"},
                        {"name": "main.py", "type": "file"},
                        {"name": "README.md", "type": "file"},
                        {"name": "CHANGELOG.md", "type": "file"},
                        {"name": "logo.png", "type": "file"},
                        {"name": ".astrbot-plugin", "type": "dir"},
                    ],
                )
            if url.endswith("/contents/.astrbot-plugin/i18n"):
                return FakeResponse(
                    200,
                    [
                        {"name": "zh-CN.json", "type": "file", "size": 256},
                        {"name": "en-US.json", "type": "file", "size": 128},
                        {"name": "empty.json", "type": "file", "size": 32},
                        {"name": "README.txt", "type": "file", "size": 32},
                    ],
                )
            if url.endswith("/contents/.astrbot-plugin/i18n/zh-CN.json"):
                encoded = base64.b64encode(
                    b"\xef\xbb\xbf" + json.dumps(zh_i18n, ensure_ascii=False).encode("utf-8")
                ).decode("ascii")
                return FakeResponse(200, {"content": encoded})
            if url.endswith("/contents/.astrbot-plugin/i18n/en-US.json"):
                encoded = base64.b64encode(json.dumps(en_i18n).encode("utf-8")).decode("ascii")
                return FakeResponse(200, {"content": encoded})
            if url.endswith("/contents/.astrbot-plugin/i18n/empty.json"):
                encoded = base64.b64encode(b'{"config": {"k": {"description": "only"}}}').decode(
                    "ascii"
                )
                return FakeResponse(200, {"content": encoded})
            return FakeResponse(404, {})

    use_async_client(monkeypatch, main_module, FakeAsyncClient)

    submitted = client.post(
        "/v1/plugins/submissions",
        json={
            "cdn_enabled": False,
            "name": "astrbot_plugin_weather",
            "display_name": "Weather Helper",
            "desc": "Full weather plugin description",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_weather",
            "social_link": "https://github.com/alice",
            "category": "utility",
            "tags": ["weather"],
        },
    )
    assert submitted.status_code == 201
    refreshed = client.post(f"/v1/plugins/{submitted.json()['id']}/refresh-github", json={})
    assert refreshed.status_code == 200

    feed = client.get("/plugins.json").json()
    assert list(feed) == ["$meta", "Alice/astrbot_plugin_weather"]
    meta = feed["$meta"]
    categories = meta.pop("categories")
    assert [item["id"] for item in categories] == [
        "utility",
        "ai_context",
        "entertainment",
        "game",
        "media",
        "productivity",
        "integration",
        "platform_adapter",
        "provider_adapter",
        "other",
    ]
    assert meta == {
        "schema_version": 1,
        "version": "2026-11-25",
        "name": "Astrhub Community",
        "description": "Community plugin market",
        "homepage": "https://plugins.eloina.cn",
        "updated_at": feed["Alice/astrbot_plugin_weather"]["updated_at"],
    }

    entry = feed["Alice/astrbot_plugin_weather"]
    assert RESERVED_RECORD_FIELDS.isdisjoint(entry)
    assert DEPRECATED_RECORD_FIELDS.isdisjoint(entry)
    assert entry["name"] == "astrbot_plugin_weather"
    assert entry["author"] == "Alice"
    assert entry["version"] == "1.4.2"
    assert entry["repo"] == "https://github.com/alice/astrbot_plugin_weather"
    assert entry["stars"] == 27
    assert (
        entry["logo"]
        == "https://raw.githubusercontent.com/alice/astrbot_plugin_weather/main/logo.png"
    )
    assert (
        entry["readme_url"]
        == "https://raw.githubusercontent.com/alice/astrbot_plugin_weather/main/README.md"
    )
    assert (
        entry["changelog_url"]
        == "https://raw.githubusercontent.com/alice/astrbot_plugin_weather/main/CHANGELOG.md"
    )
    assert entry["i18n"] == {
        "en-US": {
            "metadata": {
                "display_name": "Weather Helper",
                "short_desc": "Quick weather lookup",
            }
        },
        "zh-CN": {
            "metadata": {
                "display_name": "天气助手",
                "desc": "查询天气并提供出行建议",
                "short_desc": "一句话查天气",
            }
        },
    }
    assert "download_url" not in entry

    # Repeated calls keep a deterministic MD5 across both root and v1 endpoints.
    first_md5 = client.get("/plugins-md5.json").json()["md5"]
    second_md5 = client.get("/plugins-md5.json").json()["md5"]
    v1_md5 = client.get("/v1/astrbot/plugins-md5.json").json()["md5"]
    assert first_md5 == second_md5 == v1_md5


def test_github_sync_clears_removed_readme_changelog_logo_and_i18n(monkeypatch) -> None:
    client = make_client()
    login = client.get("/v1/auth/debug-login?login=alice").json()
    _app(client).state.store.update_user_role(login["user"]["id"], Role.ADMIN.value)
    has_optional_files = {"enabled": True}

    class FakeResponse:
        def __init__(self, status_code: int, data: object) -> None:
            self.status_code = status_code
            self._data = data
            self.headers: dict[str, str] = {}

        def json(self) -> object:
            return self._data

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get(self, url: str, **kwargs) -> FakeResponse:
            if url == "https://api.github.com/repos/alice/astrbot_plugin_docs":
                return FakeResponse(
                    200,
                    {
                        "stargazers_count": 3,
                        "updated_at": "2026-11-20T08:30:00Z",
                        "default_branch": "main",
                    },
                )
            if url.endswith("/contents/metadata.yaml"):
                text = "name: astrbot_plugin_docs\ndesc: Docs\nauthor: Alice\nversion: 1.0.0\n"
                return FakeResponse(
                    200, {"content": base64.b64encode(text.encode()).decode("ascii")}
                )
            if url.endswith("/contents"):
                items = [
                    {"name": "metadata.yaml", "type": "file"},
                    {"name": "main.py", "type": "file"},
                ]
                if has_optional_files["enabled"]:
                    items.extend(
                        [
                            {"name": "logo.png", "type": "file"},
                            {"name": "readme.md", "type": "file"},
                            {"name": "changelog.md", "type": "file"},
                            {"name": ".astrbot-plugin", "type": "dir"},
                        ]
                    )
                return FakeResponse(200, items)
            if url.endswith("/contents/.astrbot-plugin/i18n"):
                return FakeResponse(200, [{"name": "en-US.json", "type": "file", "size": 64}])
            if url.endswith("/contents/.astrbot-plugin/i18n/en-US.json"):
                raw = json.dumps({"metadata": {"display_name": "Docs"}}).encode()
                return FakeResponse(200, {"content": base64.b64encode(raw).decode("ascii")})
            return FakeResponse(404, {})

    use_async_client(monkeypatch, main_module, FakeAsyncClient)

    created = client.post(
        "/v1/plugins/submissions",
        json={
            "cdn_enabled": False,
            "name": "astrbot_plugin_docs",
            "desc": "Docs",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_docs",
        },
    ).json()
    entry = client.get("/plugins.json").json()["Alice/astrbot_plugin_docs"]
    assert entry["readme_url"].endswith("/main/readme.md")
    assert entry["changelog_url"].endswith("/main/changelog.md")
    assert entry["logo"].endswith("/main/logo.png")
    assert "en-US" in entry["i18n"]

    has_optional_files["enabled"] = False
    refreshed = client.post(f"/v1/plugins/{created['id']}/refresh-github", json={})
    assert refreshed.status_code == 200
    after = client.get("/plugins.json").json()["Alice/astrbot_plugin_docs"]
    assert "readme_url" not in after
    assert "changelog_url" not in after
    assert "logo" not in after
    assert "i18n" not in after


def test_author_validation_rejects_slash_and_control_chars_and_enforces_case_insensitive_uniqueness(
    tmp_path: Path,
) -> None:
    client = make_client(GITHUB_METADATA_SYNC_ENABLED="false")
    client.get("/v1/auth/debug-login?login=alice")

    for bad_author in ("alice/team", "alice\x00bot", "alice\nbot"):
        response = client.post(
            "/v1/plugins/submissions",
            json={
                "cdn_enabled": False,
                "name": "astrbot_plugin_bad_author",
                "desc": "desc",
                "author": bad_author,
                "repo": "https://github.com/alice/astrbot_plugin_bad_author",
            },
        )
        assert response.status_code == 400

    first = client.post(
        "/v1/plugins/submissions",
        json={
            "cdn_enabled": False,
            "name": "astrbot_plugin_unique",
            "desc": "desc",
            "author": "SharedTeam",
            "repo": "https://github.com/alice/astrbot_plugin_unique",
        },
    )
    assert first.status_code == 201
    plugin_id = first.json()["id"]

    bad_patch = client.patch(f"/v1/plugins/{plugin_id}", json={"author": "Shared/Team"})
    assert bad_patch.status_code == 400

    client.get("/v1/auth/debug-login?login=bob")
    conflict = client.post(
        "/v1/plugins/submissions",
        json={
            "cdn_enabled": False,
            "name": "astrbot_plugin_unique",
            "desc": "desc",
            "author": "sharedteam",
            "repo": "https://github.com/bob/astrbot_plugin_unique",
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "plugin_identity_conflict"

    # Archive precheck also rejects '/' in metadata.yaml author.
    archive_path = tmp_path / "bad_author.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(
            "metadata.yaml",
            "\n".join(
                [
                    "name: astrbot_plugin_bad_author",
                    "desc: desc",
                    "version: 1.0.0",
                    "author: bad/author",
                    "repo: https://github.com/alice/astrbot_plugin_bad_author",
                ]
            ),
        )
        archive.writestr("main.py", "print('ok')\n")
    with pytest.raises(PrecheckError) as exc_info:
        ArchivePrechecker(load_settings().artifacts).inspect(
            archive_path,
            expected_repo="https://github.com/alice/astrbot_plugin_bad_author",
        )
    assert exc_info.value.code == "plugin_author_invalid"


def test_build_astrbot_plugin_source_dedupes_case_insensitive_ids_and_omits_non_https_urls() -> (
    None
):
    feed = main_module.build_astrbot_plugin_source(
        [
            {
                "id": "p1",
                "name": "astrbot_plugin_demo",
                "author": "Alice",
                "desc": "First",
                "repo": "https://github.com/alice/astrbot_plugin_demo/",
                "social_link": "http://insecure.example.test",
                "readme_url": "http://insecure.example.test/README.md",
                "changelog_url": "https://raw.githubusercontent.com/alice/astrbot_plugin_demo/main/CHANGELOG.md",
                "version": "",
                "created_at": "2026-11-01T00:00:00Z",
                "updated_at": "2026-11-01T00:00:00Z",
            },
            {
                "id": "p2",
                "name": "astrbot_plugin_demo",
                "author": "alice",
                "desc": "Duplicate lower id",
                "repo": "https://github.com/alice2/astrbot_plugin_demo",
                "created_at": "2026-11-02T00:00:00Z",
                "updated_at": "2026-11-02T00:00:00Z",
            },
            {
                "id": "p3",
                "name": "astrbot_plugin_bad",
                "author": "bad/author",
                "desc": "Invalid author",
                "repo": "https://github.com/bad/astrbot_plugin_bad",
            },
        ]
    )
    assert list(feed) == ["$meta", "Alice/astrbot_plugin_demo"]
    entry = feed["Alice/astrbot_plugin_demo"]
    assert entry["repo"] == "https://github.com/alice/astrbot_plugin_demo"
    assert "social_link" not in entry
    assert "readme_url" not in entry
    assert entry["changelog_url"].startswith("https://")
    assert entry["version"] == ""


def test_malformed_https_url_and_non_string_author_are_handled_safely() -> None:
    assert main_module.is_https_url("https://[") is False
    assert main_module.is_valid_plugin_author(123) is False
    assert main_module.is_valid_plugin_author(["Alice"]) is False

    feed = main_module.build_astrbot_plugin_source(
        [
            {
                "id": "p-malformed",
                "name": "astrbot_plugin_links",
                "author": "Alice",
                "desc": "Malformed URL test",
                "repo": "https://github.com/alice/astrbot_plugin_links",
                "social_link": "https://[",
                "readme_url": "https://[::1",
                "changelog_url": "https://raw.githubusercontent.com/alice/astrbot_plugin_links/main/CHANGELOG.md",
            }
        ]
    )
    entry = feed["Alice/astrbot_plugin_links"]
    assert "social_link" not in entry
    assert "readme_url" not in entry
    assert entry["changelog_url"].endswith("/CHANGELOG.md")


def test_github_sync_preserves_i18n_on_transient_errors_and_skips_deep_json(monkeypatch) -> None:
    client = make_client()
    login = client.get("/v1/auth/debug-login?login=alice").json()
    _app(client).state.store.update_user_role(login["user"]["id"], Role.ADMIN.value)
    mode = {"i18n_dir": "ok", "en_file": "ok", "include_deep": False}

    class FakeResponse:
        def __init__(self, status_code: int, data: object) -> None:
            self.status_code = status_code
            self._data = data
            self.headers: dict[str, str] = {}

        def json(self) -> object:
            return self._data

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get(self, url: str, **kwargs) -> FakeResponse:
            if url == "https://api.github.com/repos/alice/astrbot_plugin_i18n_guard":
                return FakeResponse(
                    200,
                    {
                        "stargazers_count": 5,
                        "updated_at": "2026-11-20T08:30:00Z",
                        "default_branch": "main",
                    },
                )
            if url.endswith("/contents/metadata.yaml"):
                text = (
                    "name: astrbot_plugin_i18n_guard\ndesc: Guard\nauthor: Alice\nversion: 1.0.0\n"
                )
                return FakeResponse(
                    200, {"content": base64.b64encode(text.encode()).decode("ascii")}
                )
            if url.endswith("/contents"):
                return FakeResponse(
                    200,
                    [
                        {"name": "metadata.yaml", "type": "file"},
                        {"name": "main.py", "type": "file"},
                        {"name": ".astrbot-plugin", "type": "dir"},
                    ],
                )
            if url.endswith("/contents/.astrbot-plugin/i18n"):
                if mode["i18n_dir"] == "error":
                    return FakeResponse(502, {"message": "bad gateway"})
                if mode["i18n_dir"] == "missing":
                    return FakeResponse(404, {"message": "Not Found"})
                entries = [{"name": "en-US.json", "type": "file", "size": 64}]
                if mode["include_deep"]:
                    entries.append({"name": "ja-JP.json", "type": "file", "size": 4096})
                return FakeResponse(200, entries)
            if url.endswith("/contents/.astrbot-plugin/i18n/en-US.json"):
                if mode["en_file"] == "error":
                    return FakeResponse(503, {"message": "service unavailable"})
                raw = json.dumps({"metadata": {"display_name": "Guard"}}).encode()
                return FakeResponse(200, {"content": base64.b64encode(raw).decode("ascii")})
            if url.endswith("/contents/.astrbot-plugin/i18n/ja-JP.json"):
                deep = ("[" * 2500) + ("]" * 2500)
                return FakeResponse(
                    200, {"content": base64.b64encode(deep.encode()).decode("ascii")}
                )
            return FakeResponse(404, {})

    use_async_client(monkeypatch, main_module, FakeAsyncClient)

    created = client.post(
        "/v1/plugins/submissions",
        json={
            "cdn_enabled": False,
            "name": "astrbot_plugin_i18n_guard",
            "desc": "Guard",
            "author": "\u3000Alice\u3000",
            "repo": "https://github.com/alice/astrbot_plugin_i18n_guard",
        },
    )
    assert created.status_code == 201
    plugin_id = created.json()["id"]
    assert created.json()["author"] == "Alice"
    assert "en-US" in client.get("/plugins.json").json()["Alice/astrbot_plugin_i18n_guard"]["i18n"]

    # Transient directory 502 keeps previously stored translations.
    mode["i18n_dir"] = "error"
    assert client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={}).status_code == 200
    assert "en-US" in client.get("/plugins.json").json()["Alice/astrbot_plugin_i18n_guard"]["i18n"]

    # Transient file 503 keeps previously stored translations.
    mode["i18n_dir"] = "ok"
    mode["en_file"] = "error"
    assert client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={}).status_code == 200
    assert "en-US" in client.get("/plugins.json").json()["Alice/astrbot_plugin_i18n_guard"]["i18n"]

    # Deeply nested JSON triggers RecursionError and is skipped without failing refresh.
    mode["en_file"] = "ok"
    mode["include_deep"] = True
    assert client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={}).status_code == 200
    assert list(client.get("/plugins.json").json()["Alice/astrbot_plugin_i18n_guard"]["i18n"]) == [
        "en-US"
    ]

    # Genuine 404 on .astrbot-plugin/i18n clears stored translations.
    mode["i18n_dir"] = "missing"
    assert client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={}).status_code == 200
    assert "i18n" not in client.get("/plugins.json").json()["Alice/astrbot_plugin_i18n_guard"]


def test_github_sync_publishes_and_clears_plugin_credits(monkeypatch) -> None:
    client = make_client()
    client.get("/v1/auth/debug-login?login=alice")
    yaml_text = {
        "value": "\n".join(
            [
                "name: astrbot_plugin_credits",
                "desc: Credits plugin",
                "author: Alice",
                "version: 1.0.0",
                "contributors:",
                "  - name: Bob",
                "    contact:",
                "      email: ' bob@example.com '",
                "      homepage: https://bob.example.com",
                "  - name: '  '",
                "  - not-an-object",
                "  - name: Carol",
                "    contact:",
                "      homepage: http://insecure.example.com",
                "      email: carol@example.com",
                "  - 123",
                "links:",
                "  homepage: https://plugin.example.com",
                "  issues: http://issues.example.com",
                "  documentation: https://docs.example.com",
                "  community: https://community.example.com",
                "  unknown: https://unknown.example.com",
                "  funding:",
                "    github: https://github.com/sponsors/alice",
                "    afdian: http://afdian.example.com",
                "    open_collective: https://opencollective.com/demo",
                "    buy_me_a_coffee: https://buymeacoffee.com/alice",
                "    patreon: https://patreon.com/alice",
                "    ko_fi: https://ko-fi.com/alice",
                "    paypal: https://paypal.example.com",
                "    custom:",
                "      - https://custom.example.com/one",
                "      - http://custom.example.com/insecure",
                "      - https://custom.example.com/two",
                "      - 12",
            ]
        )
    }

    class FakeResponse:
        def __init__(self, status_code: int, data: object) -> None:
            self.status_code = status_code
            self._data = data
            self.headers: dict[str, str] = {}

        def json(self) -> object:
            return self._data

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def get(self, url: str, **kwargs) -> FakeResponse:
            if url == "https://api.github.com/repos/alice/astrbot_plugin_credits":
                return FakeResponse(
                    200,
                    {
                        "stargazers_count": 4,
                        "updated_at": "2026-11-20T08:30:00Z",
                        "default_branch": "main",
                    },
                )
            if url.endswith("/contents/metadata.yaml"):
                if yaml_text.get("status") == "error":
                    return FakeResponse(502, {"message": "bad gateway"})
                if yaml_text.get("status") == "missing":
                    return FakeResponse(404, {"message": "Not Found"})
                return FakeResponse(
                    200,
                    {"content": base64.b64encode(yaml_text["value"].encode()).decode("ascii")},
                )
            if url.endswith("/contents"):
                return FakeResponse(
                    200,
                    [
                        {"name": "metadata.yaml", "type": "file"},
                        {"name": "main.py", "type": "file"},
                    ],
                )
            return FakeResponse(404, {})

    use_async_client(monkeypatch, main_module, FakeAsyncClient)

    submitted = client.post(
        "/v1/plugins/submissions",
        json={
            "cdn_enabled": False,
            "name": "astrbot_plugin_credits",
            "desc": "Credits plugin",
            "author": "Alice",
            "repo": "https://github.com/alice/astrbot_plugin_credits",
        },
    )
    assert submitted.status_code == 201
    plugin_id = submitted.json()["id"]
    refreshed = client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={})
    assert refreshed.status_code == 200

    expected_contributors = [
        {
            "name": "Bob",
            "contact": {
                "email": "bob@example.com",
                "homepage": "https://bob.example.com",
            },
        },
        {"name": "Carol", "contact": {"email": "carol@example.com"}},
    ]
    expected_links = {
        "homepage": "https://plugin.example.com",
        "documentation": "https://docs.example.com",
        "community": "https://community.example.com",
        "funding": {
            "github": "https://github.com/sponsors/alice",
            "open_collective": "https://opencollective.com/demo",
            "buy_me_a_coffee": "https://buymeacoffee.com/alice",
            "patreon": "https://patreon.com/alice",
            "ko_fi": "https://ko-fi.com/alice",
            "custom": [
                "https://custom.example.com/one",
                "https://custom.example.com/two",
            ],
        },
    }

    entry = client.get("/plugins.json").json()["Alice/astrbot_plugin_credits"]
    assert entry["contributors"] == expected_contributors
    assert entry["links"] == expected_links
    assert "issues" not in entry["links"]

    detail = client.get("/v1/plugins/by-author/alice/astrbot_plugin_credits").json()
    assert detail["contributors"] == expected_contributors
    assert detail["links"] == expected_links

    yaml_text["value"] = "\n".join(
        [
            "name: astrbot_plugin_credits",
            "desc: Credits plugin",
            "author: Alice",
            "version: 1.0.0",
        ]
    )
    cleared = client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={})
    assert cleared.status_code == 200
    after = client.get("/plugins.json").json()["Alice/astrbot_plugin_credits"]
    assert "contributors" not in after
    assert "links" not in after

    yaml_text["value"] = "\n".join(
        [
            "name: astrbot_plugin_credits",
            "desc: Credits plugin",
            "author: Alice",
            "version: 1.0.0",
            "contributors:",
            "  - name: Bob",
            "    contact:",
            "      homepage: https://bob.example.com",
            "  - name: ' bob '",
            "    contact:",
            "      homepage: https://other.example.com",
        ]
    )
    yaml_text["status"] = "ok"
    duplicated = client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={})
    assert duplicated.status_code == 200
    restored = client.get("/plugins.json").json()["Alice/astrbot_plugin_credits"]
    assert restored["contributors"] == [
        {"name": "Bob", "contact": {"homepage": "https://bob.example.com"}},
    ]

    yaml_text["status"] = "error"
    preserved = client.post(f"/v1/plugins/{plugin_id}/refresh-github", json={})
    assert preserved.status_code == 200
    still = client.get("/plugins.json").json()["Alice/astrbot_plugin_credits"]
    assert still["contributors"] == restored["contributors"]

    store = _app(client).state.store
    current = store.get_plugin(plugin_id)
    assert current is not None
    existing = datetime.fromisoformat(str(current["github_sync_fetched_at"]).replace("Z", "+00:00"))
    newer_at = (existing + timedelta(hours=1)).astimezone(UTC).isoformat().replace("+00:00", "Z")
    older_at = (existing - timedelta(hours=1)).astimezone(UTC).isoformat().replace("+00:00", "Z")
    newer = store.update_plugin_metadata(
        plugin_id,
        {
            "contributors": [{"name": "New"}],
            "github_sync_fetched_at": newer_at,
        },
    )
    assert newer is not None
    stale = store.update_plugin_metadata(
        plugin_id,
        {
            "contributors": [{"name": "Old"}],
            "github_sync_fetched_at": older_at,
        },
    )
    assert stale is not None
    assert stale["contributors"] == [{"name": "New"}]


def seed_listed_feed_plugin(
    store: InMemoryMarketStore, name: str, author: str, version: str
) -> dict:
    owner = store.upsert_github_user(
        {"id": f"gh-{author}", "login": author.lower(), "name": author}
    )
    plugin = store.submit_plugin(
        owner,
        {
            "name": name,
            "display_name": name,
            "desc": f"Description for {name}",
            "author": author,
            "repo": f"https://github.com/{author.lower()}/{name}",
            "version": version,
            "repo_version": version,
            "tags": ["tool"],
        },
    )
    listed = store.update_plugin_status(plugin["id"], "listed", None)
    assert listed is not None
    return listed


def test_feed_endpoints_skip_ranking_and_preserve_contract(monkeypatch) -> None:
    client = make_client(WEB_URL="https://plugins.example.test")
    seed_listed_feed_plugin(_app(client).state.store, "astrbot_plugin_alpha", "Alice", "1.0.0")
    seed_listed_feed_plugin(_app(client).state.store, "astrbot_plugin_beta", "Bob", "2.0.0")

    def forbid_ranking(*args, **kwargs):
        raise AssertionError("feed must not compute or sort by default ranking")

    monkeypatch.setattr(main_module, "load_plugin_ranking_signals", forbid_ranking)
    monkeypatch.setattr(main_module, "sort_plugins_by_default_ranking", forbid_ranking)

    json_paths = ("/plugins.json", "/v1/astrbot/plugins", "/v1/astrbot/plugins.json")
    md5_paths = ("/plugins-md5.json", "/v1/astrbot/plugins-md5.json")
    bodies = [client.get(path) for path in json_paths]
    md5_resps = [client.get(path) for path in md5_paths]
    for resp in (*bodies, *md5_resps):
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "public, max-age=300"
        assert resp.headers["content-type"] == "application/json"

    feed = bodies[0].json()
    assert list(feed) == ["$meta", "Alice/astrbot_plugin_alpha", "Bob/astrbot_plugin_beta"]
    assert all(resp.content == bodies[0].content for resp in bodies)

    expected_md5 = main_module.digest_plugin_source(feed)
    for resp in md5_resps:
        assert resp.json() == {"md5": expected_md5}


def test_feed_skips_ranking_but_v1_plugins_keeps_default_ranking(monkeypatch) -> None:
    client = make_client()
    seed_listed_feed_plugin(_app(client).state.store, "astrbot_plugin_ranked", "Alice", "1.0.0")

    calls: list[int] = []
    real_signals = main_module.load_plugin_ranking_signals
    real_sort = main_module.sort_plugins_by_default_ranking

    async def spy_signals(request):
        calls.append(1)
        return await real_signals(request)

    def spy_sort(plugins, signals):
        return real_sort(plugins, signals)

    monkeypatch.setattr(main_module, "load_plugin_ranking_signals", spy_signals)
    monkeypatch.setattr(main_module, "sort_plugins_by_default_ranking", spy_sort)

    assert client.get("/plugins.json").status_code == 200
    assert calls == []

    assert client.get("/v1/plugins").status_code == 200
    assert len(calls) == 1


def test_feed_reflects_direct_store_updates_without_stale_cache() -> None:
    client = make_client()
    store = _app(client).state.store
    plugin = seed_listed_feed_plugin(store, "astrbot_plugin_fresh", "Alice", "1.0.0")
    plugin_key = "Alice/astrbot_plugin_fresh"

    before = client.get("/plugins.json")
    assert before.json()[plugin_key]["version"] == "1.0.0"
    before_md5 = client.get("/plugins-md5.json").json()["md5"]

    updated = store.update_plugin_metadata(plugin["id"], {"repo_version": "1.1.0"})
    assert updated is not None

    after = client.get("/plugins.json")
    assert after.json()[plugin_key]["version"] == "1.1.0"
    assert client.get("/plugins-md5.json").json()["md5"] != before_md5


def test_feed_routes_keep_openapi_response_schema() -> None:
    client = make_client()
    paths = client.get("/openapi.json").json()["paths"]
    for path in ("/plugins.json", "/v1/astrbot/plugins", "/v1/astrbot/plugins.json"):
        resp_schema = paths[path]["get"]["responses"]["200"]["content"]["application/json"][
            "schema"
        ]
        assert resp_schema["type"] == "object"
        assert resp_schema["additionalProperties"]["type"] == "object"
