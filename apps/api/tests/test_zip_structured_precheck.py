from __future__ import annotations

import asyncio
import base64
import io
import logging
import stat
import tempfile
import zipfile
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from typing import IO, Literal, TypeVar

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.main as market
from app.artifacts.archive import (
    MAX_METADATA_BYTES,
    ArchivePrechecker,
    PrecheckError,
    read_member,
    read_package_version,
)
from app.artifacts.repository import InMemoryArtifactRepository
from app.artifacts.runtime import build_artifact_runtime
from app.artifacts.stages.base import StageContext
from app.artifacts.stages.precheck import PrecheckStage
from app.artifacts.storage import LocalArtifactStorage
from app.config import load_settings
from app.store import InMemoryMarketStore
from test_artifact_pipeline import _activate_compatible_policy, byte_stream
from test_git_oauth_postgres import oauth_schema
from tests.github_access_helpers import install_github_access_double

URL = "/v1/plugins/zip/precheck"
REPO = "https://github.com/alice/astrbot_plugin_demo"
PLUGIN = {"name": "astrbot_plugin_demo", "author": "Alice", "desc": "Demo", "repo": REPO}
META = "name: astrbot_plugin_demo\nauthor: Alice\ndesc: Demo\nversion: v1.2.3\n"
GIT_META = META + f"repo: {REPO}\n"

KeyT = TypeVar("KeyT", bound=str | zipfile.ZipInfo)
ContentT = TypeVar("ContentT", bound=str | bytes)


def package(entries: Mapping[KeyT, ContentT], *, compressed: bool = False) -> bytes:
    buf = io.BytesIO()
    method = zipfile.ZIP_DEFLATED if compressed else zipfile.ZIP_STORED
    with zipfile.ZipFile(buf, "w", method) as archive:
        for path, content in entries.items():
            assert isinstance(path, (str, zipfile.ZipInfo))
            assert isinstance(content, (str, bytes))
            archive.writestr(path, content)
    return buf.getvalue()


def flat(metadata: str | bytes = META, **extra: str | bytes) -> bytes:
    return package({"metadata.yaml": metadata, "main.py": b"not Python\xff", **extra})


@pytest.fixture
def inspect_zip(tmp_path):
    def inspect(data, *, settings=None, **options):
        path = tmp_path / "source.zip"
        path.write_bytes(data)
        checker = ArchivePrechecker(settings or load_settings({}).artifacts)
        return checker.inspect_report(
            path, **{"strict_root": True, "hosting_mode": "zip", **options}
        )

    return inspect


def codes(report):
    return {i.code for i in report.issues}


@pytest.mark.unit
def test_strict_wrapper_ignores_finder_files_without_guessing_other_layouts(inspect_zip):
    entries = {"demo/main.py": "pass", "demo/metadata.yml": META}
    report = inspect_zip(package({**entries, "__MACOSX/._demo": "x", ".DS_Store": ""}))
    assert not report.valid and report.result is None
    assert codes(report) == {
        "entrypoint_missing",
        "metadata_missing",
        "archive_wrapper_dir_detected",
        "redundant_archive_entry",
    }
    assert report.structure.detected_wrapper_dir == "demo"
    issue = next(i for i in report.issues if i.code == "archive_wrapper_dir_detected")
    assert issue.path == "demo/" and "demo/" in issue.message and "demo/" in issue.hint
    for other in ({**entries, "LICENSE": ""}, {"demo/src/main.py": "pass"}, {"a/x": "", "b/y": ""}):
        assert inspect_zip(package(other)).structure.detected_wrapper_dir is None


@pytest.mark.unit
def test_compatibility_entry_points_keep_git_tree_and_enforce_strict_zip(tmp_path, inspect_zip):
    path = tmp_path / "source.zip"
    checker = ArchivePrechecker(load_settings({}).artifacts)
    wrapped = package({"demo/main.py": "pass", "demo/metadata.yml": GIT_META})
    report = inspect_zip(
        wrapped,
        strict_root=False,
        hosting_mode="git",
        expected_repo=REPO.upper().replace("HTTPS", "https"),
    )
    assert report.valid and report.structure.metadata_file == "metadata.yml"
    assert report.result == checker.inspect(path, expected_repo=REPO)
    assert read_package_version(path, expected_repo=REPO) == "v1.2.3"
    with pytest.raises(PrecheckError) as exc:
        read_package_version(path, strict_root=True, hosting_mode="zip")
    assert exc.value.code == "metadata_missing"
    path.write_bytes(flat())
    assert read_package_version(path, strict_root=True, hosting_mode="zip") == "v1.2.3"
    assert checker.inspect(path, strict_root=True, hosting_mode="zip").normalized_version == "1.2.3"
    with pytest.raises(PrecheckError) as exc:
        checker.inspect(path, expected_repo=REPO)
    assert exc.value.code == "metadata_required_field_missing" and exc.value.path == "metadata.yaml"


