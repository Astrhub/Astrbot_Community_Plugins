from __future__ import annotations

import asyncio
import logging
import secrets
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from .advisory import (
    DependencyAdvisoryProvider,
    UnavailableDependencyAdvisoryProvider,
)
from .category import CategoryProvider, CategorySuggestionService, UnavailableCategoryProvider
from .diff import DIFF_TOOL_VERSION, ArtifactDiffService
from .import_graph import IMPORT_GRAPH_TOOL_VERSION, ImportGraphService
from .file_review import FileReviewService
from .archive import (
    ArchivePrechecker,
    PrecheckError,
    github_repo_name,
)
from ..cdn import CdnPublicationError, check_publication_cdn
from .metadata_runtime import INDEX_FAILURE_TTL, SHADOW_STAGE
from .models import JobType, PublicationStatus, ReviewStatus
from .malware import (
    ClamAvScanner,
    UnavailableClamAvScanner,
    UnavailableYaraScanner,
    YaraScanner,
)
from .notifications import ArtifactNotificationDispatcher
from .orchestration import ReviewOrchestrator, StageToolSnapshot, review_run_type_for_job
from .policy import ReviewPolicyStage
from .repository import ArtifactRepository
from .publication import check_publish_payload
from .publication_authorization import PublicationAuthorizationClient, PublicationAuthorizationError
from .runtime_dispatch import RuntimeDispatchController
from .stages import (
    CategoryStage,
    ClamAvStage,
    DiffGraphStage,
    DependencyStage,
    LlmFileStage,
    LlmPackageStage,
    LlmSummaryStage,
    PrecheckStage,
    ReviewStage,
    StageContext,
    StageOutcome,
    StageOutcomeKind,
    StaticScanStage,
    YaraStage,
    RoutingStage,
    RuntimeCollectStage,
    RuntimeDispatchStage,
)
from .static_scan import StaticScanner
from .summary_review import SummaryReviewService
from .whitelist import (
    WhitelistPublicationError,
    check_verified_repository,
    check_whitelist_approval,
    inspect_whitelist_archive,
)
from .structured_llm import StructuredLlmProvider, UnavailableStructuredLlmProvider
from .package_review import PackageReviewService
from .storage import (
    ArtifactStorage,
    ArtifactStorageError,
    build_published_key,
)

LOGGER = logging.getLogger(__name__)
ARTIFACT_WORKER_VERSION = "artifact-worker-v1"
_LEASE_PRESERVING_REVIEW_JOBS = {
    JobType.RUNTIME_DISPATCH.value,
    JobType.RUNTIME_COLLECT.value,
}


