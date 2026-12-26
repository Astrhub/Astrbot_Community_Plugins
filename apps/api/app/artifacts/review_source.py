"""Credential-free source targets and immutable submission evidence."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from ..git_sources.models import ResolvedGitArchiveSource, parse_repository_ref
from .archive import (
    PrecheckError,
    normalize_version,
    resolved_github_repo_url,
    validate_release_version,
)
from .github_source import (
    COMMIT_PATTERN,
    GithubSourceError,
    ResolvedGithubSource,
    is_formal_release,
    release_asset_pin,
    select_release_zip_asset,
)


@dataclass(frozen=True, slots=True)
class ReviewSource:
    repo: str
    kind: str
    ref: str
    commit_sha: str = ""
    asset_id: int = 0
    asset_name: str = ""
    asset_sha256: str = ""
    repo_external_id: str = ""

    def __post_init__(self) -> None:
        if parse_repository_ref(self.repo).provider == "github":
            canonical = resolved_github_repo_url(self.repo)
            if canonical is None:
                raise PrecheckError(
                    "github_repository_changed", "GitHub 源码目标不是有效仓库根地址"
                )
            object.__setattr__(self, "repo", canonical)
        if self.commit_sha and not COMMIT_PATTERN.fullmatch(self.commit_sha):
            raise PrecheckError("review_source_invalid", "源码目标的 commit SHA 无效")

    @property
    def is_observed(self) -> bool:
        return bool(self.commit_sha and self.ref and self.repo_external_id)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_git(cls, source: ResolvedGitArchiveSource) -> ReviewSource:
        return cls(
            source.repo_url,
            "default_branch",
            source.requested_ref,
            source.commit_sha,
            repo_external_id=source.repo_external_id,
        )

    @classmethod
    def from_github(cls, source: ResolvedGithubSource) -> ReviewSource:
        kind = "release_asset" if source.release_asset_name else "release_tag_archive"
        return cls(
            source.repo_url,
            kind if source.release_tag else source.ref_kind,
            source.requested_ref,
            source.commit_sha,
            source.release_asset_id,
            source.release_asset_name,
            source.asset_sha256,
            source.repo_external_id,
        )

    def github_source(self) -> ResolvedGithubSource:
        ref = parse_repository_ref(self.repo)
        if ref.provider != "github" or not COMMIT_PATTERN.fullmatch(self.commit_sha):
            raise GithubSourceError("github_commit_invalid", "GitHub 源码目标缺少有效提交")
        if self.kind == "release_asset" and self.asset_id <= 0:
            raise GithubSourceError("github_asset_invalid", "GitHub Release 附件缺少固定 ID")
        return ResolvedGithubSource(
            repo_url=ref.normalized_repo,
            owner=ref.owner,
            repo_name=ref.repo_name,
            requested_ref=self.ref,
            commit_sha=self.commit_sha,
            ref_kind=self.kind,
            release_tag=self.ref if self.kind.startswith("release_") else "",
            release_asset_name=self.asset_name,
            release_asset_id=self.asset_id,
            asset_sha256=self.asset_sha256,
            repo_external_id=self.repo_external_id,
        )


def github_version_target(
    branch: ReviewSource,
    release: Mapping[str, Any] | None,
    observed_version: str,
) -> ReviewSource:
    if not release or not is_formal_release(release):
        return branch
    tag = str(release["tag_name"]).strip()
    if observed_version:
        try:
            validate_release_version(
                tag,
                package_version=observed_version,
                normalized_package_version=normalize_version(observed_version),
            )
        except PrecheckError:
            return branch
    ref = parse_repository_ref(branch.repo)
    selected = select_release_zip_asset(release, owner=ref.owner, repo_name=ref.repo_name)
    if selected is None:
        return ReviewSource(
            branch.repo, "release_tag_archive", tag, repo_external_id=branch.repo_external_id
        )
    _, name = selected
    asset_id, digest = release_asset_pin(release, selected)
    return ReviewSource(
        branch.repo,
        "release_asset",
        tag,
        asset_id=asset_id,
        asset_name=name,
        asset_sha256=digest,
        repo_external_id=branch.repo_external_id,
    )


def artifact_review_snapshot(artifact: Mapping[str, Any]) -> dict[str, Any]:
    """Read submission evidence without borrowing the current listing's version or source."""
    recorded = (artifact.get("submitted_by_snapshot") or {}).get("review_snapshot")
    if recorded is not None:
        return {
            **recorded,
            "package_version": recorded.get("package_version") or artifact.get("version") or None,
        }
    return {
        "observed_version": None,
        "package_version": artifact.get("version") or None,
        "archive_sha256": artifact.get("archive_sha256"),
        "source_repo": artifact.get("source_repo"),
        "source_ref": artifact.get("source_ref"),
        "source_commit_sha": artifact.get("source_commit_sha"),
        "cdn_generation": None,
    }


