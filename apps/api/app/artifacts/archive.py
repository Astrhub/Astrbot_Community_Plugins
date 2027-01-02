from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import re
import stat
import unicodedata
import zipfile
import zlib
from collections import Counter
from collections.abc import Mapping
from copy import copy
from dataclasses import asdict, dataclass
from datetime import date, datetime
from lzma import LZMAError
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from packaging.version import Version

from ..config import DEFAULT_ARTIFACT_MAX_FILE_BYTES, DEFAULT_ARTIFACT_MAX_FILES, ArtifactSettings
from ..plugin_name import PLUGIN_NAME_INVALID_MESSAGE, is_valid_plugin_name
from .policy import LEGACY_PLUGIN_CATEGORIES, PluginCategory

PRECHECK_RULESET_VERSION = "precheck-v3"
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
    snapshot = artifact.get("submitted_by_snapshot")
    release = snapshot.get("github_release") if isinstance(snapshot, Mapping) else None
    return str(release.get("tag_name") or "").strip() if isinstance(release, Mapping) else ""


@dataclass(frozen=True, slots=True)
class PrecheckIssue:
    code: str
    severity: Literal["error", "warning"]
    category: Literal["archive", "structure", "metadata"]
    message: str
    path: str = ""
    field: str = ""
    hint: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PrecheckStructureSummary:
    has_root_main_py: bool
    metadata_file: str | None
    detected_wrapper_dir: str | None
    file_count: int
    unpacked_bytes: int
    redundant_entries: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "redundant_entries": list(self.redundant_entries)}


@dataclass(frozen=True, slots=True)
class PrecheckReport:
    valid: bool
    issues: tuple[PrecheckIssue, ...]
    structure: PrecheckStructureSummary
    metadata: dict[str, Any] | None
    metadata_raw_text: str | None
    result: PrecheckResult | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "issues": [issue.to_dict() for issue in self.issues],
            "structure": self.structure.to_dict(),
            "metadata": self.metadata,
            "metadata_raw_text": self.metadata_raw_text,
        }


MAX_PRECHECK_ISSUES = 200
METADATA_FILES = ("metadata.yaml", "metadata.yml")
ZIP_ERRORS = (
    zipfile.BadZipFile,
    OSError,
    RuntimeError,
    EOFError,
    zlib.error,
    LZMAError,
    ValueError,
)


SUPPORTED_COMPRESSION = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}


class _EntryList(list[zipfile.ZipInfo]):
    def __init__(self, max_files: int) -> None:
        super().__init__()
        self.limit = max(max_files * 2, max_files + 256)

    def append(self, item: zipfile.ZipInfo) -> None:
        if len(self) >= self.limit:
            raise PrecheckError("too_many_files", "插件包条目数量超过限制")
        super().append(item)


class _BoundedZipFile(zipfile.ZipFile):
    def __init__(self, path: Path, max_files: int) -> None:
        self.max_files = max_files
        super().__init__(path)

    def _RealGetContents(self) -> None:
        # ZipFile populates filelist before infolist() can enforce an entry limit.
        self.filelist = _EntryList(self.max_files)
        real_get_contents = getattr(super(), "_RealGetContents", None)
        if not callable(real_get_contents):
            raise RuntimeError("ZipFile implementation does not provide _RealGetContents")
        real_get_contents()


