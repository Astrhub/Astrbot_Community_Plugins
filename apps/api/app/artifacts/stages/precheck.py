from __future__ import annotations

import asyncio
import hashlib
import logging
import tempfile
from pathlib import Path
from typing import Any


from ..archive import ArchivePrechecker, PrecheckError, artifact_release_tag, read_member
from ..metadata_runtime import ReleaseDirectory, precheck_selection, select_runtime
from ..policy import parse_review_policy
from ..models import JobType, ReviewStatus
from ..storage import build_content_key
from .base import StageContext, StageOutcome

LOGGER = logging.getLogger(__name__)


class PrecheckStage:
    job_type = JobType.PRECHECK.value

    def __init__(self, *, advanced_review_enabled: bool, image_digest: str = "") -> None:
        self.advanced_review_enabled = advanced_review_enabled
        self.image_digest = image_digest
        self.directory = ReleaseDirectory()

    async def execute(self, context: StageContext) -> StageOutcome:
        current_status = str(context.artifact["review_status"])
        if current_status == ReviewStatus.PRECHECKING.value:
            transitioned = context.artifact
        elif current_status in {
            ReviewStatus.QUARANTINED.value,
            ReviewStatus.PROCESSING_FAILED.value,
        }:
            transitioned = await context.repository.transition_review_status(
                str(context.artifact["id"]), ReviewStatus.PRECHECKING.value
            )
            if not transitioned:
                return StageOutcome.terminal_failure(
                    "artifact_state_changed",
                    "Artifact left precheck state",
                )
        else:
            return await _recover_completed_precheck(context)
        context = context.with_snapshots(artifact=transitioned)
        if self.advanced_review_enabled:
            if context.artifact.get("policy_version_id"):
                snapshot = context.artifact
                policy = context.policy or await context.repository.get_review_policy(
                    str(context.artifact["policy_version_id"])
                )
            else:
                snapshot = await context.repository.snapshot_active_review_policy(
                    str(context.artifact["id"])
                )
                policy = (
                    await context.repository.get_review_policy(str(snapshot["policy_version_id"]))
                    if snapshot and snapshot.get("policy_version_id")
                    else None
                )
            if not snapshot or not snapshot.get("policy_version_id"):
                return StageOutcome.terminal_failure(
                    "review_policy_unavailable",
                    "No validated active review policy is available",
                )
            if policy is None:
                return StageOutcome.terminal_failure(
                    "review_policy_unavailable",
                    "The fixed review policy snapshot is unavailable",
                )
            context = context.with_snapshots(artifact=snapshot, policy=policy)

        prechecker = context.require_tool("prechecker", ArchivePrechecker)
        metadata_policy = (
            parse_review_policy(context.policy["policy"]).metadata_runtime
            if context.policy and (context.policy.get("policy") or {}).get("metadata_runtime")
            else None
        )
        run_fields = {
            "artifact_id": context.artifact["id"],
            "type": "precheck",
            "status": "running",
            "attempt": context.attempt,
            "ruleset_version": "p1.1",
            "policy_version_id": context.artifact.get("policy_version_id"),
        }
        run = None if metadata_policy else await context.repository.create_review_run(run_fields)
        with tempfile.TemporaryDirectory(prefix="artifact-precheck-") as directory:
            archive_path = Path(directory) / "source.zip"
            downloaded = await context.storage.download_quarantine(
                str(context.artifact["quarantine_key"]), archive_path
            )
            if downloaded.sha256 != context.artifact["archive_sha256"]:
                return StageOutcome.terminal_failure(
                    "sha256_mismatch",
                    "Quarantine artifact digest changed",
                )
            try:
                result = await asyncio.to_thread(
                    prechecker.inspect,
                    archive_path,
                    expected_repo=str(context.artifact["source_repo"]),
                    expected_release_tag=artifact_release_tag(context.artifact),
                )
            except PrecheckError as exc:
                if run is None:
                    run = await context.repository.create_review_run(run_fields)
                await context.repository.complete_review_run(
                    run["id"],
                    {
                        "status": "failed",
                        "summary": str(exc),
                        "raw_result": {"code": exc.code, "path": exc.path},
                        "error_code": exc.code,
                    },
                )
                risk = (
                    "critical" if exc.code in {"path_traversal", "zip_bomb_suspected"} else "high"
                )
                rejected = await context.repository.decide_artifact(
                    str(context.artifact["id"]),
                    action="auto_reject",
                    target_status=ReviewStatus.REJECTED.value,
                    reason=str(exc),
                    reviewer=None,
                    idempotency_key=f"precheck-reject:{context.artifact['id']}",
                    policy_version_id=context.artifact.get("policy_version_id"),
                    risk_level=risk,
                    rejection_code=exc.code,
                )
                if rejected:
                    await context.emit_status(
                        "artifact_precheck_failed",
                        "precheck-failed",
                        {"code": exc.code},
                    )
                return StageOutcome.blocked(
                    exc.code,
                    str(exc),
                    coverage={"precheck_completed": True},
                    details={"path": exc.path, "risk_level": risk},
                )

            selection = None
            release_index = None
            if metadata_policy:
                runs = await context.repository.list_review_runs(str(context.artifact["id"]))
                selection = precheck_selection(runs, str(context.artifact["policy_version_id"]))
                if selection.get("error") == "runtime_selection_missing":
                    release_index = await self.directory.get()
                    selection = select_runtime(
                        metadata_policy,
                        result.metadata,
                        self.image_digest,
                        release_index,
                    )
                if (
                    selection["error"] == "pypi_directory_unavailable"
                    and metadata_policy.mode == "minimum"
                    and context.attempt < int(context.job.get("max_attempts") or 1)
                ):
                    return StageOutcome.retryable_failure(
                        selection["error"], "PyPI 发布目录暂不可用"
                    )
            for warning in result.warnings:
                LOGGER.warning(
                    "plugin metadata warning for artifact %s: %s",
                    context.artifact["id"],
                    warning,
                )
            manifests: list[dict[str, Any]] = []
            for member in result.members:
                file_id = _file_id(str(context.artifact["id"]), member.path)
                content_key = None
                if member.is_text:
                    content_key = build_content_key(str(context.artifact["id"]), file_id)
                    content = await asyncio.to_thread(read_member, archive_path, member.source_name)
                    await context.storage.put_text_content(content_key, content)
                manifest = member.as_manifest(content_key=content_key)
                manifest.update(
                    {
                        "id": file_id,
                        "flags": {"source_name": member.source_name},
                    }
                )
                manifests.append(manifest)
            updated = await context.repository.update_artifact_manifest(
                str(context.artifact["id"]),
                version=result.version,
                normalized_version=result.normalized_version,
                tree_sha256=result.tree_sha256,
            )
            if not updated:
                if metadata_policy:
                    return await _recover_completed_precheck(context)
                return StageOutcome.terminal_failure(
                    "artifact_state_changed",
                    "Artifact left precheck state",
                )
            await context.repository.replace_artifact_files(
                str(context.artifact["id"]), manifests, result.tree_sha256
            )
            report = {
                "status": "succeeded",
                "summary": "基础校验通过",
                "coverage": {
                    "outcome": "completed",
                    "stage_name": "precheck",
                    "file_count": len(result.members),
                    "tree_sha256": result.tree_sha256,
                },
                "raw_result": {
                    "version": result.version,
                    "normalized_version": result.normalized_version,
                    "file_count": len(result.members),
                    "tree_sha256": result.tree_sha256,
                    "metadata_warnings": list(result.warnings),
                    "metadata": {
                        key: result.metadata.get(key)
                        for key in (
                            "name",
                            "display_name",
                            "desc",
                            "version",
                            "author",
                            "repo",
                            "astrbot_version",
                            "tags",
                            "category",
                        )
                        if key in result.metadata
                    },
                },
            }
            if selection is not None:
                if selection["declared"]:
                    report["raw_result"]["metadata"]["astrbot_version"] = selection["constraint"]
                    if (
                        selection["mode"] == "minimum"
                        and selection["diagnostic"] == "non_string_ignored"
                    ):
                        report["raw_result"]["metadata"]["astrbot_version"] = None
                report["raw_result"]["runtime_selection"] = selection
                if release_index is not None:
                    report["raw_result"]["pypi_stable_releases"] = [
                        str(version) for version in release_index.versions
                    ]
                # Insert the completed snapshot atomically; concurrent prechecks keep the first.
                await context.repository.create_review_run(
                    {
                        **run_fields,
                        **report,
                        "idempotency_key": f"precheck-runtime:{context.artifact['id']}:{run_fields['policy_version_id']}",
                    }
                )
            else:
                assert run is not None
                await context.repository.complete_review_run(run["id"], report)
        await context.repository.transition_review_status(
            str(context.artifact["id"]), ReviewStatus.SCANNING.value
        )
        await context.repository.enqueue_job(
            {
                "artifact_id": context.artifact["id"],
                "type": JobType.STATIC_SCAN.value,
                "max_attempts": 3,
                "idempotency_key": f"static:{context.artifact['id']}",
                "policy_version_id": context.artifact.get("policy_version_id"),
            }
        )
        return StageOutcome.completed(
            "基础校验通过",
            coverage={
                "file_count": len(result.members),
                "tree_sha256": result.tree_sha256,
            },
        )


def _file_id(artifact_id: str, path: str) -> str:
    digest = hashlib.sha256(f"{artifact_id}\x00{path}".encode()).hexdigest()[:32]
    return f"file_{digest}"


async def _recover_completed_precheck(context: StageContext) -> StageOutcome:
    runs = await context.repository.list_review_runs(str(context.artifact["id"]))
    policy_version_id = context.artifact.get("policy_version_id")
    matching = [
        run
        for run in runs
        if run["type"] == "precheck" and run.get("policy_version_id") == policy_version_id
    ]
    if context.artifact["review_status"] == ReviewStatus.REJECTED.value and matching:
        error_code = str(context.artifact.get("rejection_code") or "precheck_rejected")
        return StageOutcome.blocked(
            error_code,
            "Precheck already rejected the artifact",
            coverage={"recovered": True},
        )
    if any(run["status"] == "succeeded" for run in matching):
        return StageOutcome.completed(
            "Precheck side effects were already completed",
            coverage={"recovered": True},
        )
    return StageOutcome.terminal_failure(
        "artifact_state_changed",
        "Artifact left precheck state without a completed precheck run",
    )