class JobExecutionError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class ArtifactJobRunner:
    def __init__(
        self,
        *,
        repository: ArtifactRepository,
        storage: ArtifactStorage,
        prechecker: ArchivePrechecker,
        scanner: StaticScanner,
        worker_id: str,
        lease_seconds: int,
        poll_seconds: int,
        notification_dispatcher: ArtifactNotificationDispatcher | None = None,
        advanced_review_enabled: bool = False,
        review_stages: Mapping[str, ReviewStage] | None = None,
        review_orchestrator: ReviewOrchestrator | None = None,
        category_provider: CategoryProvider | None = None,
        category_provider_config_ref: str = "config:llm-default",
        llm_provider: StructuredLlmProvider | None = None,
        llm_provider_config_ref: str = "config:llm-default",
        llm_retry_delay_seconds: float = 0.25,
        clamav_scanner: ClamAvScanner | None = None,
        yara_scanner: YaraScanner | None = None,
        runtime_controller: RuntimeDispatchController | None = None,
        runtime_image_digest: str = "",
        runtime_result_storage: object | None = None,
        dependency_provider: DependencyAdvisoryProvider | None = None,
        publication_authorizer: PublicationAuthorizationClient | None = None,
        storage_refresh: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.repository = repository
        self.publication_authorizer = publication_authorizer
        self.storage_refresh = storage_refresh
        self.storage = storage
        self.prechecker = prechecker
        self.scanner = scanner
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds
        self.notification_dispatcher = notification_dispatcher
        self.advanced_review_enabled = advanced_review_enabled
        self.category_provider = category_provider or UnavailableCategoryProvider()
        self.llm_provider = llm_provider or UnavailableStructuredLlmProvider()
        self.clamav_scanner = clamav_scanner or UnavailableClamAvScanner()
        self.yara_scanner = yara_scanner or UnavailableYaraScanner()
        self.runtime_controller = runtime_controller
        self.runtime_result_storage = runtime_result_storage
        self.dependency_provider = dependency_provider or UnavailableDependencyAdvisoryProvider()
        self._llm_ready = llm_provider is not None
        self._heartbeat_ttl_seconds = max(
            30,
            min(3600, max(lease_seconds, poll_seconds * 6)),
        )
        self._heartbeat_capacity = 1
        self._active_jobs = 0
        runtime_stage = RuntimeDispatchStage(
            runtime_controller,
            image_digest=runtime_image_digest,
        )
        tool_snapshots: dict[ReviewPolicyStage, StageToolSnapshot] = {}
        tool_snapshots[ReviewPolicyStage.DIFF] = StageToolSnapshot(DIFF_TOOL_VERSION)
        tool_snapshots[ReviewPolicyStage.IMPORT_GRAPH] = StageToolSnapshot(
            IMPORT_GRAPH_TOOL_VERSION
        )
        if category_provider is not None:
            tool_snapshots[ReviewPolicyStage.CATEGORY] = StageToolSnapshot(
                category_provider.version
            )
        if llm_provider is not None:
            for stage in (
                ReviewPolicyStage.LLM_PACKAGE,
                ReviewPolicyStage.LLM_FILE,
                ReviewPolicyStage.LLM_SUMMARY,
            ):
                tool_snapshots[stage] = StageToolSnapshot(llm_provider.version)
        if clamav_scanner is not None:
            tool_snapshots[ReviewPolicyStage.CLAMAV] = StageToolSnapshot(
                self.clamav_scanner.version,
                ready=self.clamav_scanner.ready,
                reason=self.clamav_scanner.unavailable_reason,
            )
        if yara_scanner is not None:
            tool_snapshots[ReviewPolicyStage.YARA] = StageToolSnapshot(
                self.yara_scanner.version,
                ready=self.yara_scanner.ready,
                reason=self.yara_scanner.unavailable_reason,
            )
        runtime_ready = runtime_controller is not None and runtime_image_digest.startswith(
            "sha256:"
        )
        tool_snapshots[ReviewPolicyStage.RUNTIME] = StageToolSnapshot(
            runtime_stage.version,
            ready=runtime_ready,
            reason="" if runtime_ready else "runtime_runner_unavailable",
        )
        dependency_ready = self.dependency_provider.ready and runtime_result_storage is not None
        tool_snapshots[ReviewPolicyStage.DEPENDENCY] = StageToolSnapshot(
            self.dependency_provider.version,
            ready=dependency_ready,
            reason=(
                ""
                if dependency_ready
                else self.dependency_provider.unavailable_reason
                or "dependency_runtime_evidence_unavailable"
            ),
        )
        self.review_orchestrator = review_orchestrator or ReviewOrchestrator(
            repository,
            tool_snapshots=tool_snapshots,
        )
        self._stopping = asyncio.Event()
        default_stages: list[ReviewStage] = [
            PrecheckStage(
                advanced_review_enabled=advanced_review_enabled, image_digest=runtime_image_digest
            ),
            StaticScanStage(advanced_review_enabled=advanced_review_enabled),
            DiffGraphStage(ArtifactDiffService(), ImportGraphService()),
            ClamAvStage(self.clamav_scanner),
            YaraStage(self.yara_scanner),
            runtime_stage,
            RuntimeCollectStage(runtime_controller),
            DependencyStage(self.dependency_provider, runtime_result_storage),
            RoutingStage(),
        ]
        default_stages.append(
            CategoryStage(
                CategorySuggestionService(self.category_provider),
                provider_config_ref=category_provider_config_ref,
            )
        )
        default_stages.append(
            LlmPackageStage(
                PackageReviewService(
                    self.llm_provider,
                    retry_delay_seconds=llm_retry_delay_seconds,
                ),
                provider_config_ref=llm_provider_config_ref,
            )
        )
        default_stages.append(
            LlmFileStage(
                FileReviewService(
                    self.llm_provider,
                    retry_delay_seconds=llm_retry_delay_seconds,
                ),
                provider_config_ref=llm_provider_config_ref,
            )
        )
        default_stages.append(
            LlmSummaryStage(
                SummaryReviewService(
                    self.llm_provider,
                    retry_delay_seconds=llm_retry_delay_seconds,
                ),
                provider_config_ref=llm_provider_config_ref,
            )
        )
        self._review_stages = (
            dict(review_stages)
            if review_stages is not None
            else {stage.job_type: stage for stage in default_stages}
        )
        self._stage_tools: Mapping[str, object] = {
            "prechecker": prechecker,
            "scanner": scanner,
        }
        self._handlers: dict[str, Callable[[Mapping[str, Any]], Awaitable[None]]] = {
            **{job_type: self._run_review_stage for job_type in self._review_stages},
            JobType.PUBLISH.value: self._run_publish,
            JobType.REVOKE.value: self._run_revoke,
            JobType.CLEANUP_ORPHAN.value: self._run_cleanup_orphan,
        }

    def stop(self) -> None:
        self._stopping.set()

    async def close(self) -> None:
        closed: set[int] = set()
        for provider in (
            self.category_provider,
            self.llm_provider,
            self.clamav_scanner,
            self.yara_scanner,
            self.dependency_provider,
        ):
            if id(provider) in closed:
                continue
            closed.add(id(provider))
            close = getattr(provider, "close", None)
            if close is not None:
                result = close()
                if hasattr(result, "__await__"):
                    await result

    async def run_forever(self) -> None:
        while not self._stopping.is_set():
            handled = await self.run_once(limit=4)
            if handled:
                continue
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self.poll_seconds)

    async def run_once(self, *, limit: int = 1) -> int:
        self._heartbeat_capacity = max(1, int(limit))
        await self._publish_worker_heartbeat(capacity=limit)
        if self.storage_refresh is not None:
            try:
                await self.storage_refresh()
            except Exception as exc:
                LOGGER.warning("Artifact storage refresh failed; leaving jobs unclaimed: %s", exc)
                return 0
        jobs = await self.repository.claim_jobs(
            self.worker_id,
            limit,
            self.lease_seconds,
        )
        self._active_jobs = len(jobs)
        try:
            for job in jobs:
                await self._execute(job)
            delivered = 0
            if self.notification_dispatcher is not None:
                delivered = await self.notification_dispatcher.run_once(limit=10)
            return len(jobs) if jobs else delivered
        finally:
            self._active_jobs = 0
            await self._publish_worker_heartbeat(capacity=limit)

    def rebind_store(self, store: Any) -> None:
        if self.notification_dispatcher is not None:
            self.notification_dispatcher.rebind_store(store)

    def configure_advanced_review(self, enabled: bool) -> None:
        self.advanced_review_enabled = bool(enabled)
        for stage in self._review_stages.values():
            if hasattr(stage, "advanced_review_enabled"):
                stage.advanced_review_enabled = bool(enabled)

    def heartbeat_components(self) -> dict[str, dict[str, object]]:
        yara_ruleset = getattr(self.yara_scanner, "ruleset", None)
        dependency_snapshot = getattr(self.dependency_provider, "snapshot", None)
        generated_at = str(getattr(dependency_snapshot, "generated_at", "") or "")
        return {
            "artifact_worker": _heartbeat_component(
                ready=True,
                version=ARTIFACT_WORKER_VERSION,
            ),
            "llm": _heartbeat_component(
                ready=self._llm_ready,
                version=str(getattr(self.llm_provider, "version", "") or ""),
                reason="" if self._llm_ready else "llm_tool_not_configured",
            ),
            "clamav": _heartbeat_component(
                ready=bool(getattr(self.clamav_scanner, "ready", False)),
                version=str(getattr(self.clamav_scanner, "version", "") or ""),
                reason=str(
                    getattr(self.clamav_scanner, "unavailable_reason", "")
                    or (
                        "" if getattr(self.clamav_scanner, "ready", False) else "clamav_unavailable"
                    )
                ),
                data_updated_at=getattr(self.clamav_scanner, "database_time", ""),
            ),
            "yara": _heartbeat_component(
                ready=bool(getattr(self.yara_scanner, "ready", False)),
                version=str(getattr(self.yara_scanner, "version", "") or ""),
                reason=str(
                    getattr(self.yara_scanner, "unavailable_reason", "")
                    or ("" if getattr(self.yara_scanner, "ready", False) else "yara_unavailable")
                ),
                data_updated_at=getattr(yara_ruleset, "activated_at", ""),
            ),
            "dependency": _heartbeat_component(
                ready=bool(getattr(self.dependency_provider, "ready", False))
                and self.runtime_result_storage is not None,
                version=str(getattr(self.dependency_provider, "version", "") or ""),
                reason=str(
                    getattr(self.dependency_provider, "unavailable_reason", "")
                    or (
                        "dependency_runtime_evidence_unavailable"
                        if self.runtime_result_storage is None
                        else ""
                    )
                ),
                data_updated_at=generated_at,
            ),
        }

    async def _publish_worker_heartbeat(self, *, capacity: int) -> None:
        publish = getattr(self.repository, "upsert_review_worker_heartbeat", None)
        if publish is None:
            return
        try:
            refresh = getattr(self.clamav_scanner, "refresh_health", None)
            if refresh is not None:
                await refresh()
            await publish(
                worker_kind="artifact_worker",
                worker_id=self.worker_id,
                components=self.heartbeat_components(),
                ttl_seconds=self._heartbeat_ttl_seconds,
                capacity=max(1, int(capacity)),
                active_count=min(self._active_jobs, max(1, int(capacity))),
            )
        except Exception as exc:
            LOGGER.warning("Artifact worker heartbeat failed: %s", type(exc).__name__)

    async def _execute(self, job: Mapping[str, Any]) -> None:
        job_id = str(job["id"])
        handler = self._handlers.get(str(job.get("type") or ""))
        if not handler:
            await self.repository.fail_job(
                job_id,
                self.worker_id,
                error_code="unsupported_job_type",
                error_message="Unsupported artifact job type",
                retry=False,
            )
            return

        heartbeat_stop = asyncio.Event()
        heartbeat = asyncio.create_task(self._renew_lease(job_id, heartbeat_stop))
        try:
            await handler(job)
        except Exception as exc:
            code, retry = _job_failure(exc)
            if not isinstance(exc, (JobExecutionError, ArtifactStorageError)):
                LOGGER.exception("Artifact job %s failed", job_id)
            await self._fail_job(job, code, exc, retry=retry)
        else:
            await self.repository.complete_job(job_id, self.worker_id)
        finally:
            heartbeat_stop.set()
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat

    async def _fail_job(
        self,
        job: Mapping[str, Any],
        error_code: str,
        error: Exception,
        *,
        retry: bool,
    ) -> None:
        attempts = int(job.get("attempts") or 1)
        will_retry = retry and attempts < int(job.get("max_attempts") or 1)
        await self._record_stage_failure(job, error_code, error, will_retry=will_retry)
        await self.repository.fail_job(
            str(job["id"]),
            self.worker_id,
            error_code=error_code,
            error_message=_safe_error(error),
            retry=retry,
            retry_delay_seconds=(
                max(INDEX_FAILURE_TTL, _retry_delay(attempts))
                if error_code == "pypi_directory_unavailable"
                else _retry_delay(attempts)
            ),
        )

    async def _record_stage_failure(
        self,
        job: Mapping[str, Any],
        error_code: str,
        error: Exception,
        *,
        will_retry: bool,
    ) -> None:
        artifact_id = str(job.get("artifact_id") or "")
        job_type = str(job.get("type") or "")
        if not artifact_id:
            return
        run_type = review_run_type_for_job(job)
        if run_type:
            run_id = ""
            if job_type in _LEASE_PRESERVING_REVIEW_JOBS:
                if will_retry:
                    return
                run_id = await self._runtime_run_id_for_job(job)
            if run_id:
                await self.repository.fail_open_review_runs(
                    artifact_id,
                    run_type,
                    error_code=error_code,
                    summary=_safe_error(error),
                    run_id=run_id,
                )
            elif job_type not in _LEASE_PRESERVING_REVIEW_JOBS:
                await self.repository.fail_open_review_runs(
                    artifact_id,
                    run_type,
                    error_code=error_code,
                    summary=_safe_error(error),
                )
            if will_retry:
                return
            if job.get("stage_name") == SHADOW_STAGE:
                return
            artifact = await self.repository.get_artifact(artifact_id)
            if artifact and artifact["review_status"] in {
                ReviewStatus.PRECHECKING.value,
                ReviewStatus.SCANNING.value,
            }:
                failed = await self.repository.transition_review_status(
                    artifact_id,
                    ReviewStatus.PROCESSING_FAILED.value,
                    rejection_code=error_code,
                )
                if failed:
                    await self._status_event(
                        failed,
                        "artifact_processing_failed",
                        f"processing-failed:{error_code}",
                        {"code": error_code},
                    )
            return
        if job_type == JobType.PUBLISH.value:
            artifact = await self.repository.get_artifact(artifact_id)
            if (
                artifact
                and not will_retry
                and artifact["review_status"] == ReviewStatus.QUARANTINED.value
                and job.get("idempotency_key") == f"cdn-whitelist-publish:{artifact_id}"
                and error_code in {"review_policy_unavailable", "quarantine_object_missing"}
            ):
                payload = job["payload"]
                try:
                    await self.repository.prepare_whitelist_publication(
                        artifact,
                        None,
                        expected_repo_version=payload["expected_repo_version"],
                        expected_cdn_generation=payload["cdn_generation"],
                    )
                except CdnPublicationError:
                    LOGGER.info(
                        "CDN consent changed before whitelist fallback: artifact=%s", artifact_id
                    )
            return
        if job_type == JobType.REVOKE.value and not will_retry:
            artifact = await self.repository.get_artifact(artifact_id)
            if artifact and artifact["publication_status"] == PublicationStatus.REVOKING.value:
                failed = await self.repository.transition_publication_status(
                    artifact_id, PublicationStatus.REVOKE_FAILED.value, expected_status="revoking"
                )
                if failed:
                    extra = _revoke_event_extra(job.get("payload"))
                    extra["code"] = error_code
                    await self._status_event(
                        failed,
                        "artifact_revoke_failed",
                        f"revoke-failed:{error_code}",
                        extra,
                    )

    async def _runtime_run_id_for_job(self, job: Mapping[str, Any]) -> str:
        artifact_id = str(job.get("artifact_id") or "")
        policy_version_id = str(job.get("policy_version_id") or "")
        payload = job.get("payload") if isinstance(job.get("payload"), Mapping) else {}
        explicit_run_id = str(job.get("run_id") or payload.get("run_id") or "")
        stage_name = str(job.get("stage_name") or payload.get("stage_name") or "")
        target = payload.get("target") if isinstance(payload.get("target"), Mapping) else {}
        runs = await self.repository.list_review_runs(artifact_id, include_shadow=True)
        matches = []
        for run in runs:
            coverage = run.get("coverage") if isinstance(run.get("coverage"), Mapping) else {}
            if (
                run.get("type") != "runtime"
                or run.get("status") not in {"queued", "running"}
                or str(run.get("policy_version_id") or "") != policy_version_id
                or (explicit_run_id and str(run.get("id") or "") != explicit_run_id)
                or (stage_name and str(coverage.get("stage_name") or "") != stage_name)
                or (
                    target
                    and (
                        str(run.get("astrbot_version") or "") != str(target.get("astrbot") or "")
                        or str(run.get("python_version") or "") != str(target.get("python") or "")
                    )
                )
            ):
                continue
            matches.append(str(run["id"]))
        return matches[0] if len(matches) == 1 else ""

    async def _renew_lease(self, job_id: str, stop: asyncio.Event) -> None:
        interval = max(10, self.lease_seconds // 3)
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                await self._publish_worker_heartbeat(capacity=self._heartbeat_capacity)
                if not await self.repository.renew_job_lease(
                    job_id, self.worker_id, self.lease_seconds
                ):
                    return

    async def _run_review_stage(self, job: Mapping[str, Any]) -> None:
        job_type = str(job.get("type") or "")
        stage = self._review_stages.get(job_type)
        if stage is None:
            raise JobExecutionError(
                "unsupported_review_stage",
                "Unsupported artifact review stage",
                retryable=False,
            )
        if int(job.get("attempts") or 1) > 1 and job_type not in _LEASE_PRESERVING_REVIEW_JOBS:
            run_type = review_run_type_for_job(job)
            if run_type:
                await self.repository.fail_open_review_runs(
                    str(job.get("artifact_id") or ""),
                    run_type,
                    error_code="stage_worker_recovered",
                    summary="Previous stage attempt lost its worker lease",
                )
        artifact = await self._artifact_for_job(job)
        shadow = job.get("stage_name") == SHADOW_STAGE
        if artifact["review_status"] == "withdrawn" or (
            not shadow
            and artifact["review_status"] in {"approved", "rejected", "changes_requested"}
        ):
            return
        policy = None
        policy_version_id = str(artifact.get("policy_version_id") or "")
        if policy_version_id:
            policy = await self.repository.get_review_policy(policy_version_id)
        context = StageContext.create(
            job=job,
            artifact=artifact,
            policy=policy,
            repository=self.repository,
            storage=self.storage,
            tools=self._stage_tools,
            logger=LOGGER,
        )
        try:
            outcome = await stage.execute(context)
            if not shadow:
                await self._emit_review_stage_notification(job, artifact, outcome)
                if self.advanced_review_enabled and outcome.completes_job:
                    await self.review_orchestrator.reconcile(str(artifact["id"]))
        except ArtifactStorageError as exc:
            if exc.code in {"quarantine_object_missing"}:
                outcome = StageOutcome.retryable_failure(exc.code, _safe_error(exc))
            else:
                outcome = StageOutcome.terminal_failure(exc.code, _safe_error(exc))
        except Exception as exc:
            LOGGER.exception(
                "Artifact review stage %s failed for artifact %s",
                job_type,
                artifact["id"],
            )
            outcome = StageOutcome.retryable_failure("artifact_job_failed", _safe_error(exc))

        LOGGER.info(
            "Artifact review stage finished: artifact=%s stage=%s outcome=%s",
            artifact["id"],
            job_type,
            outcome.kind.value,
        )
        if outcome.completes_job:
            return
        raise JobExecutionError(
            outcome.error_code or "artifact_stage_failed",
            outcome.summary,
            retryable=outcome.retryable,
        )

    async def _emit_review_stage_notification(
        self,
        job: Mapping[str, Any],
        artifact: Mapping[str, Any],
        outcome: StageOutcome,
    ) -> None:
        job_type = str(job.get("type") or "")
        event_type = ""
        recipient_user_id: Any = artifact.get("submitted_by")
        if job_type in {JobType.RUNTIME_DISPATCH.value, JobType.RUNTIME_COLLECT.value} and (
            outcome.kind in {StageOutcomeKind.BLOCKED, StageOutcomeKind.DEGRADED}
        ):
            event_type = "artifact_runtime_failed"
        elif job_type == JobType.DEPENDENCY_SCAN.value and outcome.kind in {
            StageOutcomeKind.BLOCKED,
            StageOutcomeKind.DEGRADED,
        }:
            event_type = "artifact_dependency_failed"
        elif (
            job_type
            in {
                JobType.DIFF_GRAPH.value,
                JobType.CATEGORY.value,
                JobType.LLM_PACKAGE.value,
                JobType.LLM_FILE.value,
                JobType.LLM_SUMMARY.value,
            }
            and outcome.kind is StageOutcomeKind.DEGRADED
        ):
            event_type = "artifact_review_tool_degraded"
            recipient_user_id = None
        if not event_type:
            return
        await self.repository.enqueue_outbox(
            {
                "event_type": event_type,
                "aggregate_type": "artifact",
                "aggregate_id": artifact["id"],
                "recipient_user_id": recipient_user_id,
                "payload": {
                    "artifact_id": artifact["id"],
                    "plugin_id": artifact["plugin_id"],
                    "stage": job_type,
                    "outcome": outcome.kind.value,
                    "code": outcome.error_code,
                },
                "dedupe_key": (
                    f"artifact:{artifact['id']}:stage-alert:{job['id']}:{outcome.kind.value}"
                ),
            }
        )

    async def _run_publish(self, job: Mapping[str, Any]) -> None:
        artifact = await self._artifact_for_job(job, publication=True)
        payload = job.get("payload") or {}
        if (
            artifact["review_status"] == ReviewStatus.APPROVED.value
            and artifact["publication_status"] in {"unpublished", "publish_failed"}
            and (not payload.get("inspect_whitelist_archive") or artifact.get("whitelist_approval"))
        ):
            await self.repository.transition_publication_status(artifact["id"], "publishing")
            artifact["publication_status"] = "publishing"
        try:
            await self._publish_package(job, artifact)
        except Exception as exc:
            if isinstance(exc, ValueError):
                error = JobExecutionError(getattr(exc, "code", str(exc)), str(exc), retryable=False)
                await self._mark_publish_failed(artifact, error, job)
                raise error from exc
            await self._mark_publish_failed(artifact, exc, job)
            raise

    async def _publish_package(self, job: Mapping[str, Any], artifact: Mapping[str, Any]) -> None:
        payload = job.get("payload") or {}
        initial = payload.get("inspect_whitelist_archive") is True
        audit = artifact.get("whitelist_approval")
        if initial and job.get("idempotency_key") != f"cdn-whitelist-publish:{artifact['id']}":
            raise JobExecutionError(
                "invalid_whitelist_job", "白名单发布作业不匹配", retryable=False
            )
        if initial and artifact["review_status"] != ReviewStatus.QUARANTINED.value and not audit:
            return
        if not (initial or audit) or (
            artifact["publication_status"] == PublicationStatus.PUBLISHED.value
        ):
            await self._publish_approved(job, artifact)
            return

        generation = int(payload.get("cdn_generation") or 0)
        repo_version = str(payload.get("expected_repo_version") or "")
        try:
            check_publication_cdn(artifact, generation)
            if audit:
                check_whitelist_approval(artifact)
            elif not artifact.get("whitelist_identity"):
                await self.repository.prepare_whitelist_publication(
                    artifact,
                    None,
                    expected_repo_version=repo_version,
                    expected_cdn_generation=generation,
                )
                return
            if self.advanced_review_enabled and not audit:
                snapshot = await self.repository.snapshot_active_review_policy(artifact["id"])
                policy_id = (snapshot or {}).get("policy_version_id")
                if not policy_id or not await self.repository.get_review_policy(policy_id):
                    raise JobExecutionError(
                        "review_policy_unavailable", "没有可用的审查策略快照", retryable=True
                    )
                artifact = {**artifact, "policy_version_id": policy_id}
            with tempfile.TemporaryDirectory(prefix="artifact-publish-") as directory:
                path = Path(directory) / "source.zip"
                await self.storage.download_quarantine(artifact["quarantine_key"], path)
                try:
                    if (
                        "archive_sha256" in payload
                        and payload["archive_sha256"] != artifact["archive_sha256"]
                    ):
                        raise PrecheckError(
                            "sha256_mismatch", "提交记录与白名单任务固定的包摘要不一致"
                        )
                    inspection = await asyncio.to_thread(
                        inspect_whitelist_archive, self.prechecker, path, artifact, repo_version
                    )
                except PrecheckError as exc:
                    if not audit:
                        await self._reject_whitelist_package(artifact, exc)
                    raise JobExecutionError(exc.code, str(exc), retryable=False) from exc
                if not audit:
                    try:
                        approved = await self.repository.prepare_whitelist_publication(
                            artifact,
                            inspection,
                            expected_repo_version=repo_version,
                            expected_cdn_generation=generation,
                        )
                    except ValueError as exc:
                        code = getattr(exc, "code", str(exc))
                        if code == "review_target_unconfirmed":
                            await self.repository.prepare_whitelist_publication(
                                artifact,
                                None,
                                expected_repo_version=repo_version,
                                expected_cdn_generation=generation,
                            )
                            return
                        if code not in {
                            "review_target_changed",
                            "approved_version_conflict",
                            "published_version_conflict",
                        }:
                            raise
                        await self._reject_whitelist_package(
                            artifact, PrecheckError(code, "此版本已选定其他发布包")
                        )
                        raise JobExecutionError(
                            code, "此版本已选定其他发布包", retryable=False
                        ) from exc
                    if not approved:
                        return
                current = await self._artifact_for_job(job, publication=True)
                if (
                    not current.get("whitelist_approval")
                    or current["archive_sha256"] != artifact["archive_sha256"]
                    or current["size_bytes"] != artifact["size_bytes"]
                    or current["tree_sha256"] != inspection.tree_sha256
                    or current["version"] != inspection.version
                    or current["normalized_version"] != inspection.normalized_version
                ):
                    raise JobExecutionError(
                        "artifact_identity_changed", "核准包已变化", retryable=False
                    )
                check_whitelist_approval(current)
                await self._publish_approved(job, current, verified_archive=path)
        except (CdnPublicationError, WhitelistPublicationError) as exc:
            raise JobExecutionError(exc.code, str(exc), retryable=False) from exc

    async def _reject_whitelist_package(
        self, artifact: Mapping[str, Any], error: PrecheckError
    ) -> None:
        risk = "high"
        if error.code in {"path_traversal", "zip_bomb_suspected"}:
            risk = "critical"
        elif error.code in {
            "review_target_changed",
            "approved_version_conflict",
            "published_version_conflict",
        }:
            risk = "none"
        rejected = await self.repository.decide_artifact(
            artifact["id"],
            action="auto_reject",
            target_status=ReviewStatus.REJECTED.value,
            reason=str(error),
            reviewer=None,
            source="system",
            idempotency_key=f"whitelist-package-reject:{artifact['id']}",
            rejection_code=error.code,
            risk_level=risk,
        )
        if rejected:
            await self._status_event(
                rejected, "artifact_rejected", "rejected", {"code": error.code}
            )

    async def _publish_approved(
        self,
        job: Mapping[str, Any],
        artifact: Mapping[str, Any],
        *,
        verified_archive: Path | None = None,
    ) -> None:
        artifact = {
            **artifact,
            "suppress_email": (job.get("payload") or {}).get("suppress_email") is True,
        }
        expected_cdn_generation = int((job.get("payload") or {}).get("cdn_generation") or 0)
        if artifact["review_status"] != ReviewStatus.APPROVED.value:
            raise JobExecutionError(
                "artifact_not_approved", "Artifact is not approved", retryable=False
            )
        current_publication = str(artifact["publication_status"])
        payload = job.get("payload") or {}
        check_publish_payload(artifact, payload)
        if artifact.get("approval_payload") is not None:
            check_publish_payload(artifact, artifact["approval_payload"])
        try:
            published_key = build_published_key(
                author_id=str(artifact.get("owner_user_id") or ""),
                repo_name=github_repo_name(str(artifact["source_repo"])),
                version=str(artifact["version"]),
                plugin_name=str(artifact.get("plugin_name") or artifact["plugin_id"]),
                suffix=str(artifact["path_suffix"]),
            )
        except (ArtifactStorageError, PrecheckError) as exc:
            code = getattr(exc, "code", "published_key_invalid")
            raise JobExecutionError(code, str(exc), retryable=False) from exc
        if current_publication == PublicationStatus.PUBLISHED.value:
            if str(artifact.get("published_key") or "") != published_key:
                raise JobExecutionError(
                    "published_key_changed",
                    "Published artifact points to a different object",
                    retryable=False,
                )
            existing = await self.storage.stat_published(published_key)
            if (
                existing is None
                or existing.sha256 != str(artifact["archive_sha256"])
                or existing.size_bytes != int(artifact["size_bytes"])
            ):
                raise JobExecutionError(
                    "published_object_inconsistent",
                    "Published object is missing or does not match the reviewed artifact",
                    retryable=False,
                )
            await self._status_event(artifact, "artifact_published", "published")
            return
        if current_publication not in {
            PublicationStatus.UNPUBLISHED.value,
            PublicationStatus.PUBLISH_FAILED.value,
            PublicationStatus.PUBLISHING.value,
        }:
            raise JobExecutionError(
                "artifact_not_publishable",
                "Artifact publication state does not allow publishing",
                retryable=False,
            )
        authorization = None
        if (artifact.get("submitted_by_snapshot") or {}).get("repository_authorization"):
            try:
                if self.publication_authorizer is None:
                    raise PublicationAuthorizationError(
                        "github_authorization_unavailable", "发布权限检查尚未配置"
                    )
                authorization = await self.publication_authorizer.verify(artifact)
            except PublicationAuthorizationError as exc:
                raise JobExecutionError(exc.code, str(exc), retryable=exc.retryable) from exc
        if verified_archive is not None:
            check_verified_repository(artifact["whitelist_approval"], authorization)
        try:
            if verified_archive is None:
                published = await self.storage.publish_if_absent(
                    str(artifact["quarantine_key"]), published_key, str(artifact["archive_sha256"])
                )
            else:
                published = await self.storage.publish_verified_file(
                    verified_archive,
                    published_key,
                    artifact["archive_sha256"],
                    artifact["size_bytes"],
                )
            if published.sha256 != artifact["archive_sha256"]:
                raise ArtifactStorageError("sha256_mismatch", "发布对象与已批准的插件包不一致")
            if published.size_bytes != int(artifact["size_bytes"]):
                raise ArtifactStorageError(
                    "published_size_mismatch", "Published object size does not match artifact"
                )
            result = await self.repository.publish_artifact(
                artifact["id"],
                expected_artifact=artifact,
                expected_cdn_generation=expected_cdn_generation,
                published_key=published_key,
                download_url="",
                verified_archive_sha256=artifact["archive_sha256"] if verified_archive else None,
                verified_repository=authorization if verified_archive is not None else None,
                expected_repo=authorization["repo"] if authorization else artifact["plugin_repo"],
                expected_owner_user_id=(
                    authorization["owner_user_id"] if authorization else artifact["owner_user_id"]
                ),
            )
            if result is None:
                raise JobExecutionError(
                    "artifact_not_found", "Artifact disappeared during publish", retryable=False
                )
        except Exception:
            await self.repository.enqueue_job(
                {
                    "artifact_id": artifact["id"],
                    "type": JobType.CLEANUP_ORPHAN.value,
                    "payload": {"published_key": published_key},
                    "max_attempts": 5,
                    "idempotency_key": f"cleanup-orphan:{job['id']}:{job.get('attempts', 0)}",
                }
            )
            raise
        await self._status_event(
            {**result, "suppress_email": artifact["suppress_email"]},
            "artifact_published",
            "published",
        )

    async def _run_revoke(self, job: Mapping[str, Any]) -> None:
        artifact = await self._artifact_for_job(job)
        current_publication = str(artifact["publication_status"])
        event_extra = _revoke_event_extra(job.get("payload"))
        if current_publication == PublicationStatus.REVOKED.value:
            await self._status_event(
                artifact,
                "artifact_revoked",
                "revoked",
                event_extra,
            )
            return
        if current_publication not in {
            PublicationStatus.PUBLISHED.value,
            PublicationStatus.REVOKING.value,
            PublicationStatus.REVOKE_FAILED.value,
        }:
            raise JobExecutionError(
                "artifact_not_revocable",
                "Artifact publication state does not allow revocation",
                retryable=False,
            )
        if current_publication != PublicationStatus.REVOKING.value:
            await self.repository.transition_publication_status(
                artifact["id"], PublicationStatus.REVOKING.value
            )
        published_key = str(artifact.get("published_key") or "")
        if published_key:
            await self.storage.revoke_published(published_key)
        revoked = await self.repository.revoke_artifact(str(artifact["id"]))
        if revoked is None:
            raise JobExecutionError(
                "artifact_not_found", "Artifact disappeared during revocation", retryable=False
            )
        await self._status_event(
            revoked,
            "artifact_revoked",
            "revoked",
            event_extra,
        )

    async def _run_cleanup_orphan(self, job: Mapping[str, Any]) -> None:
        key = str((job.get("payload") or {}).get("published_key") or "")
        if not key:
            raise JobExecutionError(
                "published_key_missing", "Cleanup job has no object key", retryable=False
            )
        if not await self.repository.cleanup_orphan(
            job.get("artifact_id"), key, self.storage.revoke_published
        ):
            raise JobExecutionError(
                "publication_in_progress", "插件包正在发布，稍后检查孤立对象", retryable=True
            )

    async def _artifact_for_job(
        self, job: Mapping[str, Any], *, publication: bool = False
    ) -> dict[str, Any]:
        artifact_id = str(job.get("artifact_id") or "")
        loader = (
            self.repository.get_publication_artifact
            if publication
            else self.repository.get_artifact
        )
        artifact = await loader(artifact_id)
        if not artifact:
            raise JobExecutionError(
                "artifact_not_found", "Artifact does not exist", retryable=False
            )
        return artifact

    async def _mark_publish_failed(
        self, artifact: Mapping[str, Any], error: Exception, job: Mapping[str, Any]
    ) -> None:
        failed = await self.repository.transition_publication_status(
            artifact["id"], "publish_failed", expected_status="publishing"
        )
        error_code, retry = _job_failure(error)
        will_retry = retry and int(job.get("attempts") or 1) < int(job.get("max_attempts") or 1)
        if (
            failed is None
            or failed["review_status"] != "approved"
            or will_retry
            or error_code == "cdn_disabled_or_changed"
        ):
            return
        await self._status_event(
            {
                **artifact,
                "suppress_email": (job.get("payload") or {}).get("suppress_email") is True,
            },
            "artifact_publish_failed",
            f"publish-failed:{error_code}",
            {"code": error_code},
        )

    async def _status_event(
        self,
        artifact: Mapping[str, Any],
        event_type: str,
        suffix: str,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        await self.repository.enqueue_outbox(
            {
                "event_type": event_type,
                "aggregate_type": "artifact",
                "aggregate_id": artifact["id"],
                "recipient_user_id": artifact.get("submitted_by"),
                "payload": {
                    "artifact_id": artifact["id"],
                    "plugin_id": artifact["plugin_id"],
                    **({"suppress_email": True} if artifact.get("suppress_email") is True else {}),
                    **dict(extra or {}),
                },
                "dedupe_key": f"artifact:{artifact['id']}:{suffix}",
            }
        )


def _job_failure(error: Exception) -> tuple[str, bool]:
    if isinstance(error, JobExecutionError):
        return error.code, error.retryable
    if isinstance(error, ArtifactStorageError):
        return error.code, error.code == "quarantine_object_missing"
    return "artifact_job_failed", True


def _retry_delay(attempt: int) -> int:
    return min(300, max(1, 2 ** min(attempt, 8)))


def _safe_error(error: Exception) -> str:
    return " ".join(str(error or error.__class__.__name__).split())[:500]


def _revoke_event_extra(value: Any) -> dict[str, Any]:
    payload = value if isinstance(value, Mapping) else {}
    return {
        key: item
        for key, item in {
            "reason": str(payload.get("reason") or "")[:2000],
            "emergency": payload.get("emergency") is True,
            "candidate_artifact_id": str(payload.get("candidate_artifact_id") or ""),
            "finding_id": str(payload.get("finding_id") or ""),
        }.items()
        if item not in {"", False, None}
    }


def worker_id() -> str:
    return f"artifact-worker-{secrets.token_hex(6)}"


def _heartbeat_component(
    *,
    ready: bool,
    version: str,
    reason: str = "",
    data_updated_at: object = "",
) -> dict[str, object]:
    timestamp = ""
    if data_updated_at:
        isoformat = getattr(data_updated_at, "isoformat", None)
        timestamp = isoformat() if callable(isoformat) else str(data_updated_at)
        timestamp = timestamp.replace("+00:00", "Z")
    return {
        "ready": bool(ready),
        "reason": str(reason or "").strip(),
        "version": str(version or "").strip(),
        "data_updated_at": timestamp,
    }