@dataclass
class _ReadBudget:
    max_bytes: int | None = None
    max_ratio: int | None = None
    total: int = 0

    def read(
        self, archive: zipfile.ZipFile, info: zipfile.ZipInfo, path: str, max_bytes: int
    ) -> bytes:
        if info.compress_type not in SUPPORTED_COMPRESSION:
            raise PrecheckError(
                "unsupported_compression", "插件包使用了不支持的压缩算法", path=path
            )
        # ZipExtFile truncates at file_size, so read past the declared size without mutating it.
        probe = copy(info)
        probe.file_size = max_bytes + 1
        # Verify CRC after accounting for the final chunk, including corrupt entries.
        setattr(probe, "CRC", None)
        content = bytearray()
        limit = max_bytes
        if self.max_bytes is not None:
            limit = min(limit, self.max_bytes - self.total)
        if path in METADATA_FILES:
            limit = min(limit, MAX_METADATA_BYTES)
        compressed = max(info.compress_size, 1)
        if self.max_ratio is not None:
            limit = min(limit, self.max_ratio * compressed)
        with archive.open(probe, "r") as stream:
            while chunk := stream.read(min(64 * 1024, limit + 1 - len(content))):
                entry_read = len(content) + len(chunk)
                self.total += len(chunk)
                if self.max_bytes is not None and self.total > self.max_bytes:
                    raise PrecheckError(
                        "archive_unpacked_too_large", "插件包解压后大小超过限制", path=path
                    )
                if path in METADATA_FILES and entry_read > MAX_METADATA_BYTES:
                    raise PrecheckError(
                        "metadata_too_large", "metadata.yaml 超过大小限制", path=path
                    )
                if entry_read > max_bytes:
                    raise PrecheckError("file_too_large", "插件包中的单个文件超过限制", path=path)
                if self.max_ratio is not None and entry_read / compressed > self.max_ratio:
                    raise PrecheckError("zip_bomb_suspected", "插件包压缩比异常", path=path)
                content.extend(chunk)
        if len(content) != info.file_size:
            raise PrecheckError("zip_size_mismatch", "插件包文件大小校验失败", path=path)
        if zlib.crc32(content) != info.CRC:
            raise PrecheckError("zip_read_failed", "插件包文件校验失败", path=path)
        return bytes(content)


class ArchivePrechecker:
    def __init__(self, settings: ArtifactSettings) -> None:
        self.settings = settings

    def inspect(
        self,
        archive_path: Path,
        *,
        expected_repo: str = "",
        expected_release_tag: str = "",
        strict_root: bool = False,
        hosting_mode: Literal["git", "zip"] = "git",
        expected_name: str = "",
        expected_author: str = "",
        max_plugin_tags: int | None = None,
    ) -> PrecheckResult:
        report = self.inspect_report(
            archive_path,
            expected_repo=expected_repo,
            expected_release_tag=expected_release_tag,
            strict_root=strict_root,
            hosting_mode=hosting_mode,
            expected_name=expected_name,
            expected_author=expected_author,
            max_plugin_tags=max_plugin_tags,
        )
        if report.result is None:
            first = next(issue for issue in report.issues if issue.severity == "error")
            raise PrecheckError(first.code, first.message, path=first.path)
        return report.result

    def inspect_report(
        self,
        archive_path: Path,
        *,
        expected_repo: str = "",
        expected_release_tag: str = "",
        strict_root: bool = False,
        hosting_mode: Literal["git", "zip"] = "git",
        max_plugin_tags: int | None = None,
        expected_author: str = "",
        expected_name: str = "",
    ) -> PrecheckReport:
        scan = _ArchiveScan(self.settings, strict_root)
        try:
            archive = _BoundedZipFile(archive_path, self.settings.max_files)
        except PrecheckError as exc:
            return scan.failed(exc.code, str(exc))
        except ZIP_ERRORS:
            return scan.failed("invalid_zip", "插件包不是可读取的 ZIP 文件")

        with archive:
            entries = archive.infolist()
            files = [item for item in entries if not item.filename.endswith("/")]
            scan.file_count = len(files)
            if not files:
                return scan.failed("empty_archive", "插件包为空")
            if len(files) > self.settings.max_files:
                return scan.failed("too_many_files", "插件包文件数量超过限制")
            if sum(item.file_size for item in files) > self.settings.max_unpacked_bytes:
                return scan.failed("archive_unpacked_too_large", "插件包解压后大小超过限制")
            scan.read_entries(archive, entries)

        structure = scan.check_structure()
        issues = scan.issues
        metadata = None
        raw_text = None
        result = None
        path = structure.metadata_file
        if path and scan.sizes[path] > MAX_METADATA_BYTES:
            issues.append(
                PrecheckIssue(
                    "metadata_too_large", "error", "metadata", "metadata.yaml 超过大小限制", path
                )
            )
        elif path and path in scan.metadata_bytes:
            try:
                raw_text = _decode_metadata(scan.metadata_bytes[path])
                metadata = _parse_metadata(raw_text)
            except PrecheckError as exc:
                issues.append(PrecheckIssue(exc.code, "error", "metadata", str(exc), path))
        if metadata is not None:
            version, normalized = _validate_metadata(
                metadata,
                issues,
                path=path or "",
                hosting_mode=hosting_mode,
                expected_repo=expected_repo,
                expected_author=expected_author,
                expected_name=expected_name,
                expected_release_tag=expected_release_tag,
                max_plugin_tags=max_plugin_tags,
            )
            if not any(issue.severity == "error" for issue in issues):
                result = PrecheckResult(
                    metadata=metadata,
                    version=version,
                    normalized_version=normalized,
                    tree_sha256=_tree_digest(scan.members),
                    members=tuple(sorted(scan.members, key=lambda member: member.path)),
                    warnings=tuple(i.message for i in issues if i.category == "metadata"),
                )
        return PrecheckReport(
            result is not None,
            tuple(issues[:MAX_PRECHECK_ISSUES]),
            structure,
            metadata,
            raw_text,
            result,
        )


