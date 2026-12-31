"""Eligibility and audit evidence for an administrator's own CDN publication."""

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..cdn import _same_cdn_repo, cdn_generation, check_publication_cdn
from .publication import check_package_generation, reviewed_package_version
from .review_source import artifact_review_snapshot
from ..git_sources.models import GitSourceError, parse_repository_ref
from ..github_app_recheck import uses_installation
from .archive import (
    ArchivePrechecker,
    PrecheckError,
    PrecheckResult,
    artifact_release_tag,
    normalize_supported_git_repo,
    normalize_version,
)
from .zip_precheck import build_upload_precheck_options


class WhitelistPublicationError(ValueError):
    code = "cdn_whitelist_ineligible"

    def __init__(self) -> None:
        super().__init__(self.code)


def _external_id(value: Any) -> str:
    if isinstance(value, str) and value == value.strip():
        return value
    return str(value) if type(value) is int and value > 0 else ""


def matches_authorized_repository(
    proof: Mapping[str, Any], repo: str, owner_user_id: str, market_repo_id: str | None
) -> bool:
    try:
        ref = parse_repository_ref(repo)
    except (GitSourceError, ValueError):
        return False
    if not isinstance(proof, Mapping):
        return False
    repo_id = _external_id(proof.get("id"))
    return bool(
        owner_user_id
        and owner_user_id == proof.get("user_id") == proof.get("plugin_owner_user_id")
        and proof.get("mode") != "site_admin"
        and (proof.get("provider") or "github") == ref.provider
        and _same_cdn_repo(proof.get("repo"), ref.repo_url)
        and (not proof.get("normalized_repo") or proof["normalized_repo"] == ref.normalized_repo)
        and repo_id
        and _external_id(proof.get("owner_id"))
        and (not market_repo_id or market_repo_id == repo_id)
        and ("repo_external_id" not in proof or str(proof["repo_external_id"]) == repo_id)
    )


def matches_whitelist_repository(
    proof: Mapping[str, Any], repo: str, owner_user_id: str, market_repo_id: str | None
) -> bool:
    return matches_authorized_repository(
        proof, repo, owner_user_id, market_repo_id
    ) and not uses_installation(proof)


