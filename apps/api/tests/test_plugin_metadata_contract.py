import asyncio
import base64
import zipfile

import httpx
import pytest

import app.main as market
from app.artifacts.archive import ArchivePrechecker, PrecheckError
from app.artifacts.schemas import PluginRegistrationPayload
from app.config import load_settings
from app.git_sources.base import parse_metadata_yaml_bytes
from app.store import InMemoryMarketStore


def test_preview_reads_only_metadata_file_and_keeps_absent_fields_empty(monkeypatch):
    paths = []
    metadata = "name: astrbot_plugin_demo\ndescription: |\n  第一行包含 # 正文\n  第二行描述\n"

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, url, **kwargs):
            paths.append(url)
            assert url.endswith("/contents/metadata.yaml"), (
                "Repository topics/about must not supply metadata"
            )
            return httpx.Response(
                200, json={"content": base64.b64encode(metadata.encode()).decode()}
            )

    monkeypatch.setattr(market.httpx, "AsyncClient", lambda **kwargs: Client())
    preview = asyncio.run(
        market.fetch_plugin_submission_metadata_preview(
            "https://github.com/org/astrbot_plugin_demo", load_settings({}), {"id": "alice"}
        )
    )
    assert preview == {
        "repo": "https://github.com/org/astrbot_plugin_demo",
        "name": "astrbot_plugin_demo",
        "desc": "第一行包含 # 正文\n第二行描述",
    }
    assert len(paths) == 1


@pytest.mark.parametrize(
    "text,expected",
    [
        ("description: 兼容描述", "兼容描述"),
        ("desc: 主描述\ndescription: 兼容描述", "主描述"),
        ("desc: ''\ndescription: 兼容描述", ""),
        ("desc: null\ndescription: 兼容描述", None),
    ],
)
def test_description_alias_matches_astrbot_key_presence(text, expected):
    assert market.parse_plugin_metadata_yaml(text)["desc"] == expected


def test_optional_metadata_is_not_synthesized_from_other_fields():
    metadata = market.parse_plugin_metadata_yaml(
        "name: astrbot_plugin_demo\nshort_desc: 卡片文字\n"
    )
    preview = market.build_plugin_submission_metadata_preview(
        "org", "astrbot_plugin_demo", metadata=metadata
    )
    assert preview == {
        "repo": "https://github.com/org/astrbot_plugin_demo",
        "name": "astrbot_plugin_demo",
        "short_desc": "卡片文字",
    }
    assert market.build_plugin_submission_metadata_preview("org", "astrbot_plugin_demo") == {
        "repo": "https://github.com/org/astrbot_plugin_demo"
    }
    assert (
        market.build_plugin_submission_metadata_preview(
            "Soulter", "helloworld", metadata={"name": "helloworld"}
        )["name"]
        == "helloworld"
    )
    assert market.normalize_plugin_metadata_field("desc", {"nested": "not text"}) == ""
    assert market.normalize_plugin_metadata_field("category", None) == ""


def test_normalize_plugin_credits_defaults_to_empty_when_absent():
    assert market.normalize_plugin_credits({}) == {"contributors": [], "links": {}}
    assert market.normalize_plugin_credits(None) == {"contributors": [], "links": {}}
    assert market.normalize_plugin_credits({"contributors": "Bob", "links": []}) == {
        "contributors": [],
        "links": {},
    }


def test_normalize_plugin_credits_filters_https_and_skips_invalid_entries():
    raw = {
        "contributors": [
            {
                "name": "  Bob  ",
                "role": "ignored",
                "contact": {
                    "email": "  bob@example.com  ",
                    "homepage": "https://bob.example.com",
                    "twitter": "https://x.com/bob",
                },
            },
            "not-an-object",
            {"contact": {"email": "skip@example.com"}},
            {"name": "   "},
            {
                "name": "Carol",
                "contact": {
                    "homepage": "http://insecure.example.com",
                    "email": "carol@example.com",
                },
            },
            123,
        ],
        "links": {
            "homepage": "https://plugin.example.com",
            "issues": "http://issues.example.com",
            "documentation": "https://docs.example.com",
            "community": "https://community.example.com",
            "unknown": "https://unknown.example.com",
            "funding": {
                "github": "https://github.com/sponsors/alice",
                "afdian": "http://afdian.example.com",
                "open_collective": "https://opencollective.com/demo",
                "paypal": "https://paypal.example.com",
                "custom": [
                    "https://custom.example.com/one",
                    "http://custom.example.com/insecure",
                    "https://custom.example.com/two",
                    12,
                ],
            },
        },
    }
    assert market.normalize_plugin_credits(raw) == {
        "contributors": [
            {
                "name": "Bob",
                "contact": {
                    "email": "bob@example.com",
                    "homepage": "https://bob.example.com",
                },
            },
            {"name": "Carol", "contact": {"email": "carol@example.com"}},
        ],
        "links": {
            "homepage": "https://plugin.example.com",
            "documentation": "https://docs.example.com",
            "community": "https://community.example.com",
            "funding": {
                "github": "https://github.com/sponsors/alice",
                "open_collective": "https://opencollective.com/demo",
                "custom": [
                    "https://custom.example.com/one",
                    "https://custom.example.com/two",
                ],
            },
        },
    }


