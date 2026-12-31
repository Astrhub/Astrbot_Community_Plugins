from __future__ import annotations

import asyncio
import logging
import re
import hashlib
import json
import secrets
import tempfile
from collections.abc import AsyncIterable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..auth import has_active_plugin_management_grant, is_admin
from ..cdn import (
    CdnPublicationError,
    CdnSubscriptions,
    cdn_enabled,
    cdn_generation,
    cdn_whitelist,
    store_call,
)
from ..config import DEFAULT_ARTIFACT_MAX_FILES, ArtifactSettings
from ..downloads import build_package_download_url
from .archive import (
    PrecheckError,
    PrecheckResult,
    normalize_github_repo,
    normalize_supported_git_repo,
    normalize_version,
    read_package_version,
    resolved_github_repo_url,
    validate_release_version,
)
from .comments import ReviewCommentLimits, ReviewCommentService
from .content import ArtifactContentLimits, ArtifactContentService
from .external_review import project_external_review_status
from .findings import StableRiskService
from .github_source import GithubSourceClient, ResolvedGithubSource
from .history import ReviewHistoryLimits, ReviewHistoryService
from .metadata_runtime import SHADOW_STAGE, SHADOW_TOOL
from .models import (
    ArtifactErrorCode,
    ArtifactStateError,
    PublicationStatus,
    ReviewStatus,
    new_domain_id,
)
from .policy import PluginCategory, parse_review_policy, policy_is_external_compatible
from .publication import matches_latest_version
from .quarantine_cleanup import cleanup_failed_quarantine_object
from .redaction import redact_llm_text
from .repository import ArtifactRepository, PgArtifactRepository, artifact_status_event
from .review_source import ReviewSource
from .storage import ArtifactStorage, ArtifactStorageError, build_quarantine_key
from ..store import ZipSubmissionReservation
from .zip_precheck import inspect_zip_upload
from .whitelist import matches_whitelist_repository

LOGGER = logging.getLogger(__name__)


class ArtifactServiceError(RuntimeError):
    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


async def _archive_chunks(path: Path) -> AsyncIterable[bytes]:
    with path.open("rb") as source:
        while chunk := await asyncio.to_thread(source.read, 1024 * 1024):
            yield chunk


def _zip_plugin_payload(checked: PrecheckResult, category: str) -> dict[str, Any]:
    metadata = checked.metadata
    name = str(metadata["name"]).strip()
    explicit_site_category = bool(category and category in {item.value for item in PluginCategory})
    resolved_category = (
        category if explicit_site_category else str(metadata.get("category") or "other")
    )
    if resolved_category not in {item.value for item in PluginCategory}:
        resolved_category = "other"
    return {
        "name": name,
        "display_name": str(metadata.get("display_name") or name),
        "desc": str(metadata.get("desc") or ""),
        "author": str(metadata["author"]).strip(),
        "repo": "",
        "repo_provider": "zip",
        "repo_external_id": "",
        "normalized_repo": "",
        "hosting_mode": "zip",
        "cdn_enabled": True,
        "cdn_whitelist": False,
        "tags": metadata.get("tags") or [],
        "social_link": str(metadata.get("social_link") or ""),
        "category": resolved_category,
        "category_source": "user",
        "category_explicit": explicit_site_category,
        "version": checked.version,
        "repo_version": checked.version,
    }