def whitelist_identity(
    artifact: Mapping[str, Any],
    subscription: Mapping[str, Any] | None,
    binding: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Resolve whitelist identity from the current subscription and binding history."""
    owner = artifact.get("owner_user_id")
    if not isinstance(owner, str):
        return None
    if (
        not subscription
        or subscription["plugin_id"] != artifact["plugin_id"]
        or subscription["generation"] != artifact["cdn_generation"]
        or subscription["state"] in {"disabled", "blocked"}
        or artifact["cdn_enabled"] is not True
        or artifact["cdn_whitelist"] is not True
        or owner != artifact["submitted_by"]
        or artifact["owner_role"] not in {"admin", "core_admin"}
        or artifact["submitter_role"] not in {"admin", "core_admin"}
    ):
        return None
    bound = subscription["authorization"]
    submitted = (artifact.get("submitted_by_snapshot") or {}).get("repository_authorization") or {}
    repo = artifact["plugin_repo"]
    market_repo_id = artifact.get("repo_external_id")
    if (
        not isinstance(bound, Mapping)
        or not isinstance(submitted, Mapping)
        or not isinstance(repo, str)
        or (market_repo_id is not None and not isinstance(market_repo_id, str))
        or submitted.get("mode") != "cdn_subscription"
    ):
        return None
    if not all(
        matches_whitelist_repository(proof, repo, owner, market_repo_id)
        for proof in (bound, submitted)
    ):
        return None
    ref = parse_repository_ref(repo)
    repo_id, owner_id = str(bound["id"]), str(bound["owner_id"])
    generation = bound.get("binding_generation")
    revision = bound.get("whitelist_revision", 0)
    if (
        artifact["source_repo"] != ref.normalized_repo
        or str(submitted["id"]) != repo_id
        or str(submitted["owner_id"]) != owner_id
        or type(submitted.get("binding_generation")) is not type(generation)
        or submitted.get("binding_generation") != generation
        or submitted.get("whitelist_revision", 0) != revision
    ):
        return None
    if ref.provider == "github":
        github_id = artifact.get("owner_github_id")
        if (
            not github_id
            or github_id != bound.get("github_user_id")
            or github_id != submitted.get("github_user_id")
        ):
            return None
    elif (
        not generation
        or not bound.get("provider_user_id")
        or bound["provider_user_id"] != submitted.get("provider_user_id")
    ):
        return None
    if generation is not None and (type(generation) is not int or generation < 1 or not binding):
        return None
    if binding:
        # A legacy GitHub consent cannot outlive revocation and rebinding.
        if (
            binding["revoked_at"] is not None
            or binding["binding_generation"] != (generation if generation is not None else 1)
            or binding["user_id"] != owner
            or binding["provider"] != ref.provider
            or binding["normalized_repo"] != ref.normalized_repo
            or not _same_cdn_repo(binding["repo_url"], ref.repo_url)
            or binding["repo_external_id"] != repo_id
            or binding["owner_id"] != owner_id
        ):
            return None
    return {
        "repo_external_id": repo_id,
        "repo_owner_id": owner_id,
        "binding_generation": binding["binding_generation"] if binding else None,
        "whitelist_revision": revision,
    }


def precheck_job(artifact_id: str) -> dict[str, Any]:
    return {
        "artifact_id": artifact_id,
        "type": "precheck",
        "payload": {},
        "max_attempts": 3,
        "idempotency_key": f"precheck:{artifact_id}",
    }


def initial_job(artifact: Mapping[str, Any], generation: int) -> dict[str, Any]:
    check_publication_cdn(artifact, generation)
    if not artifact.get("whitelist_identity"):
        return precheck_job(artifact["id"])
    snapshot = artifact_review_snapshot(artifact)
    target_version = (
        snapshot.get("observed_version")
        or snapshot.get("package_version")
        or artifact["repo_version"]
    )
    return {
        "artifact_id": artifact["id"],
        "type": "publish",
        "payload": {
            "inspect_whitelist_archive": True,
            "expected_repo_version": target_version or "",
            "archive_sha256": artifact["archive_sha256"],
            "cdn_generation": generation,
        },
        "max_attempts": 5,
        "idempotency_key": f"cdn-whitelist-publish:{artifact['id']}",
    }


def inspect_whitelist_archive(
    prechecker: ArchivePrechecker,
    path: Path,
    artifact: Mapping[str, Any],
    repo_version: str,
    *,
    max_plugin_tags: int = 8,
) -> PrecheckResult:
    size = path.stat().st_size
    if size > prechecker.settings.max_upload_bytes:
        raise PrecheckError("archive_too_large", "隔离包超过上传大小限制")
    if size != artifact["size_bytes"]:
        raise PrecheckError("size_mismatch", "隔离包大小与提交记录不一致")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != artifact["archive_sha256"]:
            raise PrecheckError("sha256_mismatch", "隔离包 SHA-256 与提交记录不一致")
    result = prechecker.inspect(
        path,
        expected_release_tag=artifact_release_tag(artifact),
        **build_upload_precheck_options(
            artifact,
            source_type=str(artifact.get("source_type") or ""),
            max_plugin_tags=max_plugin_tags,
        ),
    )
    if normalize_version(repo_version) != result.normalized_version:
        raise PrecheckError("repo_version_changed", "包内版本与仓库版本不一致")
    reviewed_package_version(
        {
            **artifact,
            "version": result.version,
            "normalized_version": result.normalized_version,
            "tree_sha256": result.tree_sha256,
        }
    )
    return result


def should_approve_whitelist(
    current: Mapping[str, Any],
    inspected_artifact: Mapping[str, Any],
    inspection: PrecheckResult | None,
    expected_repo_version: str,
    expected_cdn_generation: int,
) -> bool:
    check_publication_cdn(current, expected_cdn_generation)
    if inspection is None or not current.get("whitelist_identity"):
        return False
    if (
        any(
            current[key] != inspected_artifact[key]
            for key in (
                "archive_sha256",
                "size_bytes",
                "source_repo",
                "submitted_by_snapshot",
                "policy_version_id",
            )
        )
        or normalize_supported_git_repo(current["plugin_repo"]) != current["source_repo"]
    ):
        raise ValueError("artifact_identity_changed")
    if normalize_version(expected_repo_version) != inspection.normalized_version:
        raise ValueError("repo_version_changed")
    check_package_generation(current, expected_cdn_generation)
    reviewed_package_version(
        {
            **current,
            "version": inspection.version,
            "normalized_version": inspection.normalized_version,
            "tree_sha256": inspection.tree_sha256,
        }
    )
    return True


def approval_metadata(artifact: Mapping[str, Any], inspection: PrecheckResult) -> dict[str, Any]:
    return {
        "cdn_whitelist": True,
        "cdn_generation": cdn_generation(artifact),
        **artifact["whitelist_identity"],
        "archive_sha256": artifact["archive_sha256"],
        "size_bytes": artifact["size_bytes"],
        "tree_sha256": inspection.tree_sha256,
        "version": inspection.version,
    }


def check_verified_repository(
    approval: Mapping[str, Any], verified: Mapping[str, str] | None
) -> None:
    if not verified or any(
        not approval.get(key) or verified.get(key) != approval[key]
        for key in ("repo_external_id", "repo_owner_id")
    ):
        raise WhitelistPublicationError()


def check_whitelist_approval(artifact: Mapping[str, Any]) -> None:
    approval = artifact["whitelist_approval"]
    identity = artifact.get("whitelist_identity")
    if not identity or any(
        key not in approval or approval[key] != value for key, value in identity.items()
    ):
        raise WhitelistPublicationError()
    if approval.get("cdn_generation") is None:
        raise WhitelistPublicationError()
    check_publication_cdn(artifact, int(approval["cdn_generation"]))
    if any(
        approval[key] != artifact.get(key)
        for key in ("archive_sha256", "size_bytes", "tree_sha256", "version")
        if key in approval
    ):
        raise WhitelistPublicationError()
