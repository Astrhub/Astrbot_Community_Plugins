from __future__ import annotations

import asyncio
import hashlib
import logging
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from ...config import MarketReviewSettings
from ..archive import (
    PRECHECK_RULESET_VERSION,
    ArchivePrechecker,
    artifact_release_tag,
    read_member,
)
from ..diff import DIFF_TOOL_VERSION
from ..metadata_runtime import ReleaseDirectory, precheck_selection, select_runtime
from ..models import JobStatus, JobType, ReviewStatus
from ..policy import (
    ReviewPolicyV1,
    ensure_system_dispatch_policy,
    parse_review_policy,
    policy_is_external_compatible,
    resolve_bound_review_mode,
    review_mode_is_explicit,
    should_use_system_dispatch_policy,
)
from ..storage import build_content_key
from ..zip_precheck import _enforce_zip_author_limit, build_upload_precheck_options
from .base import StageContext, StageOutcome
from .diff_graph import diff_job_input_sha256

LOGGER = logging.getLogger(__name__)


class PrecheckStage:
    job_type = JobType.PRECHECK.value

    def __init__(
        self,
        *,
        advanced_review_enabled: bool = True,
        image_digest: str = "",
        max_plugin_tags_loader: Callable[[], Awaitable[int]] | None = None,
        review_settings_loader: Callable[[], Awaitable[MarketReviewSettings]] | None = None,
    ) -> None:
        self.max_plugin_tags_loader = max_plugin_tags_loader
        self.review_settings_loader = review_settings_loader
        self.advanced_review_enabled = advanced_review_enabled
        self.image_digest = image_digest
        self.directory = ReleaseDirectory()

    async def _current_review_settings(self) -> MarketReviewSettings | None:
        loader = self.review_settings_loader
        if loader is not None:
            return await loader()
        return None

    async def execute(self, context: StageContext) -> StageOutcome:
        # Status transitions return artifact columns without the joined plugin identity.
        plugin = context.artifact
        review_settings = await self._current_review_settings()
        configured_mode = str(review_settings.mode) if review_settings is not None else "external"
        review_mode = await resolve_bound_review_mode(
            context.repository, context.artifact, configured_mode
        )
        review_mode_explicit = review_mode_is_explicit(review_settings)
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
            return await _recover_completed_precheck(context, review_mode=review_mode)

        context = context.with_snapshots(artifact=transitioned)
        review_mode = await resolve_bound_review_mode(
            context.repository, context.artifact, configured_mode
        )
        bound = await _ensure_compatible_policy(
            context,
            review_mode=review_mode,
            review_mode_explicit=review_mode_explicit,
            auto_provision_policy=self.review_settings_loader is not None,
        )
        if isinstance(bound, StageOutcome):
            return bound
        context, parsed_policy = bound

        prechecker = context.require_tool("prechecker", ArchivePrechecker)
        metadata_policy = parsed_policy.metadata_runtime if review_mode == "external" else None
        if metadata_policy and not self.image_digest:
            return StageOutcome.terminal_failure(
                "runtime_image_digest_missing",
                "Worker requires EXTERNAL_REVIEW_RUNTIME_IMAGE_DIGEST",
            )
        policy_version_id = str(context.artifact["policy_version_id"])
        run_fields = {
            "artifact_id": context.artifact["id"],
            "type": "precheck",
            "status": "running",
            "attempt": context.attempt,
            "ruleset_version": PRECHECK_RULESET_VERSION,
            "policy_version_id": policy_version_id,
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
            source_type = str(context.artifact.get("source_type") or "")
            max_tags_loader = self.max_plugin_tags_loader
            max_tags = await max_tags_loader() if max_tags_loader is not None else 8
            precheck = await asyncio.to_thread(
                prechecker.inspect_report,
                archive_path,
                expected_release_tag=artifact_release_tag(context.artifact),
                **build_upload_precheck_options(
                    plugin, source_type=source_type, max_plugin_tags=max_tags
                ),
            )
            precheck = _enforce_zip_author_limit(precheck)
            diagnostics = {
                "issues": [issue.to_dict() for issue in precheck.issues],
                "structure": precheck.structure.to_dict(),
            }
            result = precheck.result
            if result is None:
                first = next(issue for issue in precheck.issues if issue.severity == "error")
                if run is None:
                    run = await context.repository.create_review_run(run_fields)
                await context.repository.complete_review_run(
                    run["id"],
                    {
                        "status": "failed",
                        "summary": first.message,
                        "raw_result": {**diagnostics, "code": first.code, "path": first.path},
                        "error_code": first.code,
                    },
                )
                risk = (
                    "critical" if first.code in {"path_traversal", "zip_bomb_suspected"} else "high"
                )
                rejected = await context.repository.decide_artifact(
                    str(context.artifact["id"]),
                    action="auto_reject",
                    target_status=ReviewStatus.REJECTED.value,
                    reason=first.message,
                    reviewer=None,
                    idempotency_key=f"precheck-reject:{context.artifact['id']}",
                    policy_version_id=policy_version_id,
                    risk_level=risk,
                    rejection_code=first.code,
                )
                if rejected:
                    await context.emit_status(
                        "artifact_precheck_failed",
                        "precheck-failed",
                        {"code": first.code},
                    )
                return StageOutcome.blocked(
                    first.code,
                    first.message,
                    coverage={"precheck_completed": True},
                    details={"path": first.path, "risk_level": risk},
                )

            selection = None
            release_index = None
            runs = await context.repository.list_review_runs(str(context.artifact["id"]))
            previous_precheck_ruleset = next(
                (
                    str(run.get("ruleset_version") or "")
                    for run in reversed(runs)
                    if run.get("type") == "precheck" and run.get("status") == "succeeded"
                ),
                "",
            )
            if metadata_policy:
                selection = precheck_selection(runs, policy_version_id)
                selection = precheck_selection(runs, policy_version_id)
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
                    content = await asyncio.to_thread(
                        read_member,
                        archive_path,
                        member.source_name,
                        max_bytes=member.size_bytes,
                        max_files=prechecker.settings.max_files,
                    )
                    await context.storage.put_text_content(content_key, content)
                manifest = member.as_manifest(content_key=content_key)
                manifest.update(
                    {
                        "id": file_id,
                        "flags": {"source_name": member.source_name},
                    }
                )
                manifests.append(manifest)
            # Keep review comments attached when a retry refreshes only the runtime selection.
            reuse_files = False
            if (
                previous_precheck_ruleset == PRECHECK_RULESET_VERSION
                and context.artifact.get("tree_sha256") == result.tree_sha256
            ):
                existing = await context.repository.list_artifact_files(str(context.artifact["id"]))
                reuse_files = {f["id"]: f["sha256"] for f in existing} == {
                    f["id"]: f["sha256"] for f in manifests
                }
            updated = await context.repository.update_artifact_manifest(
                str(context.artifact["id"]),
                version=result.version,
                normalized_version=result.normalized_version,
                tree_sha256=result.tree_sha256,
            )
            if not updated:
                return await _recover_completed_precheck(context, review_mode=review_mode)
            context = context.with_snapshots(artifact=updated)
            if not reuse_files:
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
                    "ruleset_version": PRECHECK_RULESET_VERSION,
                },
                "raw_result": {
                    **diagnostics,
                    "version": result.version,
                    "normalized_version": result.normalized_version,
                    "file_count": len(result.members),
                    "tree_sha256": result.tree_sha256,
                    "ruleset_version": PRECHECK_RULESET_VERSION,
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
                completed_run = await context.repository.create_review_run(
                    {
                        **run_fields,
                        **report,
                        "idempotency_key": f"precheck-runtime:{context.artifact['id']}:{policy_version_id}",
                    }
                )
                precheck_run_id = str(completed_run["id"])
            else:
                assert run is not None
                await context.repository.complete_review_run(run["id"], report)
                precheck_run_id = str(run["id"])

        scanning = await context.repository.transition_review_status(
            str(context.artifact["id"]), ReviewStatus.SCANNING.value
        )
        if not scanning:
            return StageOutcome.terminal_failure(
                "artifact_state_changed",
                "Artifact could not transition to scanning after precheck",
            )
        context = context.with_snapshots(artifact=scanning)
        if review_mode == "manual":
            pending = await context.repository.transition_review_status(
                str(context.artifact["id"]),
                ReviewStatus.PENDING_REVIEW.value,
                risk_level="none",
            )
            if not pending:
                return StageOutcome.terminal_failure(
                    "artifact_state_changed",
                    "Artifact could not enter manual review after precheck",
                )
            await context.repository.update_artifact_review_coverage(
                str(context.artifact["id"]),
                {
                    "policy_version_id": policy_version_id,
                    "review_mode": "manual",
                    "precheck": {
                        "file_count": len(result.members),
                        "tree_sha256": result.tree_sha256,
                        "ruleset_version": PRECHECK_RULESET_VERSION,
                    },
                    "routing": {
                        "route": "manual_review",
                        "reason_codes": ["manual_review_mode"],
                    },
                },
            )
            await context.emit_status(
                "artifact_pending_review",
                f"manual-review:{context.artifact['id']}",
                {"review_mode": "manual"},
            )
            return StageOutcome.completed(
                "基础校验通过，等待人工复核",
                coverage={
                    "file_count": len(result.members),
                    "tree_sha256": result.tree_sha256,
                    "review_mode": "manual",
                },
            )
        if review_mode == "off":
            direct_sha = hashlib.sha256(
                f"direct-publish:{context.artifact['id']}:{result.tree_sha256}".encode()
            ).hexdigest()
            approved = await context.repository.auto_approve_artifact(
                str(context.artifact["id"]),
                reason="审查模式已关闭，基础校验通过后自动上架",
                expected_archive_sha256=str(scanning["archive_sha256"]),
                expected_version=str(scanning.get("version") or ""),
                idempotency_key=f"direct-publish:{context.artifact['id']}",
                policy_version_id=policy_version_id,
                input_run_ids=(precheck_run_id,),
                input_fingerprints=(),
                coverage_sha256=direct_sha,
                metadata={
                    "review_mode": "off",
                    "direct_publish": True,
                    "precheck_run_id": precheck_run_id,
                },
                risk_level="none",
            )
            if approved is None:
                return StageOutcome.terminal_failure(
                    "artifact_not_found",
                    "Artifact disappeared during direct publish approval",
                )
            await context.emit_status(
                "artifact_approved",
                f"direct-approved:{context.artifact['id']}",
                {"auto_approved": True, "review_mode": "off"},
            )
            return StageOutcome.completed(
                "基础校验通过，已自动批准发布",
                coverage={
                    "file_count": len(result.members),
                    "tree_sha256": result.tree_sha256,
                    "review_mode": "off",
                    "direct_publish": True,
                },
            )
        await _ensure_diff_job_enqueued(context)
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


async def _ensure_compatible_policy(
    context: StageContext,
    *,
    review_mode: str = "external",
    review_mode_explicit: bool = False,
    auto_provision_policy: bool = False,
) -> tuple[StageContext, ReviewPolicyV1] | StageOutcome:
    artifact_id = str(context.artifact["id"])
    if context.artifact.get("policy_version_id"):
        snapshot = context.artifact
        policy = context.policy or await context.repository.get_review_policy(
            str(context.artifact["policy_version_id"])
        )
    elif str(context.artifact.get("review_status") or "") in {
        ReviewStatus.QUARANTINED.value,
        ReviewStatus.PRECHECKING.value,
        ReviewStatus.PROCESSING_FAILED.value,
    }:
        use_system_policy = should_use_system_dispatch_policy(
            review_mode, explicit=review_mode_explicit
        )
        if use_system_policy:
            if not auto_provision_policy:
                return StageOutcome.terminal_failure(
                    "review_policy_unavailable",
                    "A system review policy is required for the selected review mode",
                )
            system_policy = await ensure_system_dispatch_policy(context.repository)
            snapshot = await context.repository.bind_artifact_policy(
                artifact_id,
                str(system_policy["id"]),
                review_mode=review_mode,
            )
        else:
            snapshot = await context.repository.snapshot_active_review_policy(artifact_id)
            if (not snapshot or not snapshot.get("policy_version_id")) and auto_provision_policy:
                system_policy = await ensure_system_dispatch_policy(context.repository)
                snapshot = await context.repository.bind_artifact_policy(
                    artifact_id,
                    str(system_policy["id"]),
                    review_mode=review_mode,
                )
        policy = (
            await context.repository.get_review_policy(str(snapshot["policy_version_id"]))
            if snapshot and snapshot.get("policy_version_id")
            else None
        )
    else:
        snapshot = None
        policy = None
    if not snapshot or not snapshot.get("policy_version_id") or policy is None:
        return StageOutcome.terminal_failure(
            "review_policy_unavailable",
            "No validated review policy is available",
        )
    try:
        parsed_policy = parse_review_policy(policy.get("policy") or {})
    except Exception:
        return StageOutcome.terminal_failure(
            "review_policy_unavailable",
            "The fixed review policy snapshot is invalid",
        )
    if review_mode == "external":
        compatible, incompatible = policy_is_external_compatible(parsed_policy)
        if not compatible:
            return StageOutcome.terminal_failure(
                "artifact_policy_incompatible",
                f"Review policy uses retired stages: {', '.join(incompatible)}",
            )
    return context.with_snapshots(artifact=snapshot, policy=policy), parsed_policy


async def _ensure_diff_job_enqueued(context: StageContext) -> None:
    artifact_id = str(context.artifact["id"])
    policy_version_id = str(context.artifact.get("policy_version_id") or "")
    if not policy_version_id:
        return
    await context.repository.enqueue_job(
        {
            "artifact_id": artifact_id,
            "type": JobType.DIFF_GRAPH.value,
            "payload": {
                "stage": "diff",
                "tool_version": DIFF_TOOL_VERSION,
                "input_sha256": diff_job_input_sha256(context.artifact, policy_version_id),
            },
            "max_attempts": 3,
            "idempotency_key": f"diff:{artifact_id}:{policy_version_id}",
            "policy_version_id": policy_version_id,
            "stage_name": "diff",
        }
    )


def _is_diff_stage_job(job: Mapping[str, Any]) -> bool:
    if job.get("type") != JobType.DIFF_GRAPH.value:
        return False
    payload_value = job.get("payload")
    payload: Mapping[str, Any] = (
        {str(key): value for key, value in payload_value.items()}
        if isinstance(payload_value, Mapping)
        else {}
    )
    stage = str(payload.get("stage") or job.get("stage_name") or "")
    return stage == "diff"


async def _recover_completed_precheck(
    context: StageContext,
    *,
    review_mode: str,
) -> StageOutcome:
    artifact_id = str(context.artifact["id"])
    latest = await context.repository.get_artifact(artifact_id)
    if latest is None:
        return StageOutcome.terminal_failure(
            "artifact_not_found",
            "Artifact disappeared during precheck recovery",
        )
    context = context.with_snapshots(artifact=latest)
    runs = await context.repository.list_review_runs(artifact_id)
    policy_version_id = str(latest.get("policy_version_id") or "")
    matching = [
        run
        for run in runs
        if run["type"] == "precheck"
        and str(run.get("policy_version_id") or "") == policy_version_id
    ]
    if latest["review_status"] == ReviewStatus.REJECTED.value and matching:
        error_code = str(latest.get("rejection_code") or "precheck_rejected")
        return StageOutcome.blocked(
            error_code,
            "Precheck already rejected the artifact",
            coverage={"recovered": True},
        )
    if any(
        run["status"] == "succeeded" and run.get("ruleset_version") == PRECHECK_RULESET_VERSION
        for run in matching
    ):
        if review_mode == "manual" and latest["review_status"] == ReviewStatus.PENDING_REVIEW.value:
            await context.repository.update_artifact_review_coverage(
                artifact_id,
                {
                    "policy_version_id": policy_version_id,
                    "review_mode": "manual",
                    "routing": {
                        "route": "manual_review",
                        "reason_codes": ["manual_review_mode"],
                    },
                },
                automated_review_completed=False,
            )
            await context.emit_status(
                "artifact_pending_review",
                f"manual-review:{artifact_id}",
                {"review_mode": "manual"},
            )
            return StageOutcome.completed(
                "基础校验通过，等待人工复核",
                coverage={"recovered": True, "review_mode": "manual"},
            )
        if latest["review_status"] == ReviewStatus.SCANNING.value:
            bound = await _ensure_compatible_policy(context, review_mode=review_mode)
            if isinstance(bound, StageOutcome):
                return bound
            context, _ = bound
            policy_id = str(context.artifact["policy_version_id"])
            precheck_run = next(
                run
                for run in reversed(matching)
                if run["status"] == "succeeded"
                and run.get("ruleset_version") == PRECHECK_RULESET_VERSION
            )
            if review_mode == "manual":
                pending = await context.repository.transition_review_status(
                    artifact_id,
                    ReviewStatus.PENDING_REVIEW.value,
                    risk_level="none",
                )
                if not pending:
                    return StageOutcome.terminal_failure(
                        "artifact_state_changed",
                        "Artifact could not enter manual review during recovery",
                    )
                await context.repository.update_artifact_review_coverage(
                    artifact_id,
                    {
                        "policy_version_id": policy_id,
                        "review_mode": "manual",
                        "routing": {
                            "route": "manual_review",
                            "reason_codes": ["manual_review_mode"],
                        },
                    },
                )
                await context.emit_status(
                    "artifact_pending_review",
                    f"manual-review:{artifact_id}",
                    {"review_mode": "manual"},
                )
            elif review_mode == "off":
                direct_sha = hashlib.sha256(
                    f"direct-publish:{artifact_id}:{latest.get('tree_sha256') or ''}".encode()
                ).hexdigest()
                approved = await context.repository.auto_approve_artifact(
                    artifact_id,
                    reason="审查模式已关闭，基础校验通过后自动上架",
                    expected_archive_sha256=str(latest["archive_sha256"]),
                    expected_version=str(latest.get("version") or ""),
                    idempotency_key=f"direct-publish:{artifact_id}",
                    policy_version_id=policy_id,
                    input_run_ids=(str(precheck_run["id"]),),
                    input_fingerprints=(),
                    coverage_sha256=direct_sha,
                    metadata={
                        "review_mode": "off",
                        "direct_publish": True,
                        "precheck_run_id": str(precheck_run["id"]),
                    },
                    risk_level="none",
                )
                if approved is None:
                    return StageOutcome.terminal_failure(
                        "artifact_not_found",
                        "Artifact disappeared during direct publish recovery",
                    )
                await context.emit_status(
                    "artifact_approved",
                    f"direct-approved:{artifact_id}",
                    {"auto_approved": True, "review_mode": "off"},
                )
            else:
                has_completed_diff = any(
                    run.get("type") == "diff"
                    and run.get("status") == "succeeded"
                    and str(run.get("policy_version_id") or "") == policy_id
                    for run in runs
                )
                jobs = await context.repository.list_artifact_jobs(artifact_id)
                has_diff_job = any(
                    _is_diff_stage_job(job)
                    and str(job.get("policy_version_id") or "") == policy_id
                    and (
                        job.get("status")
                        in {
                            JobStatus.QUEUED.value,
                            JobStatus.RUNNING.value,
                            JobStatus.SUCCEEDED.value,
                        }
                        or job.get("idempotency_key") == f"diff:{artifact_id}:{policy_id}"
                    )
                    for job in jobs
                )
                if not has_completed_diff and not has_diff_job:
                    await _ensure_diff_job_enqueued(context)
        return StageOutcome.completed(
            "Precheck side effects were already completed",
            coverage={"recovered": True, "review_mode": review_mode},
        )
    return StageOutcome.terminal_failure(
        "artifact_state_changed",
        "Artifact left precheck state without a completed precheck run",
    )
