from __future__ import annotations

import asyncio
from dataclasses import replace
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .archive import ArchivePrechecker, PrecheckError, PrecheckIssue, PrecheckReport


class ZipPrecheckFailure(PrecheckError):
    """Report a failed synchronous ZIP precheck with its complete diagnostics."""

    def __init__(self, report: PrecheckReport) -> None:
        issue = next(
            (item for item in report.issues if item.severity == "error"),
            report.issues[0] if report.issues else None,
        )
        super().__init__(
            issue.code if issue else "zip_precheck_failed",
            issue.message if issue else "插件包预检失败",
            path=issue.path if issue else "",
        )
        self.report = report

    def detail(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "issues": [issue.to_dict() for issue in self.report.issues],
            "structure": self.report.structure.to_dict(),
        }


def build_upload_precheck_options(
    target: Mapping[str, Any], *, source_type: str, max_plugin_tags: int | None
) -> dict[str, Any]:
    """Use the registered identity from either a plugin or a joined artifact row."""
    upload = source_type == "upload"
    zip_hosted = target.get("hosting_mode") == "zip" or (upload and target.get("source_repo") == "")
    repo = target.get("plugin_repo", target.get("repo", target.get("source_repo")))
    if not zip_hosted and not str(repo or "").strip():
        raise PrecheckError("metadata_repo_mismatch", "Git 插件缺少登记仓库")
    return {
        "hosting_mode": "zip" if zip_hosted else "git",
        "strict_root": upload,
        "expected_repo": "" if zip_hosted else str(repo),
        "expected_name": str(target.get("plugin_name") or target.get("name") or ""),
        "expected_author": str(target.get("plugin_author") or target.get("author") or "")
        if zip_hosted
        else "",
        "max_plugin_tags": max_plugin_tags,
    }


def validate_zip_author_length(author: Any) -> None:
    if len(str(author or "").strip()) > 120:
        raise PrecheckError("metadata_author_too_large", "metadata author 长度不能超过 120 个字符")


def _enforce_zip_author_limit(report: PrecheckReport) -> PrecheckReport:
    if report.result is None:
        return report
    try:
        validate_zip_author_length(report.result.metadata.get("author"))
    except PrecheckError:
        pass
    else:
        return report

    issue = PrecheckIssue(
        "metadata_author_too_large",
        "error",
        "metadata",
        "metadata author 长度不能超过 120 个字符",
        field="author",
    )
    return replace(report, valid=False, result=None, issues=(*report.issues, issue))


async def inspect_zip_upload(
    archive_path: Path,
    config: Any,
    *,
    plugin: Mapping[str, Any],
    max_plugin_tags: int | None = None,
    raise_on_invalid: bool = True,
) -> PrecheckReport:
    """Run the authoritative strict-root ZIP precheck before persistence."""
    report = await asyncio.to_thread(
        ArchivePrechecker(config).inspect_report,
        archive_path,
        **build_upload_precheck_options(
            plugin, source_type="upload", max_plugin_tags=max_plugin_tags
        ),
    )
    report = _enforce_zip_author_limit(report)
    if raise_on_invalid and not report.valid:
        raise ZipPrecheckFailure(report)
    return report


def zip_precheck_detail(exc: Mapping[str, Any] | ZipPrecheckFailure) -> dict[str, Any]:
    if isinstance(exc, ZipPrecheckFailure):
        return exc.detail()
    return dict(exc)