@pytest.mark.unit
def test_structure_counts_empty_and_ambiguous_without_parsing_arbitrary_metadata(inspect_zip):
    report = inspect_zip(package({"main.py": "", "metadata.yaml": "[", "metadata.yml": META}))
    assert codes(report) == {"entrypoint_empty", "metadata_ambiguous"}
    assert report.metadata_raw_text is report.metadata is None
    assert report.structure.to_dict() == {
        "has_root_main_py": True,
        "metadata_file": None,
        "detected_wrapper_dir": None,
        "file_count": 3,
        "unpacked_bytes": len(META) + 1,
        "redundant_entries": [],
    }


@pytest.mark.unit
def test_redundant_entries_are_distinct_bounded_and_nonblocking(inspect_zip):
    extras = {".git/": "", ".git/config": "", "lib/__pycache__/x.pyc": "", "__MACOSX/x": ""}
    extras.update({f"folder{i}/.DS_Store": "" for i in range(24)})
    report = inspect_zip(flat(**extras))
    assert report.valid and report.result is not None
    assert len(report.structure.redundant_entries) == 20
    assert report.structure.redundant_entries[:3] == (".git/", "lib/__pycache__/", "__MACOSX/")
    assert all(i.severity == "warning" and i.hint for i in report.issues)
    assert "result" not in report.to_dict()


@pytest.mark.unit
def test_collects_independent_archive_structure_and_field_errors(inspect_zip):
    link = zipfile.ZipInfo("link")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    data = package(
        {
            "../bad": "",
            "C:/drive": "",
            "a\\b": "",
            "/abs": "",
            "x/y/deep": "",
            "foo": "",
            "FOO": "",
            "x.wasm": "",
            "p.so": "",
            link: "file",
            ".gitmodules": "",
            "pic": "version https://git-lfs.github.com/spec/v1\n",
            "big": "x" * 256,
            "main.py": "",
            "metadata.yaml": "name: bad\nversion: bad/value\nauthor: a/b\n",
        }
    )
    limits = replace(load_settings({}).artifacts, max_path_depth=2, max_file_bytes=128)
    report = inspect_zip(data, settings=limits)
    assert not report.valid and report.result is None
    assert codes(report) == {
        "path_traversal",
        "duplicate_path",
        "native_binary_not_supported",
        "symlink_not_allowed",
        "path_too_deep",
        "submodule_not_supported",
        "git_lfs_not_supported",
        "file_too_large",
        "entrypoint_empty",
        "plugin_name_invalid",
        "version_invalid",
        "version_path_unsafe",
        "metadata_required_field_missing",
        "plugin_author_invalid",
    }
    assert sum(i.code == "path_traversal" for i in report.issues) == 4
    assert all(i.severity == "error" for i in report.issues)
    assert report.metadata is not None
    assert report.metadata["name"] == "bad"
    assert len(inspect_zip(package({f"{i}.wasm": "" for i in range(300)})).issues) == 200


@pytest.mark.unit
def test_corrupt_encrypted_and_nul_names_do_not_hide_other_diagnostics(inspect_zip):
    data = bytearray(
        package({"secret": "", "nullname": "", "bad": b"faulty-data", "metadata.yaml": "{}"})
    )
    data[data.index(b"PK\x01\x02") + 8] |= 1
    data = data.replace(b"nullname", b"null\x00ame").replace(b"faulty-data", b"broken-data")
    report = inspect_zip(data)
    assert {"encrypted_entry", "path_traversal", "zip_read_failed", "entrypoint_missing"} <= codes(
        report
    )
    assert report.metadata == {}
    assert codes(inspect_zip(package({"payload": "0" * 10000}, compressed=True))) >= {
        "zip_bomb_suspected"
    }