class ArtifactService:
    def __init__(
        self,
        *,
        repository: ArtifactRepository,
        storage: ArtifactStorage,
        github: GithubSourceClient,
        max_upload_bytes: int,
        max_files: int = DEFAULT_ARTIFACT_MAX_FILES,
        content_limits: ArtifactContentLimits | None = None,
        comment_limits: ReviewCommentLimits | None = None,
        history_limits: ReviewHistoryLimits | None = None,
        lease_seconds: int = 300,
    ) -> None:
        self.repository = repository
        self.storage = storage
        self.github = github
        self.max_upload_bytes = max_upload_bytes
        self.max_files = max_files
        self.lease_seconds = max(1, int(lease_seconds))
        self.content = ArtifactContentService(repository, storage, content_limits)
        self.comments = ReviewCommentService(repository, self.content, comment_limits)
        self.history = ReviewHistoryService(repository, history_limits)
        self.stable_risk = StableRiskService(repository, self.content)

    async def close(self) -> None:
        await self.github.close()

    async def submit_upload(
        self,
        *,
        plugin: Mapping[str, Any],
        user: Mapping[str, Any],
        stream: AsyncIterable[bytes],
        supersedes_artifact_id: str = "",
        precheck_config: Any,
        max_plugin_tags: int | None = None,
    ) -> dict[str, Any]:
        await self._require_cdn_enabled(plugin)
        supersedes_id = await self._validated_supersedes(
            plugin,
            user,
            supersedes_artifact_id,
        )
        artifact_id = new_domain_id("artifact")
        quarantine_key = build_quarantine_key(artifact_id)
        with tempfile.TemporaryDirectory(prefix="artifact-upload-") as directory:
            archive_path = Path(directory) / "source.zip"
            digest = hashlib.sha256()
            size = 0
            with archive_path.open("wb") as output:
                async for chunk in stream:
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > self.max_upload_bytes:
                        raise ArtifactStorageError("archive_too_large", "插件包超过大小限制")
                    digest.update(chunk)
                    await asyncio.to_thread(output.write, chunk)
            checked_report = await inspect_zip_upload(
                archive_path,
                precheck_config,
                plugin=plugin,
                max_plugin_tags=max_plugin_tags,
            )

            archive_sha256 = digest.hexdigest()
            observed_version: str | None = None
            if checked_report.result:
                if plugin.get("hosting_mode") == "zip":
                    observed_version = checked_report.result.version
                else:
                    historical = await self.repository.get_artifact_by_sha(
                        plugin["id"], archive_sha256
                    )
                    if (
                        historical
                        and historical.get("source_type") == "upload"
                        and historical.get("review_status") == ReviewStatus.WITHDRAWN.value
                    ):
                        observed_version = checked_report.result.version

            stored = await self.storage.put_quarantine(
                _archive_chunks(archive_path),
                quarantine_key,
                self.max_upload_bytes,
                expected_sha256=archive_sha256,
            )
        return await self._create_artifact(
            artifact_id=artifact_id,
            plugin=plugin,
            user=user,
            quarantine_key=quarantine_key,
            archive_sha256=stored.sha256,
            size_bytes=stored.size_bytes,
            source_type="upload",
            source_ref="",
            source_commit_sha="",
            supersedes_artifact_id=supersedes_id,
            observed_version=observed_version,
        )

    async def submit_zip_plugin(
        self,
        *,
        user: dict[str, Any],
        archive_path: Path,
        config: ArtifactSettings,
        max_plugin_tags: int,
        category: str,
        archive_sha256: str,
        key: str,
    ) -> dict[str, Any]:
        store = self.repository.store
        reservation: ZipSubmissionReservation | None = None
        if key:
            digest = hashlib.sha256(
                json.dumps([archive_sha256, category], separators=(",", ":")).encode()
            ).hexdigest()
            reserved = await store_call(
                store,
                "reserve_zip_submission",
                user["id"],
                key,
                digest,
                lease_seconds=self.lease_seconds,
            )
            if isinstance(reserved, dict):
                return reserved
            reservation = reserved
        quarantine_key = ""
        try:
            # PostgreSQL drains zip_quarantine_cleanup in the background worker;
            # single-process stores only process a small bounded batch inline.
            if not isinstance(self.repository, PgArtifactRepository):
                for _ in range(2):
                    claim = await store_call(store, "claim_zip_cleanup")
                    if not claim:
                        break
                    stale_key = str(claim.get("quarantine_key") or "")
                    if stale_key:
                        await self._cleanup_zip_quarantine(stale_key, claim)
            if category and category not in {item.value for item in PluginCategory}:
                raise ArtifactServiceError("invalid_category", "插件分类不是官方分类 ID")
            report = await inspect_zip_upload(
                archive_path,
                config,
                plugin={"hosting_mode": "zip"},
                max_plugin_tags=max_plugin_tags,
            )
            assert report.result is not None
            payload = _zip_plugin_payload(report.result, category)
            artifact_id = new_domain_id("artifact")
            quarantine_key = build_quarantine_key(artifact_id)
            if reservation:
                await store_call(
                    store, "record_zip_submission_quarantine", reservation, quarantine_key
                )
            stored = await self.storage.put_quarantine(
                _archive_chunks(archive_path),
                quarantine_key,
                self.max_upload_bytes,
                expected_sha256=archive_sha256,
            )
            async with self.repository.zip_submission(
                artifact_id, user, payload, config.zip_max_pending_plugins_per_user, reservation
            ) as (plugin, connection):
                version = payload["version"]
                data = await self._artifact_payload(
                    artifact_id=artifact_id,
                    plugin=plugin,
                    user=user,
                    quarantine_key=quarantine_key,
                    archive_sha256=stored.sha256,
                    size_bytes=stored.size_bytes,
                    source_type="upload",
                    source_ref="",
                    source_commit_sha="",
                    supersedes_artifact_id=None,
                    observed_version=version,
                    package_version=version,
                )
                artifact = await self.repository.create_artifact_in_transaction(
                    connection, data, submission_generation=cdn_generation(plugin)
                )
                result = {
                    "plugin": plugin,
                    "artifact": public_artifact(artifact),
                    "precheck": report.to_dict(),
                }
                if reservation:
                    await store_call(
                        store, "set_submission_result", connection, reservation, payload, result
                    )
            return result
        except BaseException:
            if reservation:
                await store_call(store, "release_zip_submission", reservation)
            if quarantine_key:
                # A superseded writer can finish uploading after reclaim already ran cleanup.
                await self._cleanup_zip_quarantine(quarantine_key)
            raise

    async def _cleanup_zip_quarantine(
        self, key: str, claim: Mapping[str, Any] | None = None
    ) -> None:
        store = self.repository.store
        if claim is None:
            await store_call(store, "enqueue_zip_cleanup", key)
            claim = await store_call(store, "claim_zip_cleanup", key)
        if not claim:
            return

        try:
            if claim.get("purpose") == "published":
                deleted = await self.repository.cleanup_published_logo(key, self.storage)
            else:
                deleted = await self.repository.cleanup_zip_quarantine(
                    key, self.storage, grace_until=claim.get("grace_until")
                )
        except Exception:
            LOGGER.warning("Failed to clean up ZIP quarantine object %s", key, exc_info=True)
            deleted = False
        await store_call(
            store,
            "finish_zip_cleanup",
            key,
            claim["claimed_at"],
            missing=not deleted,
        )

    async def submit_github(
        self,
        *,
        plugin: Mapping[str, Any],
        user: Mapping[str, Any],
        source_ref: str,
        supersedes_artifact_id: str = "",
        resolved_source: ResolvedGithubSource | None = None,
        observed_version: str | None = None,
        review_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        await self._require_cdn_enabled(plugin)
        supersedes_id = await self._validated_supersedes(
            plugin,
            user,
            supersedes_artifact_id,
        )
        source = resolved_source or await self.github.resolve(
            str(plugin.get("repo") or ""), source_ref
        )
        canonical = normalize_github_repo(str(plugin.get("repo") or ""))
        if resolved_github_repo_url(source.repo_url) != canonical:
            raise ArtifactServiceError(
                "github_repository_changed", "仓库来源不一致", status_code=409
            )
        artifact_id = new_domain_id("artifact")
        quarantine_key = build_quarantine_key(artifact_id)
        stored = await self.storage.put_quarantine(
            self.github.stream_archive(source),
            quarantine_key,
            self.max_upload_bytes,
        )
        github_release = (
            {
                "tag_name": source.release_tag,
                "asset_id": source.release_asset_id,
                "asset_sha256": source.asset_sha256,
                "asset_name": source.release_asset_name,
                "source_kind": "release_asset"
                if source.release_asset_name
                else "release_tag_archive",
            }
            if source.release_tag
            else None
        )
        return await self._create_artifact(
            artifact_id=artifact_id,
            plugin=plugin,
            user=user,
            quarantine_key=quarantine_key,
            archive_sha256=stored.sha256,
            size_bytes=stored.size_bytes,
            source_type="github",
            source_ref=source.requested_ref,
            source_commit_sha=source.commit_sha,
            supersedes_artifact_id=supersedes_id,
            github_release=github_release,
            source_target=ReviewSource.from_github(source),
            observed_version=observed_version,
            review_claim=review_claim,
        )

    async def submit_git(
        self,
        *,
        plugin: Mapping[str, Any],
        user: Mapping[str, Any],
        source: Any,
        archive_chunks: Any,
        supersedes_artifact_id: str = "",
        observed_version: str | None = None,
        review_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from ..git_sources.models import normalize_git_repo_key

        await self._require_cdn_enabled(plugin)
        supersedes_id = await self._validated_supersedes(
            plugin,
            user,
            supersedes_artifact_id,
        )
        plugin_repo_key = normalize_git_repo_key(str(plugin.get("repo") or ""))
        if normalize_git_repo_key(str(source.repo_url or "")) != plugin_repo_key:
            raise ArtifactServiceError("git_repository_changed", "仓库来源不一致", status_code=409)
        artifact_id = new_domain_id("artifact")
        quarantine_key = build_quarantine_key(artifact_id)
        stored = await self.storage.put_quarantine(
            archive_chunks,
            quarantine_key,
            self.max_upload_bytes,
        )
        return await self._create_artifact(
            artifact_id=artifact_id,
            plugin=plugin,
            user=user,
            quarantine_key=quarantine_key,
            archive_sha256=stored.sha256,
            size_bytes=stored.size_bytes,
            source_type="git",
            source_ref=str(source.requested_ref or ""),
            source_commit_sha=str(source.commit_sha or ""),
            supersedes_artifact_id=supersedes_id,
            source_target=ReviewSource.from_git(source),
            observed_version=observed_version,
            review_claim=review_claim,
        )

    async def submit_review_source(
        self,
        *,
        plugin: Mapping[str, Any],
        user: Mapping[str, Any],
        target: ReviewSource,
        observed_version: str = "",
        git_adapter: Any = None,
        review_claim: Mapping[str, Any] | None = None,
        supersedes_artifact_id: str = "",
    ) -> dict[str, Any]:
        """Submit the fixed source after verifying its ZIP; an empty expectation uses the package version."""
        from ..git_sources.models import parse_repository_ref

        ref = parse_repository_ref(target.repo)
        if ref.provider == "github":
            return await self.submit_github(
                plugin=plugin,
                user=user,
                source_ref=target.ref,
                resolved_source=target.github_source(),
                observed_version=observed_version,
                review_claim=review_claim,
                supersedes_artifact_id=supersedes_artifact_id,
            )
        source = git_adapter.archive_at_commit(
            ref, target.ref, target.commit_sha, repo_external_id=target.repo_external_id
        )
        return await self.submit_git(
            plugin=plugin,
            user=user,
            source=source,
            archive_chunks=git_adapter.stream_archive(source),
            observed_version=observed_version,
            review_claim=review_claim,
            supersedes_artifact_id=supersedes_artifact_id,
        )

    async def artifact_detail(
        self, artifact: Mapping[str, Any], *, include_diagnostics: bool = False
    ) -> dict[str, Any]:
        artifact_id = str(artifact["id"])
        runs = await self.repository.list_review_runs(artifact_id, include_shadow=True)
        plugin_metadata = None
        for run in reversed(runs):
            if run["type"] != "precheck" or run["status"] != "succeeded":
                continue
            raw_result = run.get("raw_result")
            if isinstance(raw_result, Mapping):
                plugin_metadata = _review_plugin_metadata(
                    raw_result.get("metadata"), source="precheck"
                )
            break
        if plugin_metadata is None:
            listing = await self.repository.get_registered_plugin_metadata(
                str(artifact["plugin_id"])
            )
            plugin_metadata = _review_plugin_metadata(listing, source="market")

        requests = await self.repository.list_external_review_requests(artifact_id)
        policy = None
        policy_compatible = True
        incompatible_stages: list[str] = []
        policy_version_id = str(artifact.get("policy_version_id") or "")
        if policy_version_id:
            policy_row = await self.repository.get_review_policy(policy_version_id)
            if isinstance(policy_row, Mapping):
                try:
                    policy = parse_review_policy(policy_row.get("policy") or {})
                    policy_compatible, incompatible_stages = policy_is_external_compatible(policy)
                except Exception:
                    policy = None
                    policy_compatible = False
            else:
                policy_compatible = False
        latest_report_payload: Mapping[str, Any] | None = None
        if requests:
            reports = await self.repository.list_external_review_reports(
                str(requests[0]["request_id"])
            )
            if reports:
                raw_body = reports[-1].get("body")
                if isinstance(raw_body, (bytes, bytearray)):
                    try:
                        parsed_body = json.loads(bytes(raw_body).decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        parsed_body = None
                    if isinstance(parsed_body, Mapping):
                        latest_report_payload = parsed_body
                elif isinstance(raw_body, Mapping):
                    latest_report_payload = raw_body
        external_review_status = project_external_review_status(
            requests,
            policy=policy,
            latest_report_payload=latest_report_payload,
        )

        return {
            "artifact": public_artifact(artifact),
            "plugin_metadata": plugin_metadata,
            "external_review": external_review_status,
            "policy_compatible": policy_compatible,
            "incompatible_stages": list(incompatible_stages),
            "runs": [
                public_review_run(run, include_diagnostics=include_diagnostics) for run in runs
            ],
            "findings": [
                public_review_finding(finding)
                for finding in await self.repository.list_findings(artifact_id)
            ],
            "decisions": [
                public_review_decision(decision)
                for decision in await self.repository.list_review_decisions(artifact_id)
            ],
        }

    async def artifact_files(
        self,
        artifact: Mapping[str, Any],
        *,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        return await self.content.list_files(artifact, limit=limit, offset=offset)

    async def artifact_file_content(
        self,
        artifact: Mapping[str, Any],
        file_id: str,
        *,
        start_line: int,
        line_limit: int,
    ) -> dict[str, Any]:
        return await self.content.read_file(
            artifact,
            file_id,
            start_line=start_line,
            line_limit=line_limit,
        )

    async def artifact_diffs(
        self,
        artifact: Mapping[str, Any],
        *,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        return await self.content.list_diffs(artifact, limit=limit, offset=offset)

    async def artifact_diff_content(
        self,
        artifact: Mapping[str, Any],
        diff_id: str,
        *,
        hunk_id: str | None,
    ) -> dict[str, Any]:
        return await self.content.read_diff(artifact, diff_id, hunk_id=hunk_id)

    async def artifact_comments(
        self,
        artifact: Mapping[str, Any],
        *,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        return await self.comments.list(artifact, limit=limit, offset=offset)

    async def artifact_history(
        self,
        artifact: Mapping[str, Any],
        *,
        limit: int,
        cursor: str,
    ) -> dict[str, Any]:
        return await self.history.list(artifact, limit=limit, cursor=cursor)

    async def create_review_comment(
        self,
        *,
        artifact: Mapping[str, Any],
        actor: Mapping[str, Any],
        file_id: str,
        side: str,
        line_start: int,
        line_end: int,
        body: str,
        diff_id: str | None,
        hunk_id: str | None,
        source_thread_id: str | None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return await self.comments.create(
            artifact=artifact,
            actor=actor,
            file_id=file_id,
            side=side,
            line_start=line_start,
            line_end=line_end,
            body=body,
            diff_id=diff_id,
            hunk_id=hunk_id,
            source_thread_id=source_thread_id,
            idempotency_key=idempotency_key,
        )

    async def mutate_review_comment(
        self,
        *,
        artifact: Mapping[str, Any],
        thread_id: str,
        actor: Mapping[str, Any],
        event_type: str,
        expected_version: int,
        body: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        return await self.comments.mutate(
            artifact=artifact,
            thread_id=thread_id,
            actor=actor,
            event_type=event_type,
            expected_version=expected_version,
            body=body,
            idempotency_key=idempotency_key,
        )

    async def approve(
        self,
        *,
        artifact_id: str,
        reviewer: Mapping[str, Any],
        reason: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        artifact = await self.repository.get_artifact(artifact_id)
        if not artifact:
            raise ArtifactServiceError("artifact_not_found", "Artifact 不存在", status_code=404)
        try:
            approved = await self.repository.approve_artifact(
                artifact_id,
                reviewer=reviewer,
                reason=reason,
                expected_version=artifact["version"],
                expected_archive_sha256=artifact["archive_sha256"],
                idempotency_key=idempotency_key or f"approve:{artifact_id}:{secrets.token_hex(8)}",
            )
        except ArtifactStateError:
            raise
        except ValueError as exc:
            raise ArtifactServiceError(
                getattr(exc, "code", str(exc)), "提交包、审查状态或 CDN 授权已变化", status_code=409
            ) from exc
        if not approved:
            raise ArtifactServiceError("artifact_not_found", "Artifact 不存在", status_code=404)
        return public_artifact(approved)

    async def reject(
        self,
        *,
        artifact_id: str,
        reviewer: Mapping[str, Any],
        reason: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        if not reason:
            raise ArtifactServiceError("reason_required", "拒绝时必须填写原因")
        rejected = await self.repository.decide_artifact(
            artifact_id,
            action="reject",
            target_status=ReviewStatus.REJECTED.value,
            reason=reason,
            reviewer=reviewer,
            idempotency_key=idempotency_key or f"reject:{artifact_id}:{secrets.token_hex(8)}",
        )
        if not rejected:
            raise ArtifactServiceError("artifact_not_found", "Artifact 不存在", status_code=404)
        await self.enqueue_status_event(
            artifact=rejected,
            event_type="artifact_rejected",
            suffix="rejected",
            extra={"reason": reason},
        )
        return public_artifact(rejected)

    async def request_changes(
        self,
        *,
        artifact_id: str,
        reviewer: Mapping[str, Any],
        reason: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        if not reason.strip():
            raise ArtifactServiceError("reason_required", "要求修改时必须填写原因")
        try:
            changed = await self.repository.decide_artifact(
                artifact_id,
                action="request_changes",
                target_status=ReviewStatus.CHANGES_REQUESTED.value,
                reason=reason,
                reviewer=reviewer,
                idempotency_key=(
                    idempotency_key or f"request-changes:{artifact_id}:{secrets.token_hex(8)}"
                ),
            )
        except ArtifactStateError:
            raise
        except ValueError as exc:
            raise ArtifactServiceError(str(exc), "Artifact 状态已变化", status_code=409) from exc
        if not changed:
            raise ArtifactServiceError("artifact_not_found", "Artifact 不存在", status_code=404)
        await self.enqueue_status_event(
            artifact=changed,
            event_type="artifact_changes_requested",
            suffix="changes-requested",
            extra={"reason": reason},
        )
        return public_artifact(changed)

    async def retry_publish(
        self,
        artifact_id: str,
        *,
        reviewer: Mapping[str, Any],
        suppress_email: bool = False,
    ) -> dict[str, Any]:
        try:
            result = await self.repository.retry_publication(
                artifact_id, reviewer=reviewer, suppress_email=suppress_email
            )
        except ValueError as exc:
            raise ArtifactServiceError(
                getattr(exc, "code", str(exc)),
                "没有可重试的发布任务，或原发布授权已变化",
                status_code=409,
            ) from exc
        if result is None:
            raise ArtifactServiceError("artifact_not_found", "Artifact 不存在", status_code=404)
        artifact, job_id = result
        return {"artifact": public_artifact(artifact), "job_id": job_id}

    async def request_revoke(
        self,
        *,
        artifact_id: str,
        reason: str,
        idempotency_key: str,
        reviewer: Mapping[str, Any],
        historical: bool = False,
    ) -> dict[str, Any]:
        if not reason.strip():
            raise ArtifactServiceError("reason_required", "撤回 CDN 版本时必须填写原因")
        artifact = await self.repository.get_artifact(artifact_id)
        if not artifact:
            raise ArtifactServiceError("artifact_not_found", "Artifact 不存在", status_code=404)
        decision_key = idempotency_key or f"revoke:{artifact_id}:{secrets.token_hex(8)}"
        try:
            revoking = await self.repository.request_revoke_artifact(
                artifact_id,
                reason=reason,
                reviewer=reviewer,
                idempotency_key=decision_key,
                historical=historical,
            )
        except ArtifactStateError:
            raise
        except ValueError as exc:
            raise ArtifactServiceError(str(exc), "下架请求状态已变化", status_code=409) from exc
        if not revoking:
            raise ArtifactServiceError("artifact_not_found", "Artifact 不存在", status_code=404)
        return {"artifact": public_artifact(revoking)}

    async def request_stable_risk_revoke(
        self,
        *,
        candidate_artifact_id: str,
        finding_id: str,
        actor: Mapping[str, Any],
        expected_version: int,
        reason: str,
        confirm_affects_current_release: bool,
        idempotency_key: str,
    ) -> dict[str, Any]:
        result = await self.stable_risk.request_revoke(
            candidate_artifact_id=candidate_artifact_id,
            finding_id=finding_id,
            actor=actor,
            expected_version=expected_version,
            reason=reason,
            confirm_affects_current_release=confirm_affects_current_release,
            idempotency_key=idempotency_key,
        )
        return {
            **result,
            "stable_artifact": public_artifact(result["stable_artifact"]),
        }

    async def _artifact_payload(
        self,
        *,
        artifact_id: str,
        plugin: Mapping[str, Any],
        user: Mapping[str, Any],
        quarantine_key: str,
        archive_sha256: str,
        size_bytes: int,
        source_type: str,
        source_ref: str,
        source_commit_sha: str,
        supersedes_artifact_id: str | None,
        github_release: Mapping[str, Any] | None = None,
        source_target: ReviewSource | None = None,
        observed_version: str | None = None,
        review_claim: Mapping[str, Any] | None = None,
        package_version: str | None = None,
    ) -> dict[str, Any]:
        snapshot = {
            "observed_version": (observed_version or package_version)
            if observed_version is not None
            else None,
            "package_version": package_version,
            "normalized_package_version": normalize_version(package_version)
            if package_version
            else None,
            "source_repo": ""
            if plugin.get("hosting_mode") == "zip"
            else normalize_supported_git_repo(str(plugin["repo"])),
            "source_ref": source_ref,
            "source_commit_sha": source_commit_sha,
            "source_target": source_target.as_dict() if source_target else None,
            "archive_sha256": archive_sha256,
            "cdn_generation": cdn_generation(plugin),
        }
        if review_claim and (
            snapshot["source_target"] != review_claim["source_target"]
            or snapshot["normalized_package_version"] != review_claim["requested_version"]
            or snapshot["cdn_generation"] != review_claim["generation"]
            or (
                source_type != "upload"
                and (
                    source_target is None
                    or source_target.repo_external_id != str(review_claim["authorization"]["id"])
                )
            )
        ):
            raise PrecheckError("review_source_conflict", "下载包与领取的送审目标不一致")
        proof = await self._submission_proof(plugin, user)
        return {
            "id": artifact_id,
            "plugin_id": plugin["id"],
            "source_type": source_type,
            "source_repo": ""
            if plugin.get("hosting_mode") == "zip"
            else normalize_supported_git_repo(str(plugin.get("repo") or "")),
            "source_ref": source_ref,
            "source_commit_sha": source_commit_sha,
            "archive_sha256": archive_sha256,
            "size_bytes": size_bytes,
            "quarantine_key": quarantine_key,
            "submitted_by": user.get("id"),
            "submitted_by_snapshot": {
                "review_snapshot": snapshot,
                "repository_authorization": {
                    **proof,
                    "plugin_owner_user_id": str(plugin.get("owner_user_id") or ""),
                }
                if proof
                else None,
                "github_login": user.get("github_login") or "",
                "nickname": user.get("nickname")
                or user.get("name")
                or user.get("internal_username")
                or "",
                **({"github_release": dict(github_release)} if github_release else {}),
            },
            "base_artifact_id": plugin.get("current_artifact_id"),
            "supersedes_artifact_id": supersedes_artifact_id,
        }

    async def _create_artifact(
        self,
        *,
        artifact_id: str,
        plugin: Mapping[str, Any],
        user: Mapping[str, Any],
        quarantine_key: str,
        archive_sha256: str,
        size_bytes: int,
        source_type: str,
        source_ref: str,
        source_commit_sha: str,
        supersedes_artifact_id: str | None,
        github_release: Mapping[str, Any] | None = None,
        source_target: ReviewSource | None = None,
        observed_version: str | None = None,
        review_claim: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            await self._require_cdn_enabled(plugin)
            package_version = None
            if observed_version is not None:
                package_version = await self.quarantine_package_version(
                    quarantine_key,
                    archive_sha256,
                    str(plugin.get("repo") or ""),
                    hosting_mode="zip" if plugin.get("hosting_mode") == "zip" else "git",
                )
                if observed_version and normalize_version(package_version) != normalize_version(
                    observed_version
                ):
                    raise PrecheckError(
                        "review_version_mismatch", "插件包 metadata 版本与送审目标不一致"
                    )
                if github_release:
                    validate_release_version(
                        str(github_release["tag_name"]),
                        package_version=package_version,
                        normalized_package_version=normalize_version(package_version),
                    )
            if (
                source_target
                and source_target.asset_sha256
                and source_target.asset_sha256 != archive_sha256
            ):
                raise PrecheckError("sha256_mismatch", "GitHub Release 附件摘要与下载内容不一致")
            payload = await self._artifact_payload(
                artifact_id=artifact_id,
                plugin=plugin,
                user=user,
                quarantine_key=quarantine_key,
                archive_sha256=archive_sha256,
                size_bytes=size_bytes,
                source_type=source_type,
                source_ref=source_ref,
                source_commit_sha=source_commit_sha,
                supersedes_artifact_id=supersedes_artifact_id,
                github_release=github_release,
                source_target=source_target,
                observed_version=observed_version,
                review_claim=review_claim,
                package_version=package_version,
            )
            artifact = await self.repository.create_artifact(
                payload,
                submission_generation=cdn_generation(plugin),
                review_claim=review_claim,
            )
            if (
                str(artifact["id"]) != artifact_id
                or artifact.get("quarantine_key") != quarantine_key
            ):
                existing_normalized = str(artifact.get("normalized_version") or "")
                if github_release and existing_normalized:
                    validate_release_version(
                        str(github_release["tag_name"]),
                        package_version=str(artifact.get("version") or existing_normalized),
                        normalized_package_version=existing_normalized,
                    )
                if (
                    supersedes_artifact_id
                    and artifact.get("supersedes_artifact_id") != supersedes_artifact_id
                ):
                    raise ArtifactServiceError(
                        ArtifactErrorCode.RESUBMISSION_CONTENT_UNCHANGED.value,
                        "重新提交的插件包内容未变化，请修改后创建新版本",
                        status_code=409,
                    )
                await self._cleanup_or_queue_quarantine(
                    quarantine_key=quarantine_key,
                    expected_sha256=archive_sha256,
                    exclude_artifact_id=artifact_id,
                )
                return public_artifact(artifact)
        except PrecheckError as exc:
            await self._cleanup_or_queue_quarantine(
                quarantine_key=quarantine_key,
                expected_sha256=archive_sha256,
                exclude_artifact_id=artifact_id,
            )
            status = 409 if exc.code == "review_source_conflict" else 400
            raise ArtifactServiceError(exc.code, str(exc), status_code=status) from exc
        except CdnPublicationError as exc:
            await self._cleanup_or_queue_quarantine(
                quarantine_key=quarantine_key,
                expected_sha256=archive_sha256,
                exclude_artifact_id=artifact_id,
            )
            raise ArtifactServiceError(exc.code, "CDN 已关闭或授权已变化", status_code=409) from exc
        except Exception:
            await self._cleanup_or_queue_quarantine(
                quarantine_key=quarantine_key,
                expected_sha256=archive_sha256,
                exclude_artifact_id=artifact_id,
            )
            raise
        return public_artifact(artifact)

    async def _cleanup_or_queue_quarantine(
        self,
        *,
        quarantine_key: str,
        expected_sha256: str,
        exclude_artifact_id: str,
    ) -> None:
        deleted = await cleanup_failed_quarantine_object(
            repository=self.repository,
            storage=self.storage,
            quarantine_key=quarantine_key,
            expected_sha256=expected_sha256,
            exclude_artifact_id=exclude_artifact_id,
        )
        if deleted:
            return
        store = getattr(self.repository, "store", None)
        if store is not None and hasattr(store, "enqueue_zip_cleanup"):
            try:
                await store_call(store, "enqueue_zip_cleanup", quarantine_key)
            except Exception:
                LOGGER.warning(
                    "Failed to enqueue quarantine cleanup retry for %s",
                    quarantine_key,
                    exc_info=True,
                )

    async def quarantine_package_version(
        self,
        key: str,
        archive_sha256: str,
        repo: str,
        *,
        hosting_mode: str = "git",
    ) -> str:
        """Read the package version from the same quarantine bytes that will be reviewed."""
        with tempfile.TemporaryDirectory(prefix="artifact-submission-") as directory:
            path = Path(directory) / "source.zip"
            stored = await self.storage.download_quarantine(key, path)
            if stored.sha256 != archive_sha256:
                raise PrecheckError("sha256_mismatch", "隔离包摘要与下载内容不一致")
            return await asyncio.to_thread(
                read_package_version,
                path,
                expected_repo=repo,
                strict_root=hosting_mode == "zip",
                hosting_mode="zip" if hosting_mode == "zip" else "git",
                max_files=self.max_files,
            )

    async def _submission_proof(
        self, plugin: Mapping[str, Any], user: Mapping[str, Any]
    ) -> dict[str, Any]:
        if plugin.get("hosting_mode") == "zip":
            return {
                "mode": "zip",
                "user_id": str(user.get("id") or ""),
                "acting_user_id": str(user.get("id") or ""),
                "plugin_owner_user_id": str(plugin.get("owner_user_id") or ""),
                "management_grant_id": str(plugin.get("_management_grant_id") or ""),
            }
        proof = dict(user.get("_repository_authorization") or {})
        if not (
            proof.get("mode") == "site_admin"
            and is_admin(user)
            and cdn_whitelist(plugin)
            and proof.get("user_id") == user.get("id") == plugin.get("owner_user_id")
            and proof.get("normalized_repo") == normalize_supported_git_repo(plugin["repo"])
        ):
            return proof
        subscription = await CdnSubscriptions(self.repository.store).get(plugin["id"])
        if not subscription or subscription["generation"] != cdn_generation(plugin):
            return proof
        bound = subscription["authorization"]
        if not matches_whitelist_repository(
            bound, plugin["repo"], user["id"], plugin.get("repo_external_id")
        ):
            return proof
        return {**bound, "mode": "cdn_subscription", "origin": "admin_cdn_submission"}

    async def _require_cdn_enabled(self, plugin: Mapping[str, Any]) -> None:
        store = getattr(self.repository, "store", None)
        current = await store_call(store, "get_plugin", plugin["id"]) if store else plugin
        if (
            not current
            or not cdn_enabled(current)
            or cdn_generation(current) != cdn_generation(plugin)
            or current.get("owner_user_id") != plugin.get("owner_user_id")
            or current.get("repo") != plugin.get("repo")
        ):
            raise ArtifactServiceError(
                "cdn_disabled", "请先在个人界面开启社区源 CDN", status_code=409
            )

    async def _validated_supersedes(
        self,
        plugin: Mapping[str, Any],
        user: Mapping[str, Any],
        supersedes_artifact_id: str,
    ) -> str | None:
        target_id = str(supersedes_artifact_id or "").strip()
        if not target_id:
            return None
        target = await self.repository.get_artifact(target_id)
        if target is None:
            raise ArtifactServiceError(
                ArtifactErrorCode.SUPERSEDED_ARTIFACT_NOT_FOUND.value,
                "被替代的 Artifact 不存在",
                status_code=404,
            )
        if (
            str(target.get("plugin_id") or "") != str(plugin.get("id") or "")
            or str(target.get("review_status") or "") != ReviewStatus.CHANGES_REQUESTED.value
        ):
            raise ArtifactServiceError(
                ArtifactErrorCode.SUPERSEDED_ARTIFACT_INVALID.value,
                "只能重新提交同一插件中已要求修改的版本",
                status_code=409,
            )
        user_id = str(user.get("id") or "")
        owner_id = str(plugin.get("owner_user_id") or "") or str(target.get("owner_user_id") or "")
        if owner_id:
            allowed = is_admin(user) or user_id == owner_id
        else:
            allowed = (
                is_admin(user) or bool(user_id) and user_id == str(target.get("submitted_by") or "")
            )
        if not allowed and user_id:
            store = getattr(self.repository, "store", None)
            allowed = await has_active_plugin_management_grant(store, user, plugin)
        if not user_id or not allowed:
            raise ArtifactServiceError(
                ArtifactErrorCode.SUPERSEDED_ARTIFACT_FORBIDDEN.value,
                "无权重新提交该 Artifact",
                status_code=403,
            )
        return target_id

    async def enqueue_status_event(
        self,
        *,
        artifact: Mapping[str, Any],
        event_type: str,
        suffix: str,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        await self.repository.enqueue_outbox(
            artifact_status_event(artifact, event_type, suffix, extra)
        )


_PUBLIC_ARTIFACT_FIELDS = {
    "id",
    "plugin_id",
    "plugin_name",
    "plugin_repo",
    "version",
    "normalized_version",
    "repo_version",
    "published_version",
    "current_artifact_id",
    "can_retry_publish",
    "source_type",
    "source_repo",
    "source_ref",
    "source_commit_sha",
    "archive_sha256",
    "tree_sha256",
    "size_bytes",
    "review_status",
    "publication_status",
    "risk_level",
    "rejection_code",
    "download_url",
    "submitted_by",
    "owner_user_id",
    "suggested_category",
    "category_confidence",
    "category_reason",
    "policy_version_id",
    "base_artifact_id",
    "supersedes_artifact_id",
    "review_coverage",
    "automated_review_completed_at",
    "created_at",
    "updated_at",
    "reviewed_at",
    "published_at",
    "revoked_at",
}
_PUBLIC_RUN_FIELDS = {
    "id",
    "artifact_id",
    "type",
    "status",
    "attempt",
    "summary",
    "error_code",
    "model",
    "ruleset_version",
    "tool_name",
    "tool_version",
    "policy_version_id",
    "input_sha256",
    "output_sha256",
    "coverage",
    "prompt_version",
    "result_schema_version",
    "astrbot_version",
    "python_version",
    "platform",
    "dependency_snapshot_sha256",
    "queued_at",
    "started_at",
    "completed_at",
    "created_at",
}
_PUBLIC_FINDING_FIELDS = {
    "id",
    "artifact_id",
    "run_id",
    "fingerprint",
    "rule_id",
    "file_path",
    "line_start",
    "line_end",
    "severity",
    "category",
    "message",
    "suggestion",
    "evidence_excerpt",
    "confidence",
    "status",
    "source",
    "deterministic",
    "affects_current_release",
    "version",
    "created_at",
    "status_updated_at",
}
_PUBLIC_DECISION_FIELDS = {
    "id",
    "artifact_id",
    "action",
    "from_status",
    "to_status",
    "reason",
    "reviewer_nickname",
    "policy_version",
    "policy_version_id",
    "source",
    "input_run_ids",
    "input_fingerprints",
    "coverage_sha256",
    "metadata",
    "created_at",
}
_PRIVATE_REPORT_KEYS = {
    "diagnostic_reasons",
    "verification_errors",
    "install_message",
    "smoke_message",
    "api_key",
    "authorization",
    "content_key",
    "credential",
    "credentials",
    "env",
    "endpoint",
    "environment",
    "idempotency_key",
    "log",
    "logs",
    "password",
    "prompt",
    "provider_response",
    "published_key",
    "quarantine_key",
    "raw_result",
    "raw_result_key",
    "request",
    "response",
    "result_key",
    "secret",
    "stderr",
    "stdout",
    "token",
    "url",
    "worker_id",
}
_PRIVATE_REPORT_SUFFIXES = (
    "_api_key",
    "_credential",
    "_endpoint",
    "_key",
    "_password",
    "_secret",
    "_token",
    "_url",
)
_ADVISORY_RUN_TYPES = {
    "decision_model",
    "category",
    "llm_package",
    "llm_file",
    "llm_summary",
    "triage_small_llm",
    "ocr_deep_review",
}


def public_artifact(artifact: Mapping[str, Any]) -> dict[str, Any]:
    result = _pick_fields(artifact, _PUBLIC_ARTIFACT_FIELDS)
    result["published_version"] = result.get("published_version") or ""
    if result.get("normalized_version") and result.get("repo_version"):
        result["matches_repo_version"] = matches_latest_version(artifact)
    if isinstance(result.get("submitted_by_snapshot"), dict):
        result["submitted_by_snapshot"] = {
            key: value
            for key, value in result["submitted_by_snapshot"].items()
            if key != "repository_authorization"
        }
    if (
        result.get("review_status") != ReviewStatus.APPROVED.value
        or result.get("publication_status") != PublicationStatus.PUBLISHED.value
    ):
        result["download_url"] = None
    else:
        result["download_url"] = (
            build_package_download_url(result.get("plugin_id"), result.get("id")) or None
        )
    if "review_coverage" in result:
        result["review_coverage"] = _public_report_value(result["review_coverage"])
    return result


def _review_plugin_metadata(value: object, *, source: str) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    fields = {
        key: value[key].strip()
        for key in ("desc", "author", "repo")
        if isinstance(value.get(key), str)
    }
    return {"source": source, **fields} if any(fields.values()) else None


def _diagnostic_text(value: str) -> str:
    text = redact_llm_text(value, maximum=1000)
    return re.sub(r"(?i)\b\w+://\S+|(?<![\w./])/(?:[\w.-]+/)+\S*", "[已隐藏]", text)


def _review_run_diagnostics(run: Mapping[str, Any]) -> dict[str, Any]:
    """Only expose selected runtime evidence in the administrator's detail view."""
    raw = run.get("raw_result")
    if not isinstance(raw, Mapping):
        return {}
    evidence = raw.get("evidence", raw)
    if not isinstance(evidence, Mapping):
        return {}
    meta = evidence.get("meta")
    coverage = run.get("coverage") or {}
    diagnostics: dict[str, Any] = {}
    for source, keys in (
        (raw, ("verification_errors", "reason_codes")),
        (coverage, ("diagnostic_reasons", "config_warnings")),
        (evidence, ("install_message", "smoke_message", "resolved_python_version")),
        (
            meta,
            (
                "error_type",
                "config_state",
                "route",
                "cleanup",
                "resolution_error",
                "max_tokens_budget",
                "plugin_dependencies",
                "dependency_changes",
                "http_status",
            ),
        ),
    ):
        if not isinstance(source, Mapping):
            continue
        for key in keys:
            value = source.get(key)
            if isinstance(value, str) and value:
                diagnostics[key] = _diagnostic_text(value)
            elif isinstance(value, int):
                diagnostics[key] = value
            elif isinstance(value, (list, tuple)) and value:
                diagnostics[key] = [_diagnostic_text(v) for v in value[:50] if isinstance(v, str)]
    return diagnostics


def public_review_run(
    run: Mapping[str, Any], *, include_diagnostics: bool = False
) -> dict[str, Any]:
    result = _pick_fields(run, _PUBLIC_RUN_FIELDS)
    for key in (
        "summary",
        "error_code",
        "model",
        "ruleset_version",
        "tool_name",
        "tool_version",
        "input_sha256",
        "output_sha256",
        "prompt_version",
        "result_schema_version",
        "astrbot_version",
        "python_version",
        "platform",
        "dependency_snapshot_sha256",
    ):
        result[key] = str(result.get(key) or "")
    coverage = _public_report_value(result.get("coverage") or {})
    result["coverage"] = coverage
    if include_diagnostics:
        result["diagnostics"] = _review_run_diagnostics(run)
    advisory = str(run.get("type") or "") in _ADVISORY_RUN_TYPES
    result["advisory"] = advisory
    result["label"] = "自动审查建议" if advisory else "确定性检查"
    if run.get("tool_name") == SHADOW_TOOL or (
        isinstance(coverage, Mapping) and coverage.get("stage_name") == SHADOW_STAGE
    ):
        result["advisory"] = True
        result["label"] = "影子检查（不参与审核）"
    if str(run.get("type") or "") == "pyright_typecheck":
        result["advisory"] = True
        result["label"] = "静态类型侧照（不参与审核）"
    return result


def public_review_finding(finding: Mapping[str, Any]) -> dict[str, Any]:
    result = _pick_fields(finding, _PUBLIC_FINDING_FIELDS)
    metadata = finding.get("metadata")
    advisory = (
        not bool(finding.get("deterministic", True))
        or str(finding.get("source") or "") == "llm"
        or (isinstance(metadata, Mapping) and metadata.get("advisory_side_check") is True)
    )
    public_metadata: dict[str, Any] = {}
    if isinstance(metadata, Mapping):
        check_id = metadata.get("check_id")
        if isinstance(check_id, str) and check_id:
            public_metadata["check_id"] = check_id
        origin = metadata.get("origin")
        if origin in {"framework", "plugin"}:
            public_metadata["origin"] = origin
        if metadata.get("framework_baseline") is True:
            public_metadata["framework_baseline"] = True
        if metadata.get("advisory_side_check") is True:
            public_metadata["advisory_side_check"] = True
    result["metadata"] = public_metadata
    result["advisory"] = advisory
    result["label"] = "自动审查建议" if advisory else "确定性检查"
    return result


def public_review_decision(decision: Mapping[str, Any]) -> dict[str, Any]:
    result = _pick_fields(decision, _PUBLIC_DECISION_FIELDS)
    result["metadata"] = _public_report_value(result.get("metadata") or {})
    return result


def _pick_fields(value: Mapping[str, Any], fields: set[str]) -> dict[str, Any]:
    return {key: item for key, item in value.items() if key in fields}


def _public_report_value(value: Any, *, depth: int = 0) -> Any:
    if depth >= 8:
        return None
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            normalized = str(key).strip().lower()
            if normalized in _PRIVATE_REPORT_KEYS or normalized.endswith(_PRIVATE_REPORT_SUFFIXES):
                continue
            result[str(key)] = _public_report_value(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_public_report_value(item, depth=depth + 1) for item in value]
    if isinstance(value, Decimal):
        return float(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
