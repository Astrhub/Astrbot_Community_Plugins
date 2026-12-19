from __future__ import annotations

import hashlib
import mimetypes
import re
import stat
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

import yaml
from packaging.version import InvalidVersion, Version

from ..config import ArtifactSettings
from .policy import resolve_plugin_category

PRECHECK_RULESET_VERSION = "precheck-v2"
PLUGIN_NAME_PATTERN = re.compile(r"^astrbot_plugin_[a-z0-9_]+$")
GITHUB_HOSTS = {"github.com", "www.github.com"}
NATIVE_SUFFIXES = {
    ".a",
    ".app",
    ".bin",
    ".com",
    ".dll",
    ".dylib",
    ".exe",
    ".msi",
    ".o",
    ".pyd",
    ".so",
    ".wasm",
}
TEXT_SUFFIXES = {
    ".cfg",
    ".css",
    ".csv",
    ".html",
    ".ini",
    ".js",
    ".json",
    ".md",
    ".pth",
    ".py",
    ".rst",
    ".sh",
    ".toml",
    ".ts",
    ".txt",
    ".vue",
    ".yaml",
    ".yml",
}
MAX_METADATA_BYTES = 1024 * 1024
LANGUAGE_BY_SUFFIX = {
    ".css": "css",
    ".html": "html",
    ".js": "javascript",
    ".json": "json",
    ".md": "markdown",
    ".py": "python",
    ".sh": "shell",
    ".toml": "toml",
    ".ts": "typescript",
    ".vue": "vue",
    ".yaml": "yaml",
    ".yml": "yaml",
}
_EXCLUDED_TEST_DIRS = frozenset({"tests", "test", "__tests__"})
_EXCLUDED_TEST_SUFFIXES = (
    "_test.py",
    ".test.js",
    ".test.ts",
    ".test.jsx",
    ".test.tsx",
    ".spec.js",
    ".spec.ts",
    ".spec.jsx",
    ".spec.tsx",
)


def review_exclusion_reason(path: str) -> str | None:
    """Return an exclusion reason for test or GitHub CI files, or None for plugin runtime files."""
    parts = [part.casefold() for part in PurePosixPath(str(path or "")).parts]
    if not parts:
        return None
    if parts[0] == ".github":
        return "github_ci"
    if any(part in _EXCLUDED_TEST_DIRS for part in parts[:-1]):
        return "test_file"
    filename = parts[-1]
    if filename == "conftest.py":
        return "test_file"
    if filename.startswith("test_") and filename.endswith(".py"):
        return "test_file"
    if filename.endswith(_EXCLUDED_TEST_SUFFIXES):
        return "test_file"
    return None


def is_excluded_review_path(path: str) -> bool:
    return review_exclusion_reason(path) is not None


def validate_release_version(
    release_tag: str,
    *,
    package_version: str,
    normalized_package_version: str,
) -> None:
    tag = str(release_tag or "").strip()
    if not tag:
        return
    try:
        normalized_tag = normalize_version(tag)
    except PrecheckError as exc:
        raise PrecheckError(
            "release_version_mismatch",
            f"GitHub Release 标签（{tag}）不是有效版本号，无法与插件包 metadata.yaml 版本（{package_version}）匹配",
        ) from exc
    if normalized_tag != normalized_package_version:
        raise PrecheckError(
            "release_version_mismatch",
            f"GitHub Release 版本（{tag}）与插件包 metadata.yaml 版本（{package_version}）不一致",
        )