def test_normalize_plugin_credits_deduplicates_contributor_names() -> None:
    assert market.normalize_plugin_credits(
        {
            "contributors": [
                {"name": "Bob", "contact": {"homepage": "https://bob.example.com"}},
                {"name": " bob ", "contact": {"homepage": "https://other.example.com"}},
            ]
        }
    ) == {
        "contributors": [
            {"name": "Bob", "contact": {"homepage": "https://bob.example.com"}},
        ],
        "links": {},
    }


def test_parse_metadata_yaml_bytes_keeps_raw_credit_structures():
    parsed = parse_metadata_yaml_bytes(
        b"name: astrbot_plugin_demo\n"
        b"contributors:\n"
        b"  - name: Bob\n"
        b"    extra: keep-raw\n"
        b"links:\n"
        b"  homepage: http://insecure.example.com\n"
        b"  funding:\n"
        b"    github: https://github.com/sponsors/bob\n"
    )
    assert parsed["contributors"] == [{"name": "Bob", "extra": "keep-raw"}]
    assert parsed["links"] == {
        "homepage": "http://insecure.example.com",
        "funding": {"github": "https://github.com/sponsors/bob"},
    }
    preview = market.build_plugin_submission_metadata_preview(
        "org", "astrbot_plugin_demo", metadata=parsed
    )
    assert "contributors" not in preview
    assert "links" not in preview


def test_yaml_nested_keys_do_not_override_top_level_and_long_description_is_preserved():
    text = "desc: " + "完整描述" * 80 + "\nnested:\n  desc: 不应覆盖\n  tags: [不应读取]\n"
    preview = market.build_plugin_submission_metadata_preview(
        "org", "astrbot_plugin_demo", metadata=market.parse_plugin_metadata_yaml(text)
    )
    assert preview["desc"] == "完整描述" * 80
    assert "tags" not in preview


def test_archive_accepts_description_alias_without_optional_display_name(tmp_path):
    text = "\n".join(
        [
            "name: astrbot_plugin_demo",
            "description: 插件描述",
            "version: v1.0.0",
            "author: Alice",
            "repo: https://github.com/org/astrbot_plugin_demo",
        ]
    )
    path = tmp_path / "plugin.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("metadata.yaml", text)
        archive.writestr("main.py", "# metadata compatibility fixture\n")
    result = ArchivePrechecker(load_settings({}).artifacts).inspect(
        path, expected_repo="https://github.com/org/astrbot_plugin_demo"
    )
    assert result.metadata["desc"] == "插件描述"
    assert "display_name" not in result.metadata
    payload = PluginRegistrationPayload(
        name="astrbot_plugin_demo",
        desc="插件描述",
        author="Alice",
        repo="https://github.com/org/astrbot_plugin_demo",
    )
    store = InMemoryMarketStore()
    plugin = store.register_plugin({"id": "alice", "github_login": "Alice"}, payload.model_dump())
    assert plugin["display_name"] == ""


def test_archive_rejects_non_string_core_fields(tmp_path):
    path = tmp_path / "invalid.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "metadata.yaml",
            "name: astrbot_plugin_demo\ndesc: [not, text]\nversion: v1.0.0\nauthor: Alice\nrepo: https://github.com/org/astrbot_plugin_demo\n",
        )
        archive.writestr("main.py", "# fixture\n")
    with pytest.raises(PrecheckError, match="desc"):
        ArchivePrechecker(load_settings({}).artifacts).inspect(
            path, expected_repo="https://github.com/org/astrbot_plugin_demo"
        )