def pinned_review_version(artifact: Mapping[str, Any]) -> str:
    """Return the confirmed review version, including pre-migration packages with immutable evidence."""
    snapshot = artifact_review_snapshot(artifact)
    digest = str(artifact.get("archive_sha256") or "")
    package = snapshot.get("package_version")
    if (
        not package
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or snapshot.get("archive_sha256") != digest
        or (
            artifact.get("source_type") in {"github", "git"}
            and not COMMIT_PATTERN.fullmatch(str(artifact.get("source_commit_sha") or ""))
        )
    ):
        raise PrecheckError("review_snapshot_incomplete", "缺少可核实的送审包版本或摘要")
    if any(
        snapshot.get(field) != artifact.get(field)
        for field in ("source_repo", "source_ref", "source_commit_sha")
    ):
        raise PrecheckError("review_source_conflict", "送审快照与 Artifact 源码不一致")
    target = snapshot.get("source_target")
    if target:
        source = ReviewSource(**target)
        if not matches_review_source(artifact, source):
            raise PrecheckError("review_source_conflict", "送审目标与 Artifact 源码不一致")
        if source.asset_sha256 and source.asset_sha256 != digest:
            raise PrecheckError("sha256_mismatch", "Release 附件摘要与 Artifact 不一致")
        release = (artifact.get("submitted_by_snapshot") or {}).get("github_release") or {}
        if source.kind.startswith("release_") and (
            release.get("tag_name") != source.ref
            or release.get("asset_id", 0) != source.asset_id
            or release.get("asset_name", "") != source.asset_name
            or release.get("asset_sha256", "") != source.asset_sha256
        ):
            raise PrecheckError("review_source_conflict", "Release 来源与 Artifact 不一致")
    version = normalize_version(package)
    if any(
        v and normalize_version(v) != version
        for v in (
            snapshot.get("observed_version"),
            snapshot.get("normalized_package_version"),
            artifact.get("version"),
            artifact.get("normalized_version"),
        )
    ):
        raise PrecheckError("review_version_mismatch", "送审版本与包内版本不一致")
    return version


def _is_tag_archive_source(artifact: Mapping[str, Any], target: ReviewSource) -> bool:
    return (
        artifact.get("source_type") == "github"
        and target.kind == "release_tag_archive"
        and not target.asset_id
        and not target.asset_name
        and not target.asset_sha256
    )


def matches_review_source(artifact: Mapping[str, Any], target: ReviewSource) -> bool:
    snapshot = artifact_review_snapshot(artifact)
    if (
        artifact.get("source_repo") != parse_repository_ref(target.repo).normalized_repo
        or artifact.get("source_commit_sha") != target.commit_sha
        or artifact.get("source_ref") != target.ref
    ):
        return False
    if target.asset_sha256 and target.asset_sha256 != artifact.get("archive_sha256"):
        return False
    proof = (artifact.get("submitted_by_snapshot") or {}).get("repository_authorization") or {}
    artifact_repo_id = str(proof.get("id") or artifact.get("repo_external_id") or "")
    if artifact_repo_id and target.repo_external_id and artifact_repo_id != target.repo_external_id:
        return False
    source = snapshot.get("source_target")
    if source:
        kind_matches = source.get("kind") == target.kind or (
            source.get("kind") == "git_ref" and _is_tag_archive_source(artifact, target)
        )
        return (
            kind_matches
            and all(source.get(key) == getattr(target, key) for key in ("asset_id", "asset_name"))
            and (
                not source.get("repo_external_id")
                or not target.repo_external_id
                or source["repo_external_id"] == target.repo_external_id
            )
        )
    release = (artifact.get("submitted_by_snapshot") or {}).get("github_release") or {}
    if not release and _is_tag_archive_source(artifact, target):
        return True
    if (
        target.asset_id
        and release.get("asset_id") != target.asset_id
        and not (target.asset_sha256 and not release.get("asset_id"))
    ):
        return False
    return (
        release.get("tag_name", "") == (target.ref if target.kind.startswith("release_") else "")
        and release.get("asset_name", "") == target.asset_name
    )


def check_review_reuse(existing: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
    snapshot = (payload.get("submitted_by_snapshot") or {}).get("review_snapshot") or {}
    if not snapshot.get("package_version"):
        return
    previous = artifact_review_snapshot(existing)
    expected = normalize_version(snapshot["package_version"])
    source_target = snapshot.get("source_target")
    same_source = (
        source_target is None
        and existing.get("source_type") == "upload"
        or source_target is not None
        and matches_review_source(existing, ReviewSource(**source_target))
    )
    if (
        not same_source
        or any(
            v and normalize_version(v) != expected
            for v in (
                previous.get("observed_version"),
                previous.get("package_version"),
                existing.get("normalized_version"),
            )
        )
        or previous.get("cdn_generation") not in (None, snapshot["cdn_generation"])
    ):
        raise PrecheckError("review_source_conflict", "相同 ZIP 已关联其他送审目标")
    submitted = payload["submitted_by_snapshot"].get("repository_authorization") or {}
    original = (existing.get("submitted_by_snapshot") or {}).get("repository_authorization") or {}
    if existing.get("submitted_by") != payload.get("submitted_by") or any(
        str(original.get(key)) != str(submitted.get(key))
        for key in ("id", "owner_id", "plugin_owner_user_id", "binding_generation")
    ):
        raise PrecheckError("review_authorization_changed", "相同 ZIP 的原始送审授权与本次不一致")