class PrecheckError(ValueError):
    def __init__(self, code: str, message: str, *, path: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.path = path


@dataclass(frozen=True, slots=True)
class ArchiveMember:
    path: str
    source_name: str
    language: str
    mime_type: str
    sha256: str
    size_bytes: int
    line_count: int | None
    is_text: bool

    def as_manifest(self, *, content_key: str | None = None) -> dict[str, Any]:
        return {
            "path": self.path,
            "language": self.language,
            "mime_type": self.mime_type,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "line_count": self.line_count,
            "is_text": self.is_text,
            "content_key": content_key,
            "flags": {},
        }


@dataclass(frozen=True, slots=True)
class PrecheckResult:
    metadata: dict[str, Any]
    version: str
    normalized_version: str
    tree_sha256: str
    members: tuple[ArchiveMember, ...]
    warnings: tuple[str, ...] = ()


def artifact_release_tag(artifact: Mapping[str, Any]) -> str:
    release = (artifact.get("submitted_by_snapshot") or {}).get("github_release")
    return str(release.get("tag_name") or "").strip() if isinstance(release, Mapping) else ""


class ArchivePrechecker:
    def __init__(self, settings: ArtifactSettings) -> None:
        self.settings = settings

    def inspect(
        self,
        archive_path: Path,
        *,
        expected_repo: str,
        expected_release_tag: str = "",
    ) -> PrecheckResult:
        try:
            archive = zipfile.ZipFile(archive_path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise PrecheckError("invalid_zip", "插件包不是可读取的 ZIP 文件") from exc

        with archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            if len(files) > self.settings.max_files:
                raise PrecheckError("too_many_files", "插件包文件数量超过限制")
            if not files:
                raise PrecheckError("empty_archive", "插件包为空")

            normalized = [(item, _normalize_member_path(item.filename)) for item in files]
            prefix = _common_wrapper_prefix([path for _, path in normalized])
            seen: set[str] = set()
            seen_casefold: set[str] = set()
            total_unpacked = 0
            members: list[ArchiveMember] = []
            content_by_path: dict[str, bytes] = {}

            for info, raw_path in normalized:
                path = _strip_prefix(raw_path, prefix)
                if not path:
                    raise PrecheckError("invalid_path", "插件包包含空文件路径")
                _validate_depth(path, self.settings.max_path_depth)
                folded = path.casefold()
                if path in seen or folded in seen_casefold:
                    raise PrecheckError(
                        "duplicate_path", "插件包包含重复或大小写冲突路径", path=path
                    )
                seen.add(path)
                seen_casefold.add(folded)
                if info.flag_bits & 0x1:
                    raise PrecheckError("encrypted_entry", "插件包不能包含加密文件", path=path)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise PrecheckError("symlink_not_allowed", "插件包不能包含符号链接", path=path)
                if info.file_size > self.settings.max_file_bytes:
                    raise PrecheckError("file_too_large", "插件包中的单个文件超过限制", path=path)
                total_unpacked += info.file_size
                if total_unpacked > self.settings.max_unpacked_bytes:
                    raise PrecheckError("archive_unpacked_too_large", "插件包解压后大小超过限制")
                ratio = info.file_size / max(info.compress_size, 1)
                if ratio > self.settings.max_compression_ratio:
                    raise PrecheckError("zip_bomb_suspected", "插件包压缩比异常", path=path)

                suffix = PurePosixPath(path).suffix.lower()
                if suffix in NATIVE_SUFFIXES:
                    raise PrecheckError(
                        "native_binary_not_supported",
                        "P1 不接受原生可执行制品",
                        path=path,
                    )
                try:
                    content = archive.read(info)
                except (RuntimeError, zipfile.BadZipFile, OSError) as exc:
                    raise PrecheckError("zip_read_failed", "插件包文件读取失败", path=path) from exc
                if len(content) != info.file_size:
                    raise PrecheckError("zip_size_mismatch", "插件包文件大小校验失败", path=path)
                if content.startswith(b"version https://git-lfs.github.com/spec/v1"):
                    raise PrecheckError(
                        "git_lfs_not_supported", "P1 不支持 Git LFS 指针", path=path
                    )
                if path == ".gitmodules":
                    raise PrecheckError("submodule_not_supported", "P1 不支持 Git submodule")

                is_text, line_count = _text_details(path, content)
                if is_text:
                    content_by_path[path] = content
                members.append(
                    ArchiveMember(
                        path=path,
                        source_name=info.filename,
                        language=LANGUAGE_BY_SUFFIX.get(suffix, "text" if is_text else ""),
                        mime_type=mimetypes.guess_type(path)[0]
                        or ("text/plain" if is_text else "application/octet-stream"),
                        sha256=hashlib.sha256(content).hexdigest(),
                        size_bytes=len(content),
                        line_count=line_count,
                        is_text=is_text,
                    )
                )

            metadata_paths = [path for path in ("metadata.yaml", "metadata.yml") if path in seen]
            if not metadata_paths:
                raise PrecheckError("metadata_missing", "插件包根目录缺少 metadata.yaml/yml")
            if len(metadata_paths) > 1:
                raise PrecheckError(
                    "metadata_ambiguous", "插件包同时包含 metadata.yaml 和 metadata.yml"
                )
            if "main.py" not in seen:
                raise PrecheckError("entrypoint_missing", "插件包根目录缺少 main.py")
            metadata = parse_plugin_metadata_bytes(content_by_path.get(metadata_paths[0], b""))
            version, normalized_version = _validate_metadata(metadata, expected_repo=expected_repo)
            validate_release_version(
                expected_release_tag,
                package_version=version,
                normalized_package_version=normalized_version,
            )
            metadata_warnings = tuple(plugin_metadata_warnings(metadata))
            tree_sha256 = _tree_digest(members)
            return PrecheckResult(
                metadata=metadata,
                version=version,
                normalized_version=normalized_version,
                tree_sha256=tree_sha256,
                members=tuple(sorted(members, key=lambda item: item.path)),
                warnings=metadata_warnings,
            )


def read_package_version(archive_path: Path, *, expected_repo: str) -> str:
    """Read only the bounded root metadata entry before associating a ZIP with a review."""
    try:
        with zipfile.ZipFile(archive_path) as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            paths = [_normalize_member_path(item.filename) for item in files]
            prefix = _common_wrapper_prefix(paths)
            entries = [
                item
                for item, path in zip(files, paths, strict=True)
                if _strip_prefix(path, prefix) in {"metadata.yaml", "metadata.yml"}
            ]
            if not entries:
                raise PrecheckError("metadata_missing", "插件包根目录缺少 metadata.yaml/yml")
            if len(entries) != 1:
                raise PrecheckError("metadata_ambiguous", "插件包根目录包含多个元数据文件")
            if entries[0].file_size > MAX_METADATA_BYTES:
                raise PrecheckError("metadata_too_large", "metadata.yaml 超过大小限制")
            with archive.open(entries[0]) as stream:
                metadata = parse_plugin_metadata_bytes(stream.read(MAX_METADATA_BYTES + 1))
    except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
        raise PrecheckError("invalid_zip", "插件包不是可读取的 ZIP 文件") from exc
    version, _ = _validate_metadata(metadata, expected_repo=expected_repo)
    return version


def read_member(archive_path: Path, source_name: str) -> bytes:
    with zipfile.ZipFile(archive_path) as archive:
        return archive.read(source_name)


def normalize_version(value: str) -> str:
    raw = str(value or "").strip()
    candidate = raw[1:] if raw[:1].lower() == "v" else raw
    try:
        return str(Version(candidate))
    except InvalidVersion as exc:
        raise PrecheckError("version_invalid", "metadata 版本号无法解析") from exc


def normalize_github_repo(value: str) -> str:
    parsed = urlparse(str(value or "").strip())
    if parsed.scheme != "https" or parsed.hostname not in GITHUB_HOSTS:
        raise PrecheckError("repo_invalid", "metadata repo 必须是公开 GitHub HTTPS 地址")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2:
        raise PrecheckError("repo_invalid", "metadata repo 必须指向 GitHub 仓库根地址")
    owner, repo = parts
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if any(
        part in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in (owner, repo)
    ):
        raise PrecheckError("repo_invalid", "metadata repo 地址不合规")
    return f"https://github.com/{owner.lower()}/{repo.lower()}"


def resolved_github_repo_url(value: str | None) -> str | None:
    """Normalize a resolved identity without stripping anything from its owner/repo path."""
    if not isinstance(value, str) or not value.startswith("https://github.com/"):
        return None
    try:
        canonical = normalize_github_repo(value)
    except ValueError:
        return None
    return canonical if value.lower() == canonical else None


def normalize_supported_git_repo(value: str) -> str:
    from ..git_sources.models import GitSourceError, parse_repository_ref

    try:
        return parse_repository_ref(value).normalized_repo
    except GitSourceError as exc:
        raise PrecheckError(
            "repo_invalid",
            "metadata repo 必须是受支持平台的公开 HTTPS 仓库地址",
        ) from exc


def github_repo_name(value: str) -> str:
    return normalize_supported_git_repo(value).rsplit("/", 1)[-1]


def _normalize_member_path(value: str) -> str:
    if not value or "\x00" in value or "\\" in value:
        raise PrecheckError("path_traversal", "插件包包含非法路径")
    normalized = unicodedata.normalize("NFC", value)
    path = PurePosixPath(normalized)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise PrecheckError("path_traversal", "插件包包含路径穿越")
    if path.parts and re.match(r"^[A-Za-z]:", path.parts[0]):
        raise PrecheckError("path_traversal", "插件包包含绝对路径")
    return path.as_posix()


def _common_wrapper_prefix(paths: list[str]) -> str:
    if any(path in {"metadata.yaml", "metadata.yml", "main.py"} for path in paths):
        return ""
    split_paths = [PurePosixPath(path).parts for path in paths]
    if all(len(parts) >= 2 for parts in split_paths):
        roots = {parts[0] for parts in split_paths}
        if len(roots) == 1:
            return next(iter(roots))
    return ""


def _strip_prefix(path: str, prefix: str) -> str:
    if not prefix:
        return path
    marker = f"{prefix}/"
    return path[len(marker) :] if path.startswith(marker) else path


def _validate_depth(path: str, maximum: int) -> None:
    if len(PurePosixPath(path).parts) > maximum:
        raise PrecheckError("path_too_deep", "插件包目录层级超过限制", path=path)


def _text_details(path: str, content: bytes) -> tuple[bool, int | None]:
    suffix = PurePosixPath(path).suffix.lower()
    if b"\x00" in content or (suffix not in TEXT_SUFFIXES and not path.startswith("README")):
        return False, None
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return False, None
    return True, len(text.splitlines())


def parse_plugin_metadata_bytes(content: bytes) -> dict[str, Any]:
    if len(content) > MAX_METADATA_BYTES:
        raise PrecheckError("metadata_too_large", "metadata.yaml 超过大小限制")
    try:
        text = content.decode("utf-8")
        if any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(text)):
            raise PrecheckError("metadata_alias_not_allowed", "metadata.yaml 不能使用 YAML alias")
        payload = yaml.load(text, Loader=_UniqueKeyLoader)
    except PrecheckError:
        raise
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise PrecheckError("metadata_invalid", "metadata.yaml 无法安全解析") from exc
    if not isinstance(payload, dict):
        raise PrecheckError("metadata_invalid", "metadata.yaml 顶层必须是对象")
    metadata = {str(key): value for key, value in payload.items()}
    # Match AstrBot: an explicitly empty desc must not be replaced by its legacy alias.
    if "desc" not in metadata and "description" in metadata:
        metadata["desc"] = metadata["description"]
    return metadata


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, (str, int, float, bool, type(None))):
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "metadata key must be a scalar",
                    key_node.start_mark,
                )
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"duplicate key: {key}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _validate_metadata(metadata: dict[str, Any], *, expected_repo: str) -> tuple[str, str]:
    required = ("name", "desc", "version", "author", "repo")
    missing = [
        key
        for key in required
        if not isinstance(metadata.get(key), str) or not metadata[key].strip()
    ]
    if missing:
        raise PrecheckError(
            "metadata_required_field_missing",
            "metadata 缺少必填字段：" + ", ".join(missing),
        )
    name = str(metadata["name"]).strip()
    if not PLUGIN_NAME_PATTERN.fullmatch(name):
        raise PrecheckError("plugin_name_invalid", "插件名必须使用 astrbot_plugin_ 小写命名")
    author = str(metadata["author"]).strip()
    if "/" in author or any(ord(ch) < 32 or ord(ch) == 127 for ch in author):
        raise PrecheckError("plugin_author_invalid", "metadata author 不能包含斜杠或控制字符")
    actual_repo = normalize_supported_git_repo(str(metadata["repo"]))
    if actual_repo != normalize_supported_git_repo(expected_repo):
        raise PrecheckError("metadata_repo_mismatch", "metadata repo 与登记仓库不一致")
    version = str(metadata["version"]).strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]+", version):
        raise PrecheckError("version_path_unsafe", "metadata 版本号不能安全用于 CDN 路径")
    return version, normalize_version(version)