class _ArchiveScan:
    def __init__(self, settings: ArtifactSettings, strict_root: bool) -> None:
        self.settings = settings
        self.strict_root = strict_root
        self.file_count = 0
        self.budget = _ReadBudget(settings.max_unpacked_bytes, settings.max_compression_ratio)
        self.seen_files: set[str] = set()
        self.seen_dirs: set[str] = set()
        self.explicit_dirs: set[str] = set()
        self.issues: list[PrecheckIssue] = []
        self.members: list[ArchiveMember] = []
        self.metadata_bytes: dict[str, bytes] = {}
        self.sizes: dict[str, int] = {}
        self.redundant: dict[str, None] = {}

    def failed(self, code: str, message: str) -> PrecheckReport:
        issue = PrecheckIssue(code, "error", "archive", message)
        summary = PrecheckStructureSummary(
            False, None, None, self.file_count, self.budget.total, ()
        )
        return PrecheckReport(False, (issue,), summary, None, None, None)

    def error(self, code: str, message: str, path: str) -> None:
        if len(self.issues) < MAX_PRECHECK_ISSUES:
            self.issues.append(PrecheckIssue(code, "error", "archive", message, path))

    def read_entries(self, archive: zipfile.ZipFile, entries: list[zipfile.ZipInfo]) -> None:
        normalized = []
        for info in entries:
            try:
                path = _normalize_member_path(info.orig_filename)
            except PrecheckError as exc:
                self.error(exc.code, str(exc), info.orig_filename.replace("\x00", "\\0"))
                continue
            normalized.append((info, path))
        prefix = ""
        if not self.strict_root:
            prefix = _common_wrapper_prefix([p for info, p in normalized if not info.is_dir()])
        for info, raw_path in normalized:
            if prefix and info.is_dir() and raw_path.rstrip("/") == prefix:
                continue
            path = _strip_prefix(raw_path, prefix)
            if len(self.redundant) < 20:
                redundant = _redundant_entry(path, info.is_dir())
                if redundant:
                    self.redundant[redundant] = None
            if not info.is_dir():
                self.sizes.setdefault(path, info.file_size)
            if not self.check_entry(info, path) or info.is_dir():
                continue
            if path in METADATA_FILES and info.file_size > MAX_METADATA_BYTES:
                continue
            try:
                content = self.budget.read(archive, info, path, self.settings.max_file_bytes)
            except PrecheckError as exc:
                if exc.code == "metadata_too_large":
                    self.issues.append(PrecheckIssue(exc.code, "error", "metadata", str(exc), path))
                else:
                    self.error(exc.code, str(exc), path)
                if exc.code == "archive_unpacked_too_large":
                    break
                continue
            except ZIP_ERRORS:
                self.error("zip_read_failed", "插件包文件读取失败", path)
                continue
            if path in METADATA_FILES:
                self.metadata_bytes[path] = content
            if content.startswith(b"version https://git-lfs.github.com/spec/v1"):
                self.error("git_lfs_not_supported", "P1 不支持 Git LFS 指针", path)
                continue
            is_text, line_count = _text_details(path, content)
            suffix = PurePosixPath(path).suffix.lower()
            self.members.append(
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

    def check_entry(self, info: zipfile.ZipInfo, path: str) -> bool:
        before = len(self.issues)
        member = PurePosixPath(path)
        if len(member.parts) > self.settings.max_path_depth:
            self.error("path_too_deep", "插件包目录层级超过限制", path)
            return False
        folded = path.casefold()
        parents = {parent.as_posix().casefold() for parent in member.parents if parent.parts}
        same_kind = self.explicit_dirs if info.is_dir() else self.seen_files
        other_kind = self.seen_files if info.is_dir() else self.seen_dirs
        if folded in same_kind:
            self.error("duplicate_path", "插件包包含重复或大小写冲突路径", path)
        elif parents & self.seen_files or folded in other_kind:
            self.error("duplicate_path", "插件包包含文件与目录同名路径冲突", path)
        self.seen_dirs.update(parents)
        if info.is_dir():
            self.explicit_dirs.add(folded)
            self.seen_dirs.add(folded)
        else:
            self.seen_files.add(folded)
        if info.compress_type not in SUPPORTED_COMPRESSION:
            self.error("unsupported_compression", "插件包使用了不支持的压缩算法", path)
        if info.flag_bits & 1:
            self.error("encrypted_entry", "插件包不能包含加密文件", path)
        if stat.S_ISLNK(info.external_attr >> 16):
            self.error("symlink_not_allowed", "插件包不能包含符号链接", path)
        if info.file_size > self.settings.max_file_bytes:
            self.error("file_too_large", "插件包中的单个文件超过限制", path)
        if info.file_size / max(info.compress_size, 1) > self.settings.max_compression_ratio:
            self.error("zip_bomb_suspected", "插件包压缩比异常", path)
        if not info.is_dir() and member.suffix.lower() in NATIVE_SUFFIXES:
            self.error("native_binary_not_supported", "P1 不接受原生可执行制品", path)
        if member.name == ".gitmodules":
            self.error("submodule_not_supported", "P1 不支持 Git submodule", path)
        return before < MAX_PRECHECK_ISSUES and len(self.issues) == before

    def check_structure(self) -> PrecheckStructureSummary:
        paths = self.sizes
        metadata_paths = [path for path in METADATA_FILES if path in paths]
        metadata_file = metadata_paths[0] if len(metadata_paths) == 1 else None
        if not metadata_paths:
            self.issues.append(
                PrecheckIssue(
                    "metadata_missing", "error", "structure", "插件包根目录缺少 metadata.yaml/yml"
                )
            )
        elif not metadata_file:
            self.issues.append(
                PrecheckIssue(
                    "metadata_ambiguous",
                    "error",
                    "structure",
                    "插件包同时包含 metadata.yaml 和 metadata.yml",
                )
            )
        if "main.py" not in paths:
            self.issues.append(
                PrecheckIssue(
                    "entrypoint_missing",
                    "error",
                    "structure",
                    "插件包根目录缺少 main.py",
                    "main.py",
                )
            )
        elif not paths["main.py"]:
            self.issues.append(
                PrecheckIssue(
                    "entrypoint_empty",
                    "error",
                    "structure",
                    "插件包根目录的 main.py 不能为空",
                    "main.py",
                )
            )
        wrapper = None
        if self.strict_root and ("main.py" not in paths or not metadata_file):
            directory = _common_wrapper_prefix(
                [
                    p
                    for p in paths
                    if not p.startswith("__MACOSX/") and PurePosixPath(p).name != ".DS_Store"
                ]
            )
            if directory and any(f"{directory}/{p}" in paths for p in ("main.py", *METADATA_FILES)):
                wrapper = directory
                self.issues.append(
                    PrecheckIssue(
                        "archive_wrapper_dir_detected",
                        "error",
                        "structure",
                        f"检测到插件内容多套了一层目录 {directory}/",
                        f"{directory}/",
                        hint=f"请进入 {directory}/ 目录内部重新打包后上传",
                    )
                )
        if self.redundant:
            self.issues.append(
                PrecheckIssue(
                    "redundant_archive_entry",
                    "warning",
                    "structure",
                    "插件包包含冗余文件或目录",
                    next(iter(self.redundant)),
                    hint="请清理系统文件、Python 缓存和 Git 目录后重新打包",
                )
            )
        return PrecheckStructureSummary(
            "main.py" in paths,
            metadata_file,
            wrapper,
            self.file_count,
            self.budget.total,
            tuple(self.redundant),
        )


def _redundant_entry(path: str, is_dir: bool) -> str:
    parts = PurePosixPath(path).parts
    for index, part in enumerate(parts if is_dir else parts[:-1]):
        if part in {"__MACOSX", "__pycache__", ".git"}:
            return "/".join(parts[: index + 1]) + "/"
    return path if parts[-1] == ".DS_Store" else ""


def read_package_version(
    archive_path: Path,
    *,
    expected_repo: str = "",
    strict_root: bool = False,
    hosting_mode: Literal["git", "zip"] = "git",
    max_files: int = DEFAULT_ARTIFACT_MAX_FILES,
) -> str:
    """Read only the bounded root metadata entry before associating a ZIP with a review."""
    try:
        with _BoundedZipFile(archive_path, max_files) as archive:
            files = [item for item in archive.infolist() if not item.filename.endswith("/")]
            paths = [_normalize_member_path(item.orig_filename) for item in files]
            prefix = "" if strict_root else _common_wrapper_prefix(paths)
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
            content = _ReadBudget().read(archive, entries[0], "metadata.yaml", MAX_METADATA_BYTES)
            metadata = parse_plugin_metadata_bytes(content)
    except PrecheckError:
        raise
    except ZIP_ERRORS as exc:
        raise PrecheckError("invalid_zip", "插件包不是可读取的 ZIP 文件") from exc
    issues: list[PrecheckIssue] = []
    version, _ = _validate_metadata(
        metadata,
        issues,
        path=entries[0].filename,
        expected_repo=expected_repo,
        hosting_mode=hosting_mode,
    )
    for issue in issues:
        if issue.severity == "error":
            raise PrecheckError(issue.code, issue.message, path=issue.path)
    return version


def read_member(
    archive_path: Path,
    source_name: str,
    *,
    max_bytes: int = DEFAULT_ARTIFACT_MAX_FILE_BYTES,
    max_files: int = DEFAULT_ARTIFACT_MAX_FILES,
) -> bytes:
    with _BoundedZipFile(archive_path, max_files) as archive:
        info = archive.getinfo(source_name)
        return _ReadBudget().read(archive, info, source_name, max_bytes)


def normalize_version(value: str) -> str:
    raw = str(value or "").strip()
    candidate = raw[1:] if raw[:1].lower() == "v" else raw
    try:
        return str(Version(candidate))
    except ValueError as exc:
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
    except (GitSourceError, ValueError) as exc:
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
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise PrecheckError("path_traversal", "插件包包含路径穿越")
    if any(re.match(r"^[A-Za-z]:", part) for part in path.parts):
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
    return _parse_metadata(_decode_metadata(content))


def _decode_metadata(content: bytes) -> str:
    if len(content) > MAX_METADATA_BYTES:
        raise PrecheckError("metadata_too_large", "metadata.yaml 超过大小限制")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PrecheckError("metadata_invalid", "metadata.yaml 必须使用 UTF-8 编码") from exc


def _normalize_json_value(value: Any, depth: int = 0) -> Any:
    if depth > 32:
        raise ValueError("metadata nesting exceeds 32 levels")
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, list):
        return [_normalize_json_value(item, depth + 1) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(_normalize_json_value(key, depth + 1))
            if name in result:
                raise ValueError("duplicate normalized metadata key")
            result[name] = _normalize_json_value(item, depth + 1)
        return result
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite number")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError("unsupported metadata value")


def _yaml_location(mark: yaml.Mark | None) -> str:
    return f"（第 {mark.line + 1} 行，第 {mark.column + 1} 列）" if mark else ""


def _parse_metadata(text: str) -> dict[str, Any]:
    try:
        for event in yaml.parse(text):
            if isinstance(event, yaml.AliasEvent):
                raise PrecheckError(
                    "metadata_alias_not_allowed",
                    f"metadata.yaml 不能使用 YAML alias{_yaml_location(event.start_mark)}",
                )
        payload = _normalize_json_value(yaml.load(text, Loader=_UniqueKeyLoader))
        json.dumps(payload, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except PrecheckError:
        raise
    except yaml.YAMLError as exc:
        location = _yaml_location(getattr(exc, "problem_mark", None))
        problem = getattr(exc, "problem", "") or ""
        message = "无法安全解析"
        if problem.startswith("duplicate key:"):
            key = problem.removeprefix("duplicate key:").strip()
            message = f"包含重复字段 {key}"
        elif problem == "metadata key must be a scalar":
            message = "键名必须是标量"
        raise PrecheckError("metadata_invalid", f"metadata.yaml {message}{location}") from exc
    except (
        ValueError,
        TypeError,
        RecursionError,
        OverflowError,
        KeyError,
        IndexError,
        AttributeError,
    ) as exc:
        raise PrecheckError("metadata_invalid", "metadata.yaml 无法安全解析") from exc
    if not isinstance(payload, dict):
        raise PrecheckError("metadata_invalid", "metadata.yaml 顶层必须是对象")
    metadata: dict[str, Any] = payload
    # Match AstrBot: an explicitly empty desc must not be replaced by its legacy alias.
    if "desc" not in metadata and "description" in metadata:
        metadata["desc"] = metadata["description"]
    return metadata


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, (str, int, float, bool, date, type(None))):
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


def _valid_https_url(value: Any) -> bool:
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\x7f]", value):
        return False
    url = value.strip()
    if re.search(r"[\s\\]", url):
        return False
    try:
        parsed = urlparse(url)
        return parsed.scheme == "https" and bool(parsed.hostname) and parsed.port != 0
    except ValueError:
        return False


