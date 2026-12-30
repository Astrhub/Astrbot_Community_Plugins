"""Validate the reviewed package independently of the listing's live repository version."""

import re
from collections.abc import Mapping, Sequence
from typing import Any

from ..cdn import cdn_generation, check_publication_cdn
from .archive import PrecheckError, normalize_version
from .review_source import (
    ReviewSource,
    artifact_review_snapshot,
    matches_review_source,
    pinned_review_version,
)

_SHA256 = re.compile(r"[0-9a-f]{64}")


def reviewed_package_version(artifact: Mapping[str, Any]) -> str:
    if not artifact.get("version") or not _SHA256.fullmatch(artifact.get("tree_sha256") or ""):
        raise ValueError("artifact_manifest_missing")
    normalized = pinned_review_version(artifact)
    if normalized != artifact.get("normalized_version"):
        raise ValueError("artifact_version_changed")
    return normalized


def check_version_slot(
    artifact: Mapping[str, Any],
    request: Mapping[str, Any] | None,
    owner_selection: Mapping[str, Any] | None,
    *,
    already_published: bool,
    other_approved: bool,
) -> None:
    if already_published:
        raise ValueError("published_version_conflict")
    selected = False
    if owner_selection:
        if (
            owner_selection.get("artifact_id") != artifact["id"]
            or owner_selection.get("observed_archive_sha256") != artifact["archive_sha256"]
            or owner_selection.get("source_commit_sha") != artifact["source_commit_sha"]
        ):
            raise ValueError("review_target_changed")
        selected = True
    if request:
        target_id = request["artifact_id"]
        if target_id and target_id != artifact["id"]:
            raise ValueError("review_target_changed")
        source = request["source_target"]
        if source:
            target = ReviewSource(**source)
            proof = (artifact.get("submitted_by_snapshot") or {}).get(
                "repository_authorization"
            ) or {}
            repo_id = str(proof.get("id") or artifact.get("repo_external_id") or "")
            if (
                target.repo_external_id and target.repo_external_id != repo_id
            ) or not matches_review_source(artifact, target):
                raise ValueError("review_target_changed")
            if not target_id and not target.asset_sha256:
                raise ValueError("review_target_unconfirmed")
        selected = selected or bool(target_id or source)
    if other_approved and not selected:
        raise ValueError("approved_version_conflict")


def matches_latest_version(artifact: Mapping[str, Any]) -> bool:
    try:
        return normalize_version(artifact.get("repo_version") or "") == artifact.get(
            "normalized_version"
        )
    except PrecheckError:
        return False


def artifact_has_cdn_binding(artifact: Mapping[str, Any]) -> bool:
    if str(artifact.get("hosting_mode") or "git") == "zip":
        return True
    proof = (artifact.get("submitted_by_snapshot") or {}).get("repository_authorization") or {}
    return proof.get("mode") == "cdn_subscription"


def cdn_binding_is_stale(artifact: Mapping[str, Any]) -> bool:
    if not artifact_has_cdn_binding(artifact):
        return False
    try:
        check_package_generation(artifact, cdn_generation(artifact))
    except ValueError as exc:
        return str(exc) == "cdn_disabled_or_changed"
    return False


def check_package_generation(artifact: Mapping[str, Any], generation: int) -> None:
    if not artifact_has_cdn_binding(artifact):
        return
    check_publication_cdn(artifact, generation)
    if "review_snapshot" in (artifact.get("submitted_by_snapshot") or {}):
        submitted_generation = artifact_review_snapshot(artifact).get("cdn_generation")
        if type(submitted_generation) is not int:
            raise ValueError("review_snapshot_incomplete")
        check_publication_cdn(artifact, submitted_generation)


def check_submission_owner(artifact: Mapping[str, Any]) -> None:
    submitter = str(artifact.get("submitted_by") or "")
    owner = str(artifact.get("owner_user_id") or "")
    proof = (artifact.get("submitted_by_snapshot") or {}).get("repository_authorization")
    if not owner or not submitter:
        raise ValueError("repository_authorization_changed")
    if proof:
        if str(proof.get("plugin_owner_user_id") or "") != owner:
            raise ValueError("repository_authorization_changed")
        expected_submitter = str(proof.get("acting_user_id") or proof.get("user_id") or "")
        if expected_submitter != submitter:
            raise ValueError("repository_authorization_changed")
        if proof.get("acting_user_id") and str(proof.get("user_id") or "") != owner:
            if not proof.get("management_grant_id"):
                raise ValueError("repository_authorization_changed")
    elif submitter != owner:
        raise ValueError("repository_authorization_changed")


def approved_publish_payload(artifact: Mapping[str, Any]) -> dict[str, Any]:
    reviewed_package_version(artifact)
    check_submission_owner(artifact)
    generation = cdn_generation(artifact)
    check_package_generation(artifact, generation)
    payload = {
        "expected_repo_version": artifact["version"],
        "archive_sha256": artifact["archive_sha256"],
        "tree_sha256": artifact["tree_sha256"],
    }
    if artifact_has_cdn_binding(artifact):
        payload["cdn_generation"] = generation
    return payload


def check_publish_payload(artifact: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
    if "cdn_generation" in payload or artifact_has_cdn_binding(artifact):
        check_package_generation(artifact, int(payload.get("cdn_generation") or 0))
    check_submission_owner(artifact)
    if normalize_version(payload.get("expected_repo_version") or "") != reviewed_package_version(
        artifact
    ):
        raise ValueError("artifact_version_changed")
    for key in ("archive_sha256", "tree_sha256"):
        if key in payload and payload[key] != artifact[key]:
            raise ValueError("artifact_identity_changed")


def failed_publish_job(
    artifact: Mapping[str, Any], jobs: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    if artifact["review_status"] != "approved" or artifact["publication_status"] not in {
        "unpublished",
        "publish_failed",
    }:
        return None
    publish = [job for job in jobs if job["type"] == "publish" and not job.get("superseded_at")]
    if any(job["status"] in {"queued", "running"} for job in publish):
        return None
    retried = {(job.get("payload") or {}).get("retry_of") for job in publish}
    return next(
        (
            job
            for job in reversed(publish)
            if job["status"] == "failed" and job["id"] not in retried
        ),
        None,
    )


def retry_publish_job(
    artifact: Mapping[str, Any], jobs: Sequence[Mapping[str, Any]], *, suppress_email: bool
) -> dict[str, Any]:
    if artifact["review_status"] != "approved":
        raise ValueError("artifact_not_approved")
    failed = failed_publish_job(artifact, jobs)
    if failed is None:
        raise ValueError("publish_not_failed")
    check_publish_payload(artifact, artifact.get("approval_payload") or failed["payload"])
    payload = approved_publish_payload(artifact)
    return {
        "artifact_id": artifact["id"],
        "type": "publish",
        "max_attempts": 5,
        "payload": {**payload, "suppress_email": suppress_email, "retry_of": failed["id"]},
        "idempotency_key": f"publish-retry:{failed['id']}",
    }