@pytest.mark.unit
def test_archive_limits_stop_before_reading_members(inspect_zip, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("member was read after a fatal archive error")

    original = zipfile.ZipFile.open

    def guarded(
        archive: zipfile.ZipFile,
        name: str | zipfile.ZipInfo,
        mode: Literal["r", "w"] = "r",
        *,
        force_zip64: bool = False,
    ) -> IO[bytes]:
        if mode == "r":
            forbidden()
        result = original(archive, name, mode, force_zip64=force_zip64)
        return result

    monkeypatch.setattr(zipfile.ZipFile, "open", guarded)
    for data, overrides, code in [
        (b"invalid", {}, "invalid_zip"),
        (package({}), {}, "empty_archive"),
        (flat(), {"max_files": 1}, "too_many_files"),
        (package({f"d{i}/": "" for i in range(258)}), {"max_files": 1}, "too_many_files"),
        (flat(), {"max_unpacked_bytes": len(META)}, "archive_unpacked_too_large"),
    ]:
        assert codes(
            inspect_zip(data, settings=replace(load_settings({}).artifacts, **overrides))
        ) == {code}


def forge_size(data, size=10):
    forged = bytearray(data)
    offset = forged.index(b"PK\x01\x02") + 24
    forged[offset : offset + 4] = size.to_bytes(4, "little")
    return bytes(forged)


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.unit
def test_forged_file_size_is_not_a_read_limit(inspect_zip, tmp_path, compressed):
    data = forge_size(
        package({"main.py": b"a" * 131072, "metadata.yaml": META}, compressed=compressed)
    )
    settings = replace(load_settings({}).artifacts, max_compression_ratio=2000)
    report = inspect_zip(data, settings=settings)
    assert codes(report) == {"zip_size_mismatch"} and report.metadata_raw_text == META
    report = inspect_zip(data, settings=replace(settings, max_file_bytes=65536))
    assert codes(report) == {"file_too_large"}
    assert report.structure.unpacked_bytes == 65537 + len(META)
    with pytest.raises(PrecheckError) as exc:
        read_member(tmp_path / "source.zip", "main.py", max_bytes=65536)
    assert exc.value.code == "file_too_large"
    report = inspect_zip(data, settings=replace(settings, max_unpacked_bytes=70000))
    assert "archive_unpacked_too_large" in codes(report)
    assert report.structure.unpacked_bytes == 70001 and report.metadata is None
    if compressed:
        assert codes(inspect_zip(data)) == {"zip_bomb_suspected"}


@pytest.mark.unit
def test_forged_metadata_size_and_unsupported_compression(inspect_zip, tmp_path):
    data = forge_size(flat(b"x" * (MAX_METADATA_BYTES + 1)))
    assert codes(inspect_zip(data)) == {"metadata_too_large"}
    with pytest.raises(PrecheckError) as exc:
        read_package_version(tmp_path / "source.zip", hosting_mode="zip")
    assert exc.value.code == "metadata_too_large"
    unsupported = bytearray(flat())
    unsupported[unsupported.index(b"PK\x01\x02") + 10] = zipfile.ZIP_LZMA
    assert codes(inspect_zip(unsupported)) == {"unsupported_compression"}


@pytest.mark.parametrize(
    "paths", [("foo", "foo/bar.py"), ("Foo/a/b", "foo"), ("foo/", "FOO"), ("foo", "FOO/bar/")]
)
@pytest.mark.unit
def test_file_directory_conflicts(inspect_zip, paths):
    assert codes(inspect_zip(flat(**dict.fromkeys(paths, b"")))) == {"duplicate_path"}


@pytest.mark.unit
def test_stripped_wrapper_does_not_collide_with_inner_directory(inspect_zip):
    entries = {
        "repo-main/": "",
        "repo-main/repo-main/": "",
        "repo-main/repo-main/helper.py": "pass",
        "repo-main/metadata.yaml": GIT_META,
        "repo-main/main.py": "pass",
    }
    assert inspect_zip(package(entries), strict_root=False, hosting_mode="git").valid


@pytest.mark.parametrize(
    "text,code",
    [
        ("name: &a test\ndesc: *a", "metadata_alias_not_allowed"),
        ("name: first\nname: second", "metadata_invalid"),
        ("name: [", "metadata_invalid"),
        ("- not a mapping", "metadata_invalid"),
        ("nested: {a: 1, a: 2}", "metadata_invalid"),
    ],
)
@pytest.mark.unit
def test_invalid_yaml_retains_editable_source(inspect_zip, text, code):
    report = inspect_zip(flat(text))
    assert codes(report) == {code} and report.metadata_raw_text == text and report.metadata is None
    if text.startswith("name:") and code == "metadata_invalid":
        assert "行" in report.issues[0].message and "列" in report.issues[0].message


@pytest.mark.parametrize(
    "source,detail",
    [
        ("name: &a test\ndesc: *a", "不能使用 YAML alias（第 2 行，第 7 列）"),
        ("name: first\nname: second", "包含重复字段 name（第 2 行，第 1 列）"),
        ("[name]: test", "键名必须是标量（第 1 行，第 1 列）"),
    ],
)
@pytest.mark.unit
def test_yaml_error_locations(inspect_zip, source, detail):
    assert detail in inspect_zip(flat(source)).issues[0].message


@pytest.mark.unit
def test_yaml_extension_dates_are_json_strings(inspect_zip):
    report = inspect_zip(flat(META + "released: 2026-01-01\next: [2026-01-01T12:00:00Z]"))
    assert report.valid and report.metadata is not None
    assert report.metadata["released"] == "2026-01-01"
    assert report.metadata["ext"] == ["2026-01-01T12:00:00+00:00"]


@pytest.mark.parametrize(
    "value",
    [
        "!!int ''",
        "!!bool invalid",
        "!!timestamp invalid",
        "!!binary QQ==",
        "!!set {a: null}",
        ".inf",
        ".nan",
        "[" * 33 + "]" * 33,
    ],
)
@pytest.mark.unit
def test_invalid_yaml_extension_is_structured(inspect_zip, value):
    assert codes(inspect_zip(flat(META + f"ext: {value}"))) == {"metadata_invalid"}


@pytest.mark.unit
def test_metadata_bytes_and_required_fields(inspect_zip):
    for data, code in [
        (b"\xff", "metadata_invalid"),
        (b"x" * (MAX_METADATA_BYTES + 1), "metadata_too_large"),
    ]:
        report = inspect_zip(flat(data))
        assert codes(report) == {code} and report.metadata_raw_text is None
    oversized = package(
        {"metadata.yaml": b"x" * (MAX_METADATA_BYTES + 1), "main.py": "pass"}, compressed=True
    )
    assert codes(inspect_zip(oversized)) == {"metadata_too_large", "zip_bomb_suspected"}
    report = inspect_zip(
        flat("name: 42\ndesc: ''\ndescription: fallback\nversion: 1\nauthor: []"),
        hosting_mode="git",
    )
    assert {i.field for i in report.issues if i.code == "metadata_required_field_missing"} == {
        "name",
        "desc",
        "version",
        "author",
        "repo",
    }
    assert report.metadata is not None
    assert report.metadata["desc"] == ""
    description_report = inspect_zip(flat(META.replace("desc:", "description:")))
    assert description_report.metadata is not None
    assert description_report.metadata["desc"] == "Demo"


@pytest.mark.unit
def test_optional_fields_and_compatibility_warnings(inspect_zip):
    metadata = (
        META
        + "display_name: 1\nshort_desc: false\nastrbot_version: []\ntags: [42]\nsocial_link: http://site.test\n"
    )
    report = inspect_zip(flat(metadata), expected_release_tag="v2")
    assert {i.field for i in report.issues if i.code == "metadata_field_type_invalid"} == {
        "display_name",
        "short_desc",
        "astrbot_version",
    }
    assert {
        "release_version_mismatch",
        "metadata_tags_invalid",
        "metadata_social_link_invalid",
    } <= codes(report)
    for tags in ("invalid", "[1]", "[a, '  ']"):
        assert codes(inspect_zip(flat(META + f"tags: {tags}"), max_plugin_tags=1)) == {
            "metadata_tags_invalid"
        }
    report = inspect_zip(flat(META + "tags: [a, b]"), max_plugin_tags=1)
    assert report.valid and report.result is not None
    assert codes(report) == {"metadata_tags_warning"}
    warning = report.issues[0]
    assert (
        warning.severity == "warning"
        and warning.category == "metadata"
        and warning.field == "tags"
        and warning.message == "插件标签超过建议上限 1 个，不阻断发布"
    )
    assert report.result.warnings == (warning.message,)
    for field in ("views", "pages"):
        report = inspect_zip(
            flat(
                META
                + f"category: bad\n{field}: [{{name: a, target: wrong}}]\nsocial_link: https://example.test/a\n"
            )
        )
        assert report.valid and codes(report) == {
            "metadata_category_warning",
            "metadata_view_warning",
        }
        assert {i.field for i in report.issues} == {"category", field}
        assert all(i.severity == "warning" and i.category == "metadata" for i in report.issues)


@pytest.mark.unit
def test_explicit_null_and_blank_optional_fields(inspect_zip):
    fields = ("display_name", "short_desc", "astrbot_version", "tags", "social_link")
    report = inspect_zip(flat(META + "".join(f"{field}: null\n" for field in fields)))
    assert {i.field: i.code for i in report.issues} == {
        **dict.fromkeys(fields[:3], "metadata_field_type_invalid"),
        "tags": "metadata_tags_invalid",
        "social_link": "metadata_social_link_invalid",
    }
    for link in ("''", "'  '", "42", "http://example.test"):
        assert codes(inspect_zip(flat(META + f"social_link: {link}"))) == {
            "metadata_social_link_invalid"
        }
    assert codes(inspect_zip(flat(META + "tags: []"))) == {"metadata_tags_invalid"}


@pytest.mark.parametrize(
    "alias,official",
    [("ai_tools", "ai_context"), ("integrations", "integration"), ("utilities", "utility")],
)
@pytest.mark.unit
def test_legacy_category_warns_with_official_replacement(inspect_zip, alias, official):
    report = inspect_zip(flat(META + f"category: {alias}"))
    assert report.valid and codes(report) == {"metadata_category_warning"}
    assert "历史分类别名" in report.issues[0].message and repr(official) in report.issues[0].message
    assert not inspect_zip(flat(META + f"category: {official}")).issues


@pytest.mark.unit
def test_repo_and_identity_rules(inspect_zip):
    for repo in ("http://example.test", "123", "https://[", '"https://site.test/\\n"'):
        report = inspect_zip(flat(META + f"repo: {repo}"), expected_repo=REPO)
        assert report.valid and codes(report) == {"metadata_repo_invalid_hint"}
        assert report.issues[0].hint
    assert not inspect_zip(flat(META + "repo: https://docs.test/page"), expected_repo=REPO).issues
    assert codes(inspect_zip(flat(META + "repo: https://docs.test/page"), hosting_mode="git")) == {
        "repo_invalid"
    }
    assert codes(inspect_zip(flat(GIT_META), hosting_mode="git", expected_repo=REPO + "2")) == {
        "metadata_repo_mismatch"
    }
    assert inspect_zip(
        flat(META.replace("Alice", "Bob")), expected_name=" ASTRBOT_PLUGIN_DEMO "
    ).valid
    assert "plugin_author_invalid" in codes(inspect_zip(flat(META.replace("Alice", '"Alice\\t"'))))


def make_app(tmp_path, **env):
    settings = load_settings(
        {
            "ARTIFACTS_ENABLED": "false",
            "ARTIFACT_LOCAL_ROOT": str(tmp_path / "storage"),
            "GITHUB_METADATA_SYNC_ENABLED": "false",
            **env,
        }
    )
    return market.create_app(settings=settings, store=InMemoryMarketStore())


def _app(client: TestClient) -> FastAPI:
    app = client.app
    assert isinstance(app, FastAPI)
    return app


def login(client, name="alice", *, verified=True):
    store = _app(client).state.store
    user = store.create_email_user(
        username=name,
        email=f"{name}@example.test",
        password_hash="unused",
        email_verified_at="2025-01-01T00:00:00Z" if verified else None,
    )
    token = store.create_session(user["id"])["token"]
    client.cookies.set(_app(client).state.settings.session_cookie_name, token)
    return user


def post(client, data=None, *, plugin_id="", filename="demo.zip"):
    return client.post(
        URL,
        files={"file": (filename, flat() if data is None else data, "application/zip")},
        data={"plugin_id": plugin_id},
    )


@pytest.mark.unit
def test_precheck_access_openapi_and_verified_email(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        assert URL not in client.get("/openapi.json").json()["paths"]
        assert post(client).status_code == 401
        user = login(client, verified=False)
        schema = client.get("/openapi.json").json()
        assert schema["paths"][URL]["post"]["tags"] == ["user"]
        assert "ZipPrecheckResponse" in schema["components"]["schemas"]
        body = schema["paths"][URL]["post"]["requestBody"]
        form = body["content"]["multipart/form-data"]["schema"]
        assert body["required"] and form["required"] == ["file"]
        assert form["properties"]["file"]["format"] == "binary"
        assert form["properties"]["plugin_id"]["type"] == "string"
        denied = post(client)
        assert denied.status_code == 403 and denied.json()["code"] == "email_verification_required"
        store = app.state.store
        store.upsert_oauth_identity(
            user_id=user["id"],
            provider="github",
            instance_url="https://github.com",
            provider_user_id="10",
            provider_login="alice",
        )
        assert post(client).json()["valid"]
        store.state["users"][0]["muted_until"] = "2099-01-01T00:00:00Z"
        assert post(client).json()["code"] == "user_muted"


@pytest.mark.unit
def test_precheck_rejects_before_parsing_multipart(tmp_path, monkeypatch):
    app = make_app(tmp_path, ZIP_PRECHECK_RPM="1", ARTIFACT_MAX_UPLOAD_BYTES="1000")
    headers = {"content-type": "multipart/form-data", "content-length": "300000"}
    with TestClient(app) as client:
        monkeypatch.setattr(
            "starlette.requests.Request.form", lambda *a, **kw: pytest.fail("parsed body")
        )

        def rejected(status, code):
            response = client.post(URL, headers=headers, content=b"invalid")
            assert response.status_code == status and response.json()["code"] == code

        rejected(401, "not_authenticated")
        login(client, verified=False)
        rejected(403, "email_verification_required")
        user = app.state.store.state["users"][0]
        user["muted_until"] = "2099-01-01T00:00:00Z"
        rejected(403, "user_muted")
        user["muted_until"] = None
        user["email_verified_at"] = "2025-01-01T00:00:00Z"
        rejected(413, "archive_too_large")
        rejected(429, "zip_precheck_rate_limited")


@pytest.mark.unit
def test_invalid_multipart_and_missing_zip(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        login(client)
        for content_type in ("multipart/form-data", "multipart/form-data; boundary=bad"):
            response = client.post(URL, content=b"invalid", headers={"content-type": content_type})
            assert response.status_code == 400 and response.json()["code"] == "invalid_multipart"
        for field in ("file", "other"):
            response = client.post(URL, files={field: (None, "not a file")})
            assert response.status_code == 422 and response.json()["code"] == "zip_file_required"


@pytest.mark.unit
def test_chunked_precheck_stops_at_raw_body_limit(tmp_path):
    app = make_app(tmp_path, ARTIFACT_MAX_UPLOAD_BYTES="1000")
    with TestClient(app) as client:
        login(client)

        async def chunks():
            yield b'--zip\r\nContent-Disposition: form-data; name="file"; filename="demo.zip"\r\n\r\n'
            for _ in range(5):
                yield b"x" * 65536
            pytest.fail("read past the raw request limit")

        async def scenario():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                cookies=client.cookies,
            ) as stream:
                return await stream.post(
                    URL,
                    headers={"content-type": "multipart/form-data; boundary=zip"},
                    content=chunks(),
                )

        response = asyncio.run(scenario())
        assert "content-length" not in response.request.headers
        assert response.status_code == 413 and response.json()["code"] == "archive_too_large"


@pytest.mark.unit
def test_revoked_memory_session_is_denied_without_mutation(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        login(client)
        store = _app(client).state.store
        token = client.cookies[_app(client).state.settings.session_cookie_name]
        store.state["sessions"][0]["revoked_at"] = "2025-01-01T00:00:00Z"
        before = deepcopy(store.state)
        assert store.get_user_by_session(token, read_only=True) is None
        assert store.get_session_by_token(token) is None
        assert store.state == before


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.unit
def test_precheck_no_persistence_and_cleanup(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    app = make_app(
        tmp_path,
        ARTIFACTS_ENABLED=str(enabled),
        ARTIFACT_MAX_UPLOAD_BYTES="1000",
        DATABASE_URL="postgresql://example.invalid/market",
        ARTIFACT_CDN_BASE_URL="https://cdn.example.test",
    )
    with TestClient(app) as client:
        login(client)
        runtime = app.state.artifact_runtime
        store = app.state.store
        store.state["options"]["MAX_PLUGIN_TAGS"] = "1"
        before = deepcopy(store.state)
        files = set(tmp_path.rglob("*"))
        valid = post(client, filename="demo.ZIP")
        assert valid.status_code == 200 and valid.json()["valid"]
        assert set(valid.json()) == {
            "valid",
            "metadata",
            "metadata_raw_text",
            "issues",
            "structure",
        }
        assert valid.json()["metadata_raw_text"] == META
        assert valid.json()["structure"]["has_root_main_py"]
        assert set(valid.headers["cache-control"].split(", ")) == {"private", "no-store"}
        bad = post(client, flat(META + "tags: [a, b]"))
        assert bad.json()["valid"]
        assert bad.json()["issues"] == [
            {
                "code": "metadata_tags_warning",
                "severity": "warning",
                "category": "metadata",
                "message": "插件标签超过建议上限 1 个，不阻断发布",
                "path": "metadata.yaml",
                "field": "tags",
                "hint": "",
            }
        ]
        assert not post(client, b"corrupt").json()["valid"]
        invalid = post(client, filename="test.zip.txt")
        assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_zip_filename"
        large = post(client, b"x" * 1001)
        assert large.status_code == 413 and large.json()["code"] == "archive_too_large"
        assert large.headers["cache-control"] == "private, no-store"
        assert store.state == before and set(tmp_path.rglob("*")) == files
        if enabled:
            assert runtime.repository is not None
            assert not runtime.repository.artifacts and not runtime.repository.jobs
        else:
            assert not runtime.available


@pytest.mark.integration
def test_postgres_concurrent_prechecks_leave_sessions_and_artifacts_unchanged(tmp_path):
    async def scenario():
        async with oauth_schema() as (store, db):
            settings = load_settings(
                {"ARTIFACTS_ENABLED": "false", "ARTIFACT_LOCAL_ROOT": str(tmp_path)}
            )
            app = market.create_app(settings, store=store)
            session = await store.create_session("owner-1")
            await db.execute(
                "UPDATE market_user_sessions SET last_seen_at = now() - interval '1 day'"
            )
            before = await db.fetch("SELECT * FROM market_user_sessions")
            async with httpx.AsyncClient(
                base_url="http://market.test",
                transport=httpx.ASGITransport(app=app),
                cookies={settings.session_cookie_name: session["token"]},
            ) as client:
                responses = await asyncio.gather(
                    *(
                        client.post(URL, files={"file": ("demo.zip", data)})
                        for data in (flat(), b"bad")
                    )
                )
                assert [response.json()["valid"] for response in responses] == [True, False]
                assert await db.fetch("SELECT * FROM market_user_sessions") == before
                assert await db.fetchval("SELECT count(*) FROM plugin_artifacts") == 0
                await db.execute("UPDATE market_user_sessions SET expires_at = now()")
                assert (
                    await client.post(URL, files={"file": ("demo.zip", flat())})
                ).status_code == 401
                assert (
                    await db.fetchval(
                        "SELECT count(*) FROM market_user_sessions WHERE revoked_at IS NULL"
                    )
                    == 1
                )

    asyncio.run(scenario())


@pytest.mark.unit
def test_rate_limit_is_independent_for_ip_and_user(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from unittest.mock import Mock

    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 1, 1, 0, 0, 15, tzinfo=UTC)
    monkeypatch.setattr("app.artifacts.routes.datetime", clock)
    app = make_app(
        tmp_path, ZIP_PRECHECK_RPM="1", ZIP_SUBMISSION_RPM="4", ZIP_MAX_PENDING_PLUGINS_PER_USER="3"
    )
    cfg = app.state.artifact_runtime.config
    assert cfg.zip_submission_rpm == 4 and cfg.zip_max_pending_plugins_per_user == 3
    with TestClient(app) as client:
        login(client)
        assert post(client).status_code == 200
        with TestClient(app, client=("192.0.2.2", 1000)) as other_ip:
            other_ip.cookies.update(client.cookies)
            limited = post(other_ip)
            assert (
                limited.status_code == 429 and limited.json()["code"] == "zip_precheck_rate_limited"
            )
            assert limited.headers["Retry-After"] == "45"
        login(client, "bob")
        assert post(client).status_code == 429
        assert all(k.startswith("rate_limit:zip_precheck:") for k in app.state.rate_limit_counters)


@pytest.mark.unit
def test_update_mode_checks_access_identity_and_git_repo(tmp_path):
    app = make_app(tmp_path)
    with TestClient(app) as client:
        user = login(client)
        store = app.state.store
        plugin_id = store.register_plugin(user, PLUGIN)["id"]
        assert post(client, plugin_id="unknown").status_code == 404
        assert post(client, flat(GIT_META), plugin_id=plugin_id).json()["valid"]
        bad = post(client, flat(GIT_META.replace("alice/", "bob/")), plugin_id=plugin_id)
        assert bad.json()["issues"][0]["code"] == "metadata_repo_mismatch"
        store.state["plugins"][0]["hosting_mode"] = "zip"
        assert post(client, plugin_id=plugin_id).json()["valid"]
        author_changed = flat(META.replace("Alice", "Bob"))
        assert not post(client, author_changed, plugin_id=plugin_id).json()["valid"]
        mismatch = flat(META.replace("Alice", "Bob").replace("demo", "another"))
        issues = post(client, mismatch, plugin_id=plugin_id).json()["issues"]
        assert {i["field"] for i in issues if i["code"] == "plugin_identity_mismatch"} == {
            "name",
            "author",
        }
        other = login(client, "bob")
        denied = post(client, plugin_id=plugin_id)
        assert denied.status_code == 403 and denied.json()["code"] == "plugin_owner_required"
        grant = store.create_plugin_management_grant(
            user["id"], other["id"], "selected", [plugin_id]
        )
        store.accept_plugin_management_grant(grant["id"], other["id"])
        assert post(client, plugin_id=plugin_id).json()["valid"]


@pytest.mark.parametrize(
    "wrapped,source_repo,source_type,success",
    [
        (True, "", "upload", False),
        (False, "", "upload", True),
        (True, REPO, "upload", False),
        (True, REPO, "git", True),
        (False, REPO, "upload", True),
    ],
)
@pytest.mark.unit
def test_stage_records_diagnostics_and_only_enqueues_diff_for_valid_archives(
    tmp_path, wrapped, source_repo, source_type, success
):
    async def scenario():
        store = InMemoryMarketStore()
        owner = store.upsert_github_user({"id": "10", "login": "alice"})
        plugin = store.register_plugin(owner, PLUGIN)
        repository = InMemoryArtifactRepository(store=store)
        policy = await _activate_compatible_policy(repository)
        storage = LocalArtifactStorage(tmp_path, "https://cdn.example.test")
        prefix = "outer/" if wrapped else ""
        metadata = GIT_META if source_repo else META
        data = package(
            {prefix + "main.py": "pass", prefix + "metadata.yaml": metadata + "category: unknown\n"}
        )
        saved = await storage.put_quarantine(
            byte_stream(data), "artifacts/demo/source.zip", len(data)
        )
        artifact = await repository.create_artifact(
            {
                "plugin_id": plugin["id"],
                "source_type": source_type,
                "source_repo": source_repo,
                "quarantine_key": saved.key,
                "archive_sha256": saved.sha256,
                "size_bytes": len(data),
                "submitted_by": owner["id"],
                "policy_version_id": policy["id"],
            }
        )
        artifact_for_stage = await repository.get_artifact(artifact["id"])
        assert artifact_for_stage is not None
        context = StageContext.create(
            job={"id": "pre", "type": "precheck"},
            artifact=artifact_for_stage,
            policy=policy,
            repository=repository,
            storage=storage,
            logger=logging.getLogger(__name__),
            tools={"prechecker": ArchivePrechecker(load_settings({}).artifacts)},
        )
        outcome = await PrecheckStage().execute(context)
        (run,) = await repository.list_review_runs(artifact["id"])
        assert run["ruleset_version"] == "precheck-v3"
        raw = run["raw_result"]
        assert raw["structure"]["has_root_main_py"] is success
        assert not repository.external_review_requests
        if success:
            assert outcome.kind == "completed" and run["status"] == "succeeded"
            assert raw["issues"][0]["code"] == "metadata_category_warning"
            assert [job["type"] for job in repository.jobs.values()] == ["diff_graph"]
        else:
            assert outcome.kind == "blocked" and run["status"] == "failed"
            assert raw["structure"]["detected_wrapper_dir"] == "outer"
            assert {i["code"] for i in raw["issues"]} == {
                "entrypoint_missing",
                "metadata_missing",
                "archive_wrapper_dir_detected",
            }
            assert raw["code"] == outcome.error_code
            rejected_artifact = await repository.get_artifact(artifact["id"])
            assert rejected_artifact is not None
            assert rejected_artifact["review_status"] == "rejected"
            assert not repository.jobs and not repository.files
            assert [d["action"] for d in repository.decisions.values()] == ["auto_reject"]

    asyncio.run(scenario())


@pytest.mark.parametrize("source_type", ["upload", "git", "zip"])
@pytest.mark.parametrize("dynamic", [False, True])
@pytest.mark.unit
def test_runtime_precheck_checks_identity_and_tag_limit(tmp_path, source_type, dynamic):
    async def scenario():
        store = InMemoryMarketStore()
        settings = load_settings(
            {
                "ARTIFACTS_ENABLED": "true",
                "ARTIFACT_LOCAL_ROOT": str(tmp_path),
                "ARTIFACT_CDN_BASE_URL": "https://cdn.example.test",
                "DATABASE_URL": "postgresql://example.invalid/market",
                "MAX_PLUGIN_TAGS": "8" if dynamic else "1",
            }
        )
        runtime = build_artifact_runtime(settings, store)
        await runtime.start(store)
        try:
            repository = runtime.repository
            storage = runtime.storage
            job_runner = runtime.job_runner
            assert repository is not None
            assert storage is not None
            assert job_runner is not None
            if dynamic:
                store.state["options"]["MAX_PLUGIN_TAGS"] = "1"
            owner = store.upsert_github_user({"id": "10", "login": "alice"})
            zip_hosted = source_type == "zip"
            plugin = store.register_plugin(
                owner, {**PLUGIN, "hosting_mode": "zip" if zip_hosted else "git"}
            )
            policy = await _activate_compatible_policy(repository)
            metadata = META.replace("demo", "other").replace("Alice", "Bob")
            data = flat(metadata + "tags: [a, b]\n")
            saved = await storage.put_quarantine(
                byte_stream(data), "artifacts/demo/source.zip", len(data)
            )
            artifact = await repository.create_artifact(
                {
                    "plugin_id": plugin["id"],
                    "source_type": "upload" if zip_hosted else source_type,
                    "source_repo": "" if zip_hosted else REPO,
                    "quarantine_key": saved.key,
                    "archive_sha256": saved.sha256,
                    "size_bytes": len(data),
                    "submitted_by": owner["id"],
                    "policy_version_id": policy["id"],
                }
            )
            await job_runner._run_review_stage(
                {"id": "pre", "type": "precheck", "artifact_id": artifact["id"]}
            )
            (run,) = await repository.list_review_runs(artifact["id"])
            assert run["status"] == "failed" and not repository.jobs
            assert {issue["field"]: issue["code"] for issue in run["raw_result"]["issues"]} == {
                "name": "plugin_identity_mismatch",
                "tags": "metadata_tags_warning",
                **(
                    {"author": "plugin_identity_mismatch"}
                    if zip_hosted
                    else {"repo": "metadata_required_field_missing"}
                ),
            }
        finally:
            await runtime.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_github_root_check_preview_and_non_cdn_submission(tmp_path, monkeypatch):
    app = make_app(tmp_path, GITHUB_METADATA_SYNC_ENABLED="true")
    store = app.state.store
    user = store.upsert_github_user({"id": "10", "login": "alice"})
    install_github_access_double(app)
    root = [{"name": "main.py", "type": "dir"}]
    metadata_unavailable = False

    async def github_get(client, url, headers, store=None):
        if url.endswith("/contents/metadata.yaml"):
            if metadata_unavailable:
                return httpx.Response(503)
            return httpx.Response(
                200, json={"content": base64.b64encode(GIT_META.encode()).decode()}
            )
        if url.endswith("/contents"):
            return httpx.Response(200, json=root) if root is not None else httpx.Response(503)
        if url.endswith("/astrbot_plugin_demo"):
            return httpx.Response(200, json={"default_branch": "main", "private": False})
        return httpx.Response(404)

    monkeypatch.setattr(market, "github_get", github_get)
    with TestClient(app) as client:
        client.cookies.set(
            app.state.settings.session_cookie_name, store.create_session(user["id"])["token"]
        )
        preview = "/v1/plugins/submissions/metadata-preview"
        submit = "/v1/plugins/submissions"
        assert client.post(preview, json={"repo": REPO}).json()["has_root_main_py"] is False
        for path, body in [(preview, {"repo": REPO, "strict": True}), (submit, PLUGIN)]:
            response = client.post(path, json=body)
            assert (
                response.status_code == 400
                and response.json()["error"] == market.MISSING_ROOT_MAIN_MESSAGE
            )
        assert not store.state["plugins"]
        root = None
        for path, body in [(preview, {"repo": REPO, "strict": True}), (submit, PLUGIN)]:
            response = client.post(path, json=body)
            assert (
                response.status_code == 502
                and response.json()["error"] == market.ROOT_MAIN_UNAVAILABLE_MESSAGE
            )
        assert not store.state["plugins"]
        root = [{"name": "main.py", "type": "file"}]
        metadata_unavailable = True
        assert client.post(submit, json=PLUGIN).status_code == 502
        assert not store.state["plugins"]
        metadata_unavailable = False
        assert client.post(preview, json={"repo": REPO}).json()["has_root_main_py"] is True
        response = client.post(submit, json=PLUGIN)
        assert response.status_code == 201
        assert (
            "_has_root_main_py" not in response.json()
            and "_has_root_main_py" not in store.state["plugins"][0]
        )


@pytest.mark.unit
def test_unknown_root_does_not_block_preview(monkeypatch):
    async def fetch_metadata(*args, **kwargs):
        return PLUGIN

    async def unavailable(*args, **kwargs):
        raise httpx.ReadTimeout("unavailable")

    monkeypatch.setattr(market, "fetch_github_plugin_metadata_files", fetch_metadata)
    monkeypatch.setattr(market, "fetch_github_repo_directory", unavailable)
    settings = load_settings({"GITHUB_METADATA_SYNC_ENABLED": "true"})
    preview = asyncio.run(market.fetch_plugin_submission_metadata_preview(REPO, settings, {}))
    assert preview["name"] == PLUGIN["name"] and "has_root_main_py" not in preview
    with pytest.raises(market.GithubMetadataError) as exc:
        asyncio.run(
            market.fetch_plugin_submission_metadata_preview(REPO, settings, {}, strict=True)
        )
    assert (
        exc.value.status_code == 502 and exc.value.message == market.ROOT_MAIN_UNAVAILABLE_MESSAGE
    )

    async def unexpected(*args, **kwargs):
        raise AssertionError("unexpected request")

    monkeypatch.setattr(market, "fetch_github_repo_directory", unexpected)
    with pytest.raises(AssertionError, match="unexpected request"):
        asyncio.run(market.fetch_plugin_submission_metadata_preview(REPO, settings, {}))