def _validate_metadata(
    metadata: dict[str, Any],
    issues: list[PrecheckIssue],
    *,
    path: str,
    hosting_mode: Literal["git", "zip"],
    expected_repo: str,
    expected_author: str = "",
    expected_name: str = "",
    expected_release_tag: str = "",
    max_plugin_tags: int | None = None,
) -> tuple[str, str]:
    def error(code: str, field: str, message: str) -> None:
        issues.append(PrecheckIssue(code, "error", "metadata", message, path, field))

    def required(field: str) -> str:
        value = metadata.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
        error("metadata_required_field_missing", field, f"metadata 缺少必填字段：{field}")
        return ""

    name = required("name")
    required("desc")
    version = required("version")
    author = required("author")
    if name and not is_valid_plugin_name(name):
        error("plugin_name_invalid", "name", PLUGIN_NAME_INVALID_MESSAGE)
    if author and re.search(r"[/\x00-\x1f\x7f]", metadata["author"]):
        error("plugin_author_invalid", "author", "metadata author 不能包含斜杠或控制字符")
    for field, actual, expected in (
        ("name", name, expected_name),
        ("author", author, expected_author),
    ):
        if expected.strip() and actual.lower() != expected.strip().lower():
            error("plugin_identity_mismatch", field, f"metadata {field} 与目标插件不一致")

    if hosting_mode == "git":
        repo = required("repo")
        if repo:
            try:
                actual_repo = normalize_supported_git_repo(repo)
                if expected_repo and actual_repo != normalize_supported_git_repo(expected_repo):
                    error("metadata_repo_mismatch", "repo", "metadata repo 与登记仓库不一致")
            except PrecheckError as exc:
                error(exc.code, "repo", str(exc))
    else:
        repo = metadata.get("repo")
        if repo not in (None, "") and not _valid_https_url(repo):
            issues.append(
                PrecheckIssue(
                    "metadata_repo_invalid_hint",
                    "warning",
                    "metadata",
                    "metadata repo 建议填写有效的 HTTPS 地址",
                    path,
                    "repo",
                    "纯 ZIP 托管不绑定或同步 Git 仓库，可留空",
                )
            )

    normalized = ""
    if version:
        path_safe = re.fullmatch(r"[A-Za-z0-9._-]+", version)
        if not path_safe:
            error("version_path_unsafe", "version", "metadata 版本号不能安全用于 CDN 路径")
        try:
            normalized = normalize_version(version)
            if expected_release_tag and path_safe:
                validate_release_version(
                    expected_release_tag,
                    package_version=version,
                    normalized_package_version=normalized,
                )
        except PrecheckError as exc:
            error(exc.code, "version", str(exc))

    for field in ("display_name", "short_desc", "astrbot_version"):
        if field in metadata and not isinstance(metadata[field], str):
            error("metadata_field_type_invalid", field, f"metadata {field} 必须是字符串")
    tags = metadata.get("tags")
    if "tags" in metadata:
        if (
            not isinstance(tags, list)
            or not tags
            or any(not isinstance(tag, str) or not tag.strip() for tag in tags)
        ):
            error("metadata_tags_invalid", "tags", "metadata tags 必须是非空字符串组成的列表")
        elif max_plugin_tags is not None and len(tags) > max_plugin_tags:
            issues.append(
                PrecheckIssue(
                    "metadata_tags_warning",
                    "warning",
                    "metadata",
                    f"插件标签超过建议上限 {max_plugin_tags} 个，不阻断发布",
                    path,
                    "tags",
                )
            )
    link = metadata.get("social_link")
    if "social_link" in metadata and not _valid_https_url(link):
        error(
            "metadata_social_link_invalid",
            "social_link",
            "metadata social_link 必须是有效的 HTTPS 地址",
        )
    issues.extend(_metadata_warning_issues(metadata, path))
    return version, normalized