def _write_plugin_archive(tmp_path, metadata_text: str):
    path = tmp_path / "plugin.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("metadata.yaml", metadata_text)
        archive.writestr("main.py", "# fixture\n")
    return path


def test_archive_records_view_warnings_without_blocking(tmp_path):
    path = _write_plugin_archive(
        tmp_path,
        "\n".join(
            [
                "name: astrbot_plugin_demo",
                "desc: 插件描述",
                "version: 1.0.0",
                "author: Alice",
                "repo: https://github.com/org/astrbot_plugin_demo",
                "views:",
                "  - name: workbench",
                "    target: plugin_page",
                "    actions: [submit]",
                "  - name: workbench",
                "    target: unknown_target",
                "    launcher: true",
            ]
        ),
    )
    result = ArchivePrechecker(load_settings({}).artifacts).inspect(
        path, expected_repo="https://github.com/org/astrbot_plugin_demo"
    )

    assert result.metadata["name"] == "astrbot_plugin_demo"
    joined = "\n".join(result.warnings)
    assert "actions" in joined
    assert "target" in joined
    assert "launcher" in joined
    assert "重复" in joined


def test_archive_reads_pages_alias_for_view_warnings(tmp_path):
    path = _write_plugin_archive(
        tmp_path,
        "\n".join(
            [
                "name: astrbot_plugin_demo",
                "desc: 插件描述",
                "version: 1.0.0",
                "author: Alice",
                "repo: https://github.com/org/astrbot_plugin_demo",
                "pages: not_a_list",
            ]
        ),
    )
    result = ArchivePrechecker(load_settings({}).artifacts).inspect(
        path, expected_repo="https://github.com/org/astrbot_plugin_demo"
    )

    assert any("pages" in warning for warning in result.warnings)


def test_archive_accepts_metadata_up_to_one_megabyte(tmp_path):
    filler = "描述" * 60_000
    path = _write_plugin_archive(
        tmp_path,
        "name: astrbot_plugin_demo\n"
        f"desc: {filler}\n"
        "version: 1.0.0\n"
        "author: Alice\n"
        "repo: https://github.com/org/astrbot_plugin_demo\n",
    )
    result = ArchivePrechecker(load_settings({}).artifacts).inspect(
        path, expected_repo="https://github.com/org/astrbot_plugin_demo"
    )

    assert result.metadata["desc"] == filler


def test_archive_rejects_metadata_above_one_megabyte(tmp_path):
    filler = "a" * (1024 * 1024)
    path = _write_plugin_archive(
        tmp_path,
        "name: astrbot_plugin_demo\n"
        f"desc: {filler}\n"
        "version: 1.0.0\n"
        "author: Alice\n"
        "repo: https://github.com/org/astrbot_plugin_demo\n",
    )

    with pytest.raises(PrecheckError, match="大小限制"):
        ArchivePrechecker(load_settings({}).artifacts).inspect(
            path, expected_repo="https://github.com/org/astrbot_plugin_demo"
        )


def test_archive_warns_about_unknown_category_without_blocking(tmp_path):
    path = _write_plugin_archive(
        tmp_path,
        "\n".join(
            [
                "name: astrbot_plugin_demo",
                "desc: 插件描述",
                "version: 1.0.0",
                "author: Alice",
                "repo: https://github.com/org/astrbot_plugin_demo",
                "category: chatbot",
            ]
        ),
    )
    result = ArchivePrechecker(load_settings({}).artifacts).inspect(
        path, expected_repo="https://github.com/org/astrbot_plugin_demo"
    )

    assert result.metadata["category"] == "chatbot"
    assert any("category" in warning for warning in result.warnings)


def test_archive_handles_malformed_view_declarations(tmp_path):
    path = _write_plugin_archive(
        tmp_path,
        "\n".join(
            [
                "name: astrbot_plugin_demo",
                "desc: 插件描述",
                "version: 1.0.0",
                "author: Alice",
                "repo: https://github.com/org/astrbot_plugin_demo",
                "views:",
                "  - name: ok_view",
                "    1: legacy_key",
                "  - name: list_target",
                "    target: [chat_message]",
            ]
        ),
    )
    result = ArchivePrechecker(load_settings({}).artifacts).inspect(
        path, expected_repo="https://github.com/org/astrbot_plugin_demo"
    )

    assert any("不接受的字段" in warning for warning in result.warnings)
    assert any("target" in warning for warning in result.warnings)