VIEW_TARGETS = frozenset(
    {"chat_message", "chat_workbench", "chat_workbench_with_launcher", "plugin_page"}
)
VIEW_SPEC_FIELDS = frozenset({"name", "target", "title", "description", "version", "actions"})
VIEW_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


def plugin_metadata_warnings(metadata: dict[str, Any]) -> list[str]:
    """Collect metadata issues that AstrBot 4.30 rejects at load time."""
    return _plugin_category_warnings(metadata) + _plugin_view_warnings(metadata)


def _plugin_category_warnings(metadata: dict[str, Any]) -> list[str]:
    if "category" not in metadata:
        return []
    value = metadata.get("category")
    if not isinstance(value, str):
        return [f"metadata category 必须是官方分类 ID 字符串，收到 {type(value).__name__}"]
    if resolve_plugin_category(value) is None:
        return [f"metadata category {value!r} 不是 AstrBot 官方分类 ID，市场与客户端都会忽略该值"]
    return []


def _plugin_view_warnings(metadata: dict[str, Any]) -> list[str]:
    """Collect AstrBot 4.30 ViewSpec violations; these never block the package."""
    key = "views" if "views" in metadata else "pages" if "pages" in metadata else ""
    if not key:
        return []
    declarations = metadata.get(key)
    if not isinstance(declarations, list):
        return [f"metadata {key} 必须是列表，AstrBot 4.30 会拒绝加载该插件"]

    warnings: list[str] = []
    names: list[str] = []
    for index, declaration in enumerate(declarations):
        label = f"{key}[{index}]"
        if not isinstance(declaration, dict):
            warnings.append(f"{label} 必须是对象，AstrBot 4.30 会拒绝加载该插件")
            continue
        unknown = sorted(str(field) for field in set(declaration) - VIEW_SPEC_FIELDS)
        if unknown:
            warnings.append(f"{label} 包含 AstrBot 4.30 不接受的字段：{', '.join(unknown)}")
        name = declaration.get("name")
        if isinstance(name, str) and VIEW_NAME_PATTERN.fullmatch(name):
            names.append(name)
        else:
            warnings.append(f"{label}.name 必须匹配 ^[a-zA-Z0-9_-]+$")
        target = declaration.get("target", "plugin_page")
        if not isinstance(target, str) or target not in VIEW_TARGETS:
            warnings.append(f"{label}.target 只能是 {', '.join(sorted(VIEW_TARGETS))}")
        title = declaration.get("title", "")
        if not isinstance(title, str) or len(title) > 200:
            warnings.append(f"{label}.title 必须是不超过 200 字符的字符串")
        description = declaration.get("description", "")
        if not isinstance(description, str) or len(description) > 500:
            warnings.append(f"{label}.description 必须是不超过 500 字符的字符串")
        version = declaration.get("version", 1)
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            warnings.append(f"{label}.version 必须是大于等于 1 的整数")
        actions = declaration.get("actions", [])
        if not isinstance(actions, list) or any(not isinstance(action, str) for action in actions):
            warnings.append(f"{label}.actions 必须是字符串列表")
        elif target == "plugin_page" and actions:
            warnings.append(f"{label} 的 target 为 plugin_page 时不能声明 actions")

    duplicated = sorted(name for name, count in Counter(names).items() if count > 1)
    if duplicated:
        warnings.append(f"{key} 的视图名重复：{', '.join(duplicated)}")
    return warnings


def _tree_digest(members: list[ArchiveMember]) -> str:
    digest = hashlib.sha256()
    for member in sorted(members, key=lambda item: item.path):
        digest.update(member.path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(member.sha256.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()