VIEW_TARGETS = frozenset(
    {"chat_message", "chat_workbench", "chat_workbench_with_launcher", "plugin_page"}
)
VIEW_SPEC_FIELDS = frozenset({"name", "target", "title", "description", "version", "actions"})
VIEW_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


def plugin_metadata_warnings(metadata: dict[str, Any]) -> list[str]:
    """Collect metadata issues that AstrBot 4.30 rejects at load time."""
    return [issue.message for issue in _metadata_warning_issues(metadata, "")]


def _metadata_warning_issues(metadata: dict[str, Any], path: str) -> list[PrecheckIssue]:
    view_field = "views" if "views" in metadata else "pages"
    groups = (
        ("metadata_category_warning", "category", _plugin_category_warnings(metadata)),
        ("metadata_view_warning", view_field, _plugin_view_warnings(metadata)),
    )
    return [
        PrecheckIssue(code, "warning", "metadata", warning, path, field)
        for code, field, warnings in groups
        for warning in warnings
    ]


def _plugin_category_warnings(metadata: dict[str, Any]) -> list[str]:
    if "category" not in metadata:
        return []
    value = metadata.get("category")
    if not isinstance(value, str):
        return [f"metadata category 必须是官方分类 ID 字符串，收到 {type(value).__name__}"]
    if value in LEGACY_PLUGIN_CATEGORIES:
        official = LEGACY_PLUGIN_CATEGORIES[value].value
        return [f"metadata category {value!r} 是历史分类别名，建议改为官方分类 ID {official!r}"]
    if value not in set(PluginCategory):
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
        if len(warnings) >= MAX_PRECHECK_ISSUES:
            return warnings[:MAX_PRECHECK_ISSUES]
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
