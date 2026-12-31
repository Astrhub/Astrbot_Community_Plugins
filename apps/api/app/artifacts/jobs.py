from __future__ import annotations
import asyncio
import hashlib
import json
import logging
import secrets
import tempfile
import zipfile
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, runtime_checkable

from ..cdn import CdnPublicationError, check_publication_cdn
from ..github_app_recheck import store_call
from ..config import ExternalReviewSettings, MarketReviewSettings
from ..git_sources.base import (
    PLUGIN_I18N_LOCALE_PATTERN,
    PLUGIN_I18N_MAX_BYTES,
    PLUGIN_I18N_MAX_FILES,
    parse_i18n_metadata_json,
)
from ..plugin_credits import normalize_plugin_credits
from .archive import (
    MAX_METADATA_BYTES,
    _normalize_member_path,
    METADATA_FILES,
    parse_plugin_metadata_bytes,
    ArchivePrechecker,
    PrecheckError,
    github_repo_name,
)
from ..media_proxy import detect_safe_image_mime
from ..plugin_name import plugin_name_key
from .diff import DIFF_TOOL_VERSION, ArtifactDiffService
from .external_review import (
    ExternalReviewClient,
    ExternalReviewProtocolError,
    ReconcileOutcome,
    build_retry_request,
    materialize_review_report,
    verify_reconcile_report_response,
)
from .external_review_contract import (
    DEFAULT_HEARTBEAT_STALE_SECONDS,
    ReviewReport,
    TERMINAL_REPORT_STATUSES,
    body_sha256,
)
from .metadata_runtime import INDEX_FAILURE_TTL, SHADOW_STAGE, precheck_selection
from .models import JobType, PublicationStatus, ReviewStatus
from .notifications import ArtifactNotificationDispatcher
from .orchestration import ReviewOrchestrator, StageToolSnapshot, review_run_type_for_job
from .policy import PluginCategory, ReviewPolicyStage, parse_review_policy
from .publication import check_publish_payload
from .publication_authorization import PublicationAuthorizationClient, PublicationAuthorizationError
from .repository import ArtifactRepository, artifact_status_event
from .stages import (
    DiffGraphStage,
    PrecheckStage,
    ReviewStage,
    RoutingStage,
    StageContext,
    StageOutcome,
    StageOutcomeKind,
)
from .storage import (
    ArtifactStorage,
    ArtifactStorageError,
    build_published_key,
)
from .whitelist import (
    WhitelistPublicationError,
    check_verified_repository,
    check_whitelist_approval,
    inspect_whitelist_archive,
)

LOGGER = logging.getLogger(__name__)

ZIP_README_MAX_BYTES = 512 * 1024
ZIP_LOGO_MAX_BYTES = 2 * 1024 * 1024


def _mapping_or_empty(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


@runtime_checkable
class _HeartbeatPruner(Protocol):
    async def __call__(self, cutoff: datetime) -> None:
        raise NotImplementedError


def _read_zip_member_bounded(
    archive: zipfile.ZipFile, member: zipfile.ZipInfo, limit: int
) -> bytes:
    if member.file_size > limit:
        raise ArtifactStorageError("zip_asset_too_large", "ZIP 插件资料超过大小限制")
    chunks: list[bytes] = []
    total = 0
    with archive.open(member, "r") as stream:
        while chunk := stream.read(min(64 * 1024, limit - total + 1)):
            total += len(chunk)
            if total > limit:
                raise ArtifactStorageError("zip_asset_too_large", "ZIP 插件资料超过大小限制")
            chunks.append(chunk)
    return b"".join(chunks)


def _extract_zip_assets(path: Path) -> tuple[str | None, str | None, bytes | None, str | None]:
    try:
        with zipfile.ZipFile(path) as archive:
            readme: str | None = None
            readme_name: str | None = None

            logo: bytes | None = None
            logo_mime: str | None = None
            for member in archive.infolist():
                try:
                    name = _normalize_member_path(str(member.orig_filename or ""))
                except PrecheckError:
                    continue
                if member.is_dir() or PurePosixPath(name).parent != PurePosixPath("."):
                    continue
                lower = name.lower()
                if lower == "readme.md":
                    raw = _read_zip_member_bounded(archive, member, ZIP_README_MAX_BYTES)
                    try:
                        readme = raw.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise ArtifactStorageError(
                            "zip_readme_invalid_utf8", "README.md 必须使用 UTF-8 编码"
                        ) from exc
                    readme_name = name
                elif lower == "logo.png":
                    raw = _read_zip_member_bounded(archive, member, ZIP_LOGO_MAX_BYTES)
                    mime = detect_safe_image_mime(raw)
                    if mime not in {"image/png", "image/jpeg", "image/webp"}:
                        raise ArtifactStorageError(
                            "zip_logo_invalid", "logo.png 不是受支持的安全图片"
                        )
                    logo = raw
                    logo_mime = mime
            return readme, readme_name, logo, logo_mime
    except ArtifactStorageError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise ArtifactStorageError("zip_asset_read_failed", "无法读取已验证的 ZIP 插件包") from exc


def _zip_display_metadata(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        normalized_members: dict[str, zipfile.ZipInfo] = {}
        for member in archive.infolist():
            try:
                normalized = _normalize_member_path(str(member.orig_filename or ""))
            except PrecheckError:
                continue
            normalized_members.setdefault(normalized, member)
        names = list(normalized_members)
        metadata_name = next((name for name in METADATA_FILES if name in normalized_members), None)
        if not metadata_name:
            raise ArtifactStorageError("metadata_missing", "ZIP 缺少根目录 metadata.yaml")
        raw = _read_zip_member_bounded(
            archive, normalized_members[metadata_name], MAX_METADATA_BYTES
        )
        metadata = parse_plugin_metadata_bytes(raw)
        i18n = {}
        prefix = ".astrbot-plugin/i18n/"
        locales = sorted(
            name
            for name in names
            if name.startswith(prefix)
            and name.endswith(".json")
            and PLUGIN_I18N_LOCALE_PATTERN.fullmatch(name[len(prefix) : -5])
        )
        for name in locales[:PLUGIN_I18N_MAX_FILES]:
            member = normalized_members[name]
            if member.file_size > PLUGIN_I18N_MAX_BYTES:
                continue
            raw = _read_zip_member_bounded(archive, member, PLUGIN_I18N_MAX_BYTES)
            translated = parse_i18n_metadata_json(raw)
            if translated:
                i18n[name[len(prefix) : -5]] = {"metadata": translated}
    result: dict[str, Any] = {
        key: str(metadata.get(key) or "").strip()
        for key in (
            "author",
            "name",
            "display_name",
            "desc",
            "short_desc",
            "astrbot_version",
            "social_link",
        )
    }
    for key in ("tags", "support_platforms"):
        values = metadata.get(key)
        result[key] = (
            [v.strip() for v in values if isinstance(v, str) and v.strip()]
            if isinstance(values, list)
            else []
        )
    category = metadata.get("category")
    valid_category = isinstance(category, str) and category in set(PluginCategory)
    result["category"] = category if valid_category else "other"
    result["category_explicit"] = valid_category
    return {**result, **normalize_plugin_credits(metadata), "i18n": i18n}


async def _prepare_zip_publication_assets(
    storage: ArtifactStorage,
    artifact: Mapping[str, Any],
    verified_archive: Path | None,
    created_keys: list[str],
) -> dict[str, Any]:
    if str(artifact.get("hosting_mode") or "git") != "zip":
        return {}
    with tempfile.TemporaryDirectory(prefix="zip-publish-assets-") as directory:
        if verified_archive is None:
            archive_path = Path(directory) / "source.zip"
            downloaded = await storage.download_quarantine(
                str(artifact["quarantine_key"]), archive_path
            )
            if downloaded.sha256 != str(artifact["archive_sha256"]):
                raise ArtifactStorageError("sha256_mismatch", "隔离包摘要与已批准的插件包不一致")
        else:
            archive_path = verified_archive
        readme, readme_name, logo, logo_mime = await asyncio.to_thread(
            _extract_zip_assets, archive_path
        )
        payload: dict[str, Any] = {
            **await asyncio.to_thread(_zip_display_metadata, archive_path),
            "readme_content": readme or "",
            "readme_filename": readme_name or "",
        }
        if logo is None:
            payload.update({"logo": "", "logo_object_key": "", "logo_mime": "", "logo_sha256": ""})
            return payload
        if logo_mime is None:
            payload.update({"logo": "", "logo_object_key": "", "logo_mime": "", "logo_sha256": ""})
            return payload
        extension = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[logo_mime]
        digest = hashlib.sha256(logo).hexdigest()
        logo_key = (
            f"plugin-assets/{artifact['plugin_id']}/logo/{artifact['id']}/{digest[:24]}.{extension}"
        )
        logo_path = Path(directory) / f"logo.{extension}"
        logo_path.write_bytes(logo)
        if await storage.stat_published(logo_key) is None:
            created_keys.append(logo_key)
        await storage.publish_verified_file(
            logo_path,
            logo_key,
            digest,
            len(logo),
            content_type=logo_mime,
        )
        payload.update(
            {
                "logo": f"/v1/plugins/{artifact['plugin_id']}/logo",
                "logo_object_key": logo_key,
                "logo_mime": logo_mime,
                "logo_sha256": digest,
            }
        )
        return payload


ARTIFACT_WORKER_VERSION = "artifact-worker-v1"


class JobExecutionError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool,
        retry_delay_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.retry_delay_seconds = retry_delay_seconds


class ArtifactJobRunner:
    def __init__(
        self,
        *,
        repository: ArtifactRepository,
        storage: ArtifactStorage,
        prechecker: ArchivePrechecker,
        max_plugin_tags_loader: Callable[[], Awaitable[int]] | None = None,
        review_settings_loader: Callable[[], Awaitable[MarketReviewSettings]] | None = None,
        scanner: Any = None,
        worker_id: str,
        lease_seconds: int,
        poll_seconds: int,
        notification_dispatcher: ArtifactNotificationDispatcher | None = None,
        advanced_review_enabled: bool = False,
        auto_approve_enabled: bool = False,
        review_stages: Mapping[str, ReviewStage] | None = None,
        review_orchestrator: ReviewOrchestrator | None = None,
        runtime_image_digest: str = "",
        publication_authorizer: PublicationAuthorizationClient | None = None,
        storage_refresh: Callable[[], Awaitable[None]] | None = None,
        external_review_settings: ExternalReviewSettings | None = None,
        external_review_client: ExternalReviewClient | None = None,
        redis_client: Any = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.repository = repository
        self.publication_authorizer = publication_authorizer
        self.storage_refresh = storage_refresh
        self.storage = storage
        self.prechecker = prechecker
        self.max_plugin_tags_loader = max_plugin_tags_loader
        self.review_settings_loader = review_settings_loader
        self.scanner = scanner
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.poll_seconds = poll_seconds
        self.notification_dispatcher = notification_dispatcher
        self.advanced_review_enabled = advanced_review_enabled
        self.external_review_settings = external_review_settings
        self.redis_client = redis_client
        self._clock = clock or (lambda: datetime.now(UTC))
        self._next_prune: datetime | None = None
        self._next_heartbeat_prune: datetime | None = None
        self._next_external_reconcile_scan_at: datetime | None = None
        self._next_cleanup_scan_at: datetime | None = None
        if external_review_client is not None:
            self.external_review_client: ExternalReviewClient | None = external_review_client
        elif external_review_settings is not None and external_review_settings.configured:
            self.external_review_client = ExternalReviewClient(
                external_review_settings,
                clock=self._clock,
            )
        else:
            self.external_review_client = None

        self._heartbeat_ttl_seconds = max(
            30,
            min(3600, max(lease_seconds, poll_seconds * 6)),
        )
        self._heartbeat_capacity = 1
        self._active_jobs = 0

        self._last_heartbeat_at: datetime | None = None
        self._last_heartbeat_state: tuple[int, int] | None = None
        tool_snapshots: Mapping[ReviewPolicyStage | str, StageToolSnapshot] = {
            ReviewPolicyStage.DIFF: StageToolSnapshot(DIFF_TOOL_VERSION),
        }
        self.review_orchestrator = review_orchestrator or ReviewOrchestrator(
            repository,
            tool_snapshots=tool_snapshots,
            external_review_settings=external_review_settings,
            review_settings_loader=review_settings_loader,
            clock=self._clock,
        )
        self._stopping = asyncio.Event()
        default_stages: list[ReviewStage] = [
            PrecheckStage(
                advanced_review_enabled=advanced_review_enabled,
                image_digest=runtime_image_digest,
                max_plugin_tags_loader=max_plugin_tags_loader,
                review_settings_loader=review_settings_loader,
            ),
            DiffGraphStage(ArtifactDiffService()),
            RoutingStage(
                auto_approve_enabled=auto_approve_enabled,
                review_settings_loader=review_settings_loader,
            ),
        ]
        self._review_stages = (
            dict(review_stages)
            if review_stages is not None
            else {stage.job_type: stage for stage in default_stages}
        )
        self._stage_tools: Mapping[str, object] = {
            "prechecker": prechecker,
        }
        self._handlers: dict[str, Callable[[Mapping[str, Any]], Awaitable[None]]] = {
            **{job_type: self._run_review_stage for job_type in self._review_stages},
            JobType.EXTERNAL_REVIEW_DISPATCH.value: self._run_external_review_dispatch,
            JobType.EXTERNAL_REVIEW_RECONCILE.value: self._run_external_review_reconcile,
            JobType.PUBLISH.value: self._run_publish,
            JobType.REVOKE.value: self._run_revoke,
            JobType.CLEANUP_ORPHAN.value: self._run_cleanup_orphan,
        }

    def stop(self) -> None:
        self._stopping.set()

    async def close(self) -> None:
        client = self.external_review_client
        if client is not None:
            await client.close()

    async def run_forever(self) -> None:
        reconcile_cadence = timedelta(seconds=max(float(self.poll_seconds), 10.0))
        while not self._stopping.is_set():
            now = self._clock()
            check_external_reconciles = (
                self._next_external_reconcile_scan_at is None
                or now >= self._next_external_reconcile_scan_at
            )
            handled = await self.run_once(
                limit=4,
                check_external_reconciles=check_external_reconciles,
            )
            if handled:
                self._next_external_reconcile_scan_at = None
                continue
            if check_external_reconciles:
                self._next_external_reconcile_scan_at = now + reconcile_cadence
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self.poll_seconds)

    async def _run_persistent_cleanup_queue(self, limit: int) -> None:
        store = getattr(self.repository, "store", None)
        if store is None or not hasattr(store, "claim_zip_cleanup"):
            return
        for _ in range(max(1, int(limit))):
            claim = await store_call(store, "claim_zip_cleanup")
            if not claim:
                break
            key = str(claim.get("quarantine_key") or "")
            if not key:
                continue
            try:
                if claim.get("purpose") == "published":
                    deleted = await self.repository.cleanup_published_logo(key, self.storage)
                else:
                    deleted = await self.repository.cleanup_zip_quarantine(
                        key, self.storage, grace_until=claim.get("grace_until")
                    )
            except Exception:
                LOGGER.warning("Failed to process persistent cleanup key %s", key, exc_info=True)
                deleted = False
            await store_call(
                store,
                "finish_zip_cleanup",
                key,
                claim["claimed_at"],
                missing=not deleted,
            )

    async def run_once(self, *, limit: int = 1, check_external_reconciles: bool = True) -> int:
        self._heartbeat_capacity = max(1, int(limit))
        await self._publish_worker_heartbeat(capacity=limit)
        now = self._clock()
        if self._next_cleanup_scan_at is None or now >= self._next_cleanup_scan_at:
            self._next_cleanup_scan_at = now + timedelta(seconds=60)
            await self._run_persistent_cleanup_queue(limit)
        if self._next_heartbeat_prune is None or now >= self._next_heartbeat_prune:
            self._next_heartbeat_prune = now + timedelta(hours=1)
            prune_heartbeats = getattr(
                self.repository, "prune_expired_review_worker_heartbeats", None
            )
            if isinstance(prune_heartbeats, _HeartbeatPruner):
                try:
                    await prune_heartbeats(now - timedelta(days=7))
                except Exception:
                    LOGGER.exception("Failed to prune expired worker heartbeats")
        settings = self.external_review_settings
        if settings and (self._next_prune is None or now >= self._next_prune):
            self._next_prune = now + timedelta(hours=1)
            try:
                await self.repository.prune_review_progress(
                    now - timedelta(days=settings.progress_retention_days)
                )
            except Exception:
                LOGGER.exception("Failed to prune expired external review progress")
        if check_external_reconciles:
            await self._enqueue_due_external_review_reconciles()

        has_runnable = getattr(self.repository, "has_runnable_jobs", None)
        if has_runnable is not None:
            runnable = await has_runnable()
            jobs: list[dict[str, Any]] = []
            if runnable:
                if self.storage_refresh is not None:
                    try:
                        await self.storage_refresh()
                    except Exception as exc:
                        LOGGER.warning(
                            "Artifact storage refresh failed; leaving jobs unclaimed: %s", exc
                        )
                        return 0
                jobs = await self.repository.claim_jobs(
                    self.worker_id,
                    limit,
                    self.lease_seconds,
                )
        else:
            if self.storage_refresh is not None:
                try:
                    await self.storage_refresh()
                except Exception as exc:
                    LOGGER.warning(
                        "Artifact storage refresh failed; leaving jobs unclaimed: %s", exc
                    )
                    return 0
            jobs = await self.repository.claim_jobs(
                self.worker_id,
                limit,
                self.lease_seconds,
            )

        self._active_jobs = len(jobs)
        if jobs:
            await self._publish_worker_heartbeat(capacity=limit)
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
        self.redis_client = getattr(store, "redis", None)
        if self.notification_dispatcher is not None:
            self.notification_dispatcher.rebind_store(store)

        self._last_heartbeat_at = None
        self._last_heartbeat_state = None
        self._next_heartbeat_prune = None
        self._next_external_reconcile_scan_at = None
        self._next_cleanup_scan_at = None

    def configure_advanced_review(
        self, enabled: bool, *, auto_approve_enabled: bool = False
    ) -> None:
        self.advanced_review_enabled = bool(enabled)
        for stage in self._review_stages.values():
            if isinstance(stage, RoutingStage):
                stage.auto_approve_enabled = auto_approve_enabled
            if hasattr(stage, "advanced_review_enabled"):
                setattr(stage, "advanced_review_enabled", bool(enabled))

    def update_external_review_settings(
        self,
        settings: ExternalReviewSettings | None,
        *,
        external_review_client: ExternalReviewClient | None = None,
    ) -> None:
        self.external_review_settings = settings
        self.review_orchestrator.external_review_settings = settings
        if external_review_client is not None:
            self.external_review_client = external_review_client

    def heartbeat_components(self) -> dict[str, dict[str, object]]:
        return {
            "artifact_worker": _heartbeat_component(
                ready=True,
                version=ARTIFACT_WORKER_VERSION,
            ),
        }

    async def _publish_worker_heartbeat(self, *, capacity: int, force: bool = False) -> None:
        publish = getattr(self.repository, "upsert_review_worker_heartbeat", None)
        if publish is None:
            return
        normalized_capacity = max(1, int(capacity))
        state = (normalized_capacity, min(self._active_jobs, normalized_capacity))
        now = self._clock()
        min_interval = timedelta(seconds=max(10, min(30, self._heartbeat_ttl_seconds // 4)))
        if (
            not force
            and self._last_heartbeat_at is not None
            and self._last_heartbeat_state == state
            and now - self._last_heartbeat_at < min_interval
        ):
            return
        try:
            await publish(
                worker_kind="artifact_worker",
                worker_id=self.worker_id,
                components=self.heartbeat_components(),
                ttl_seconds=self._heartbeat_ttl_seconds,
                capacity=normalized_capacity,
                active_count=state[1],
            )
        except Exception as exc:
            LOGGER.warning("Artifact worker heartbeat failed: %s", type(exc).__name__)
        else:
            self._last_heartbeat_at = now
            self._last_heartbeat_state = state

    async def _enqueue_due_external_review_reconciles(self) -> None:
        list_due = getattr(self.repository, "list_due_external_review_requests", None)
        if list_due is None:
            return
        now = self._clock()
        try:
            due_requests = await list_due(now=now, limit=20)
        except Exception as exc:
            LOGGER.warning("Failed to list due external review requests: %s", type(exc).__name__)
            return
        for request_row in due_requests:
            request_id = str(request_row.get("request_id") or "")
            artifact_id = str(request_row.get("artifact_id") or "")
            if not request_id or not artifact_id:
                continue
            try:
                existing_jobs = await self.repository.list_artifact_jobs(artifact_id)
                has_inflight_reconcile = any(
                    item.get("type") == JobType.EXTERNAL_REVIEW_RECONCILE.value
                    and item.get("status") in {"queued", "running"}
                    and str(_mapping_or_empty(item.get("payload")).get("request_id") or "")
                    == request_id
                    for item in existing_jobs
                )
                if has_inflight_reconcile:
                    continue
                marker_dt = (
                    _utc_dt(request_row.get("next_reconcile_at"))
                    or _utc_dt(request_row.get("last_reconciled_at"))
                    or _utc_dt(request_row.get("queued_at"))
                )
                marker = str(int(marker_dt.timestamp())) if marker_dt is not None else "initial"
                phase = str(request_row.get("phase") or "unknown")
                await self.repository.enqueue_job(
                    {
                        "artifact_id": artifact_id,
                        "type": JobType.EXTERNAL_REVIEW_RECONCILE.value,
                        "payload": {
                            "request_id": request_id,
                            "attempt": int(request_row.get("attempt") or 1),
                        },
                        "max_attempts": 3,
                        "idempotency_key": f"external-reconcile:{request_id}:{phase}:{marker}",
                        "policy_version_id": request_row.get("policy_version_id"),
                        "stage_name": "external_review_reconcile",
                    }
                )
            except Exception as exc:
                LOGGER.warning(
                    "Failed to enqueue reconcile job for request %s: %s",
                    request_id,
                    type(exc).__name__,
                )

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
            delay_override = exc.retry_delay_seconds if isinstance(exc, JobExecutionError) else None
            if not isinstance(exc, (JobExecutionError, ArtifactStorageError)):
                LOGGER.exception("Artifact job %s failed", job_id)
            await self._fail_job(
                job,
                code,
                exc,
                retry=retry,
                retry_delay_seconds=delay_override,
            )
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
        retry_delay_seconds: int | None = None,
    ) -> None:
        attempts = int(job.get("attempts") or 1)
        will_retry = retry and attempts < int(job.get("max_attempts") or 1)
        await self._record_stage_failure(job, error_code, error, will_retry=will_retry)
        computed_delay = (
            max(1, int(retry_delay_seconds))
            if retry_delay_seconds is not None
            else (
                max(INDEX_FAILURE_TTL, _retry_delay(attempts))
                if error_code == "pypi_directory_unavailable"
                else _retry_delay(attempts)
            )
        )
        await self.repository.fail_job(
            str(job["id"]),
            self.worker_id,
            error_code=error_code,
            error_message=_safe_error(error),
            retry=retry,
            retry_delay_seconds=computed_delay,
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
                and error_code == "quarantine_object_missing"
            ):
                await self._reject_whitelist_package(
                    artifact, PrecheckError(error_code, "隔离包不存在，未能发布 CDN 版本")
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
        if int(job.get("attempts") or 1) > 1:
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

    async def _run_external_review_dispatch(self, job: Mapping[str, Any]) -> None:
        payload = _mapping_or_empty(job.get("payload"))
        client = self.external_review_client
        request_id = str(payload.get("request_id") or "").strip()
        if not request_id:
            raise JobExecutionError(
                "external_review_request_missing",
                "External review dispatch job missing request_id",
                retryable=False,
            )
        request_row = await self.repository.get_external_review_request(request_id)
        if request_row is None or str(request_row.get("request_state") or "") != "active":
            return
        artifact = await self.repository.get_artifact(str(request_row["artifact_id"]))
        if (
            artifact is None
            or str(artifact.get("review_status") or "") != ReviewStatus.SCANNING.value
        ):
            return

        now = self._clock()
        settings = self.external_review_settings
        interval_seconds = settings.reconcile_interval_seconds if settings else 15
        phase = str(request_row.get("phase") or "pending_dispatch")
        deadline_at = _utc_dt(request_row.get("deadline_at"))
        queue_deadline_at = _utc_dt(request_row.get("queue_deadline_at"))

        if _deadline_reached(now, deadline_at) or (
            phase in {"pending_dispatch", "queued"} and _deadline_reached(now, queue_deadline_at)
        ):
            if client is not None:
                reconciled = await client.reconcile_review(request_id)
                if reconciled.status == "report":
                    await self._apply_reconciled_report(request_row, reconciled, now=now)
                    latest = await self.repository.get_external_review_request(request_id)
                    if latest is None or str(latest.get("request_state") or "") != "active":
                        return
                    request_row = latest
                    phase = str(request_row.get("phase") or phase)
            timeout_phase, timeout_status, timeout_reason = _timeout_classification(
                phase=phase,
                now=now,
                queue_deadline_at=queue_deadline_at,
                execution_deadline_at=_utc_dt(request_row.get("execution_deadline_at")),
                deadline_at=deadline_at,
            )
            await self.repository.close_external_review_timeout(
                request_id=request_id,
                phase=timeout_phase,
                terminal_status=timeout_status,
                terminal_reason=timeout_reason,
                now=now,
            )
            return

        if phase != "pending_dispatch":
            if request_row.get("next_reconcile_at") is None:
                await self.repository.update_external_review_request(
                    request_id,
                    expected_state="active",
                    fields={"next_reconcile_at": now + timedelta(seconds=interval_seconds)},
                )
            return

        if client is None:
            raise JobExecutionError(
                "external_review_unavailable",
                "External review client is not configured",
                retryable=True,
            )

        if settings and not await self.repository.reserve_review_dispatch(
            request_id, str(job["id"]), self.worker_id, settings.max_inflight
        ):
            return
        outcome = await client.dispatch_review(request_row)
        if outcome.status == "accepted":
            latest = await self.repository.get_external_review_request(request_id)
            if latest is None or str(latest.get("request_state") or "") != "active":
                return
            fields: dict[str, Any] = {}
            if outcome.external_job_id:
                fields["external_job_id"] = outcome.external_job_id
            if str(latest.get("phase") or "") == "pending_dispatch":
                fields["phase"] = "queued"
            if latest.get("next_reconcile_at") is None:
                fields["next_reconcile_at"] = now + timedelta(seconds=interval_seconds)
            if fields:
                await self.repository.update_external_review_request(
                    request_id,
                    expected_state="active",
                    fields=fields,
                )
            return

        if outcome.status == "rate_limited":
            delay = max(
                1,
                min(
                    3600,
                    int(outcome.retry_after_seconds or _retry_delay(int(job.get("attempts") or 1))),
                ),
            )
            next_try_at = now + timedelta(seconds=delay)
            if _deadline_reached(next_try_at, queue_deadline_at) or _deadline_reached(
                next_try_at, deadline_at
            ):
                timeout_phase, timeout_status, timeout_reason = _timeout_classification(
                    phase=phase,
                    now=next_try_at,
                    queue_deadline_at=queue_deadline_at,
                    execution_deadline_at=None,
                    deadline_at=deadline_at,
                )
                await self.repository.close_external_review_timeout(
                    request_id=request_id,
                    phase=timeout_phase,
                    terminal_status=timeout_status,
                    terminal_reason=timeout_reason,
                    now=now,
                )
                return
            await self.repository.update_external_review_request(
                request_id,
                expected_state="active",
                fields={"next_reconcile_at": next_try_at},
            )
            raise JobExecutionError(
                outcome.error_code or "rate_limited",
                outcome.message or "External reviewer queue is full",
                retryable=True,
                retry_delay_seconds=delay,
            )

        if outcome.status == "conflict":
            reconciled = await client.reconcile_review(request_id)
            if reconciled.status == "report":
                await self._apply_reconciled_report(request_row, reconciled, now=now)
                latest = await self.repository.get_external_review_request(request_id)
                if latest is None or str(latest.get("request_state") or "") != "active":
                    return
            await self.repository.close_external_review_timeout(
                request_id=request_id,
                phase="failed",
                terminal_status="failed",
                terminal_reason=outcome.error_code or "external_review_conflict",
                now=now,
            )
            return

        # transient_error: retry with exponential backoff inside the queue deadline
        delay = _retry_delay(int(job.get("attempts") or 1))
        next_try_at = now + timedelta(seconds=delay)
        if _deadline_reached(next_try_at, queue_deadline_at) or _deadline_reached(
            next_try_at, deadline_at
        ):
            reconciled = await client.reconcile_review(request_id)
            if reconciled.status == "report":
                await self._apply_reconciled_report(request_row, reconciled, now=now)
                latest = await self.repository.get_external_review_request(request_id)
                if latest is None or str(latest.get("request_state") or "") != "active":
                    return
            timeout_phase, timeout_status, timeout_reason = _timeout_classification(
                phase=phase,
                now=next_try_at,
                queue_deadline_at=queue_deadline_at,
                execution_deadline_at=None,
                deadline_at=deadline_at,
            )
            await self.repository.close_external_review_timeout(
                request_id=request_id,
                phase=timeout_phase,
                terminal_status=timeout_status,
                terminal_reason=timeout_reason,
                now=now,
            )
            return
        await self.repository.update_external_review_request(
            request_id,
            expected_state="active",
            fields={"next_reconcile_at": next_try_at},
        )
        raise JobExecutionError(
            outcome.error_code or "external_review_http_error",
            outcome.message or "External review dispatch failed transiently",
            retryable=True,
            retry_delay_seconds=delay,
        )

    async def _run_external_review_reconcile(self, job: Mapping[str, Any]) -> None:
        payload = _mapping_or_empty(job.get("payload"))
        client = self.external_review_client
        request_id = str(payload.get("request_id") or "").strip()
        if not request_id:
            raise JobExecutionError(
                "external_review_request_missing",
                "External review reconcile job missing request_id",
                retryable=False,
            )
        request_row = await self.repository.get_external_review_request(request_id)
        if request_row is None or str(request_row.get("request_state") or "") != "active":
            return
        artifact = await self.repository.get_artifact(str(request_row["artifact_id"]))
        if (
            artifact is None
            or str(artifact.get("review_status") or "") != ReviewStatus.SCANNING.value
        ):
            return

        now = self._clock()
        settings = self.external_review_settings
        interval_seconds = settings.reconcile_interval_seconds if settings else 15
        backoff_max = settings.reconcile_backoff_max_seconds if settings else 120
        snapshot = _mapping_or_empty(request_row["target_snapshot"])
        raw_limits = snapshot.get("time_limits")
        limits = _mapping_or_empty(raw_limits) if isinstance(raw_limits, Mapping) else snapshot
        stale_seconds = int(limits.get("heartbeat_stale_seconds", DEFAULT_HEARTBEAT_STALE_SECONDS))

        phase = str(request_row.get("phase") or "pending_dispatch")
        deadline_at = _utc_dt(request_row.get("deadline_at"))
        queue_deadline_at = _utc_dt(request_row.get("queue_deadline_at"))
        execution_deadline_at = _utc_dt(request_row.get("execution_deadline_at"))
        last_heartbeat_at = _utc_dt(request_row.get("last_heartbeat_at"))
        queued_at = _utc_dt(request_row.get("queued_at"))
        next_reconcile_at = _utc_dt(request_row.get("next_reconcile_at"))
        current_backoff = int(request_row.get("reconcile_backoff_seconds") or 0)

        heartbeat_reference = last_heartbeat_at or (
            queued_at if phase in {"queued", "running"} else None
        )
        is_heartbeat_stale = (
            heartbeat_reference is not None
            and (now - heartbeat_reference).total_seconds() >= stale_seconds
        )
        queue_expired = phase in {"pending_dispatch", "queued"} and _deadline_reached(
            now, queue_deadline_at
        )
        execution_expired = phase == "running" and _deadline_reached(now, execution_deadline_at)
        total_expired = _deadline_reached(now, deadline_at)
        reconcile_due = (
            is_heartbeat_stale
            or queue_expired
            or execution_expired
            or total_expired
            or next_reconcile_at is None
            or now >= next_reconcile_at
        )
        if not reconcile_due:
            return

        if client is None:
            if queue_expired or execution_expired or total_expired:
                timeout_phase, timeout_status, timeout_reason = _timeout_classification(
                    phase=phase,
                    now=now,
                    queue_deadline_at=queue_deadline_at,
                    execution_deadline_at=execution_deadline_at,
                    deadline_at=deadline_at,
                )
                await self.repository.close_external_review_timeout(
                    request_id=request_id,
                    phase=timeout_phase,
                    terminal_status=timeout_status,
                    terminal_reason=timeout_reason,
                    now=now,
                )
                return
            raise JobExecutionError(
                "external_review_unavailable",
                "External review client is not configured",
                retryable=True,
            )

        outcome = await client.reconcile_review(request_id)
        if outcome.status == "report":
            try:
                applied = await self._apply_reconciled_report(request_row, outcome, now=now)
            except ExternalReviewProtocolError as exc:
                if exc.status_code == 503:
                    raise JobExecutionError(
                        exc.error_code,
                        exc.message,
                        retryable=True,
                        retry_delay_seconds=interval_seconds,
                    ) from exc
                LOGGER.warning(
                    "Reconciled report for request %s failed verification (%s): %s",
                    request_id,
                    exc.error_code,
                    exc.message,
                )
                applied = {"applied": False, "reason": "verification_failed"}

            latest = await self.repository.get_external_review_request(request_id)
            if latest is None or str(latest.get("request_state") or "") != "active":
                return
            latest_phase = str(latest.get("phase") or phase)
            latest_queue_deadline = _utc_dt(latest.get("queue_deadline_at"))
            latest_exec_deadline = _utc_dt(latest.get("execution_deadline_at"))
            latest_deadline = _utc_dt(latest.get("deadline_at"))
            if (
                _deadline_reached(now, latest_deadline)
                or (
                    latest_phase in {"pending_dispatch", "queued"}
                    and _deadline_reached(now, latest_queue_deadline)
                )
                or (latest_phase == "running" and _deadline_reached(now, latest_exec_deadline))
            ):
                timeout_phase, timeout_status, timeout_reason = _timeout_classification(
                    phase=latest_phase,
                    now=now,
                    queue_deadline_at=latest_queue_deadline,
                    execution_deadline_at=latest_exec_deadline,
                    deadline_at=latest_deadline,
                )
                await self.repository.close_external_review_timeout(
                    request_id=request_id,
                    phase=timeout_phase,
                    terminal_status=timeout_status,
                    terminal_reason=timeout_reason,
                    now=now,
                )
                return

            if applied.get("applied") is True:
                next_backoff = 0
                delay = interval_seconds
            else:
                next_backoff = min(
                    backoff_max,
                    max(
                        interval_seconds,
                        current_backoff * 2 if current_backoff else interval_seconds,
                    ),
                )
                delay = next_backoff
            await self.repository.update_external_review_request(
                request_id,
                expected_state="active",
                fields={
                    "last_reconciled_at": now,
                    "next_reconcile_at": now + timedelta(seconds=delay),
                    "reconcile_backoff_seconds": next_backoff,
                },
            )
            return

        if outcome.status == "not_found":
            if phase == "pending_dispatch" and not (queue_expired or total_expired):
                jobs = await self.repository.list_artifact_jobs(str(request_row["artifact_id"]))
                has_active_dispatch = any(
                    item.get("type") == JobType.EXTERNAL_REVIEW_DISPATCH.value
                    and item.get("status") in {"queued", "running"}
                    and str(_mapping_or_empty(item.get("payload")).get("request_id") or "")
                    == request_id
                    for item in jobs
                )
                if not has_active_dispatch:
                    await self.repository.enqueue_job(
                        {
                            "artifact_id": str(request_row["artifact_id"]),
                            "type": JobType.EXTERNAL_REVIEW_DISPATCH.value,
                            "payload": {
                                "request_id": request_id,
                                "attempt": int(request_row.get("attempt") or 1),
                                "reviewer_id": str(request_row.get("reviewer_id") or ""),
                            },
                            "max_attempts": 5,
                            "idempotency_key": f"external-dispatch:{request_id}:requeue:{job['id']}",
                            "policy_version_id": request_row.get("policy_version_id"),
                            "stage_name": "external_review_dispatch",
                        }
                    )
                await self.repository.update_external_review_request(
                    request_id,
                    expected_state="active",
                    fields={
                        "last_reconciled_at": now,
                        "next_reconcile_at": now + timedelta(seconds=interval_seconds),
                        "reconcile_backoff_seconds": 0,
                    },
                )
                return

            if queue_expired or execution_expired or total_expired:
                timeout_phase, timeout_status, timeout_reason = _timeout_classification(
                    phase=phase,
                    now=now,
                    queue_deadline_at=queue_deadline_at,
                    execution_deadline_at=execution_deadline_at,
                    deadline_at=deadline_at,
                )
            else:
                timeout_phase = "external_review_timeout"
                timeout_status = "external_review_timeout"
                timeout_reason = "external_review_timeout"
            await self.repository.close_external_review_timeout(
                request_id=request_id,
                phase=timeout_phase,
                terminal_status=timeout_status,
                terminal_reason=timeout_reason,
                now=now,
            )
            return

        # rate_limited or transient_error during reconcile
        if (
            queue_expired
            or execution_expired
            or total_expired
            or (is_heartbeat_stale and current_backoff >= backoff_max)
        ):
            timeout_phase, timeout_status, timeout_reason = _timeout_classification(
                phase=phase,
                now=now,
                queue_deadline_at=queue_deadline_at,
                execution_deadline_at=execution_deadline_at,
                deadline_at=deadline_at,
            )
            await self.repository.close_external_review_timeout(
                request_id=request_id,
                phase=timeout_phase,
                terminal_status=timeout_status,
                terminal_reason=timeout_reason,
                now=now,
            )
            return

        if outcome.status == "rate_limited" and outcome.retry_after_seconds is not None:
            delay = max(1, min(3600, int(outcome.retry_after_seconds)))
            next_backoff = min(backoff_max, max(interval_seconds, delay))
        else:
            delay = min(
                backoff_max,
                max(
                    interval_seconds,
                    current_backoff * 2 if current_backoff else interval_seconds,
                ),
            )
            next_backoff = delay
        await self.repository.update_external_review_request(
            request_id,
            expected_state="active",
            fields={
                "last_reconciled_at": now,
                "next_reconcile_at": now + timedelta(seconds=delay),
                "reconcile_backoff_seconds": next_backoff,
            },
        )

    async def _apply_reconciled_report(
        self,
        request_row: Mapping[str, Any],
        outcome: ReconcileOutcome,
        *,
        now: datetime,
    ) -> dict[str, Any]:
        settings = self.external_review_settings
        if settings is None:
            raise ExternalReviewProtocolError(
                503,
                "external_review_unavailable",
                "External review settings are unavailable",
            )
        request_record: Mapping[str, Any] = request_row if isinstance(request_row, Mapping) else {}
        await verify_reconcile_report_response(
            outcome.headers,
            outcome.raw_body,
            settings=settings,
            expected_sender=str(request_record.get("reviewer_id") or ""),
            redis_client=self.redis_client,
            now=now,
        )
        try:
            text = outcome.raw_body.decode("utf-8")
            json.loads(text)
            report = ReviewReport.model_validate_json(text)
        except Exception as exc:
            raise ExternalReviewProtocolError(
                422,
                "external_review_payload_invalid",
                "Reconciled report failed contract validation",
            ) from exc

        raw_source_snapshot = request_record.get("source_snapshot")
        source_snapshot: Mapping[str, Any] = (
            raw_source_snapshot if isinstance(raw_source_snapshot, Mapping) else {}
        )
        expected_sha = str(source_snapshot.get("archive_sha256") or "").lower()
        if (
            report.request_id != str(request_record.get("request_id") or "")
            or report.attempt != int(request_record.get("attempt") or 0)
            or report.artifact_id != str(request_record.get("artifact_id") or "")
            or report.policy_version_id != str(request_record.get("policy_version_id") or "")
            or (expected_sha and report.archive_sha256 != expected_sha)
        ):
            raise ExternalReviewProtocolError(
                409,
                "external_review_conflict",
                "Reconciled report identity conflicts with request",
            )

        evidence = None
        next_attempt_payload: dict[str, Any] | None = None
        category_minimum_confidence = 0.8
        if report.status in TERMINAL_REPORT_STATUSES:
            artifact = await self.repository.get_artifact(report.artifact_id)
            if artifact is None:
                raise ExternalReviewProtocolError(
                    404,
                    "external_review_not_found",
                    "Artifact not found",
                )
            policy_row = await self.repository.get_review_policy(report.policy_version_id)
            if policy_row is None:
                raise ExternalReviewProtocolError(
                    409,
                    "external_review_conflict",
                    "Bound review policy could not be loaded",
                )
            policy = parse_review_policy(policy_row.get("policy") or {})
            policy_category_minimum_confidence = policy.category.minimum_confidence
            artifact_files = await self.repository.list_artifact_files(report.artifact_id)
            runs = await self.repository.list_review_runs(report.artifact_id, include_shadow=True)
            selection = precheck_selection(runs, report.policy_version_id)
            try:
                evidence = materialize_review_report(
                    report=report,
                    request_row=request_record,
                    artifact=artifact,
                    policy=policy,
                    artifact_files=artifact_files,
                    precheck_selection_data=selection,
                )
            except ValueError as exc:
                raise ExternalReviewProtocolError(
                    409, "external_review_conflict", str(exc)
                ) from exc

            next_attempt_payload = build_retry_request(request_record, evidence, now)
            if evidence is not None:
                category_minimum_confidence = policy_category_minimum_confidence

        next_reconcile = now + timedelta(seconds=settings.reconcile_interval_seconds)
        applied = await self.repository.apply_external_review_report(
            request_id=report.request_id,
            attempt=report.attempt,
            sequence=report.sequence,
            status=report.status.value,
            raw_body=outcome.raw_body,
            body_sha256=body_sha256(outcome.raw_body),
            report=report.model_dump(mode="json"),
            evidence=evidence,
            category_minimum_confidence=(category_minimum_confidence),
            next_attempt_payload=next_attempt_payload,
            next_reconcile_at=next_reconcile,
            now=now,
        )
        return applied

    async def _emit_review_stage_notification(
        self,
        job: Mapping[str, Any],
        artifact: Mapping[str, Any],
        outcome: StageOutcome,
    ) -> None:
        job_type = str(job.get("type") or "")
        if job_type != JobType.DIFF_GRAPH.value or outcome.kind is not StageOutcomeKind.DEGRADED:
            return
        await self.repository.enqueue_outbox(
            {
                "event_type": "artifact_review_tool_degraded",
                "aggregate_type": "artifact",
                "aggregate_id": artifact["id"],
                "recipient_user_id": None,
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
        payload = _mapping_or_empty(job.get("payload"))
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
        payload = _mapping_or_empty(job.get("payload"))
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
                        inspect_whitelist_archive,
                        self.prechecker,
                        path,
                        artifact,
                        repo_version,
                        max_plugin_tags=await self.max_plugin_tags_loader()
                        if self.max_plugin_tags_loader
                        else 8,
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
            "quarantine_object_missing",
        }:
            risk = "none"
        await self.repository.decide_artifact(
            artifact["id"],
            action="auto_reject",
            target_status=ReviewStatus.REJECTED.value,
            reason=str(error),
            reviewer=None,
            source="system",
            idempotency_key=f"whitelist-package-reject:{artifact['id']}",
            rejection_code=error.code,
            risk_level=risk,
            notification=artifact_status_event(
                artifact,
                "artifact_publish_failed",
                f"publish-failed:{error.code}",
                {"code": error.code},
            ),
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
            "suppress_email": _mapping_or_empty(job.get("payload")).get("suppress_email") is True,
        }
        expected_cdn_generation = int(
            _mapping_or_empty(job.get("payload")).get("cdn_generation") or 0
        )
        if artifact["review_status"] != ReviewStatus.APPROVED.value:
            raise JobExecutionError(
                "artifact_not_approved", "Artifact is not approved", retryable=False
            )
        current_publication = str(artifact["publication_status"])
        payload = _mapping_or_empty(job.get("payload"))
        check_publish_payload(artifact, payload)
        if artifact.get("approval_payload") is not None:
            check_publish_payload(artifact, artifact["approval_payload"])
        try:
            hosting_mode = str(artifact.get("hosting_mode") or "git")
            plugin_name = str(artifact.get("plugin_name") or artifact["plugin_id"])
            repo_name = (
                plugin_name_key(plugin_name)
                if hosting_mode == "zip"
                else github_repo_name(str(artifact["source_repo"]))
            )
            published_key = build_published_key(
                author_id=str(artifact.get("owner_user_id") or ""),
                repo_name=repo_name,
                version=str(artifact["version"]),
                plugin_name=plugin_name_key(plugin_name) if hosting_mode == "zip" else plugin_name,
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
        hosting_mode = str(artifact.get("hosting_mode") or "git")
        if (
            _mapping_or_empty(artifact.get("submitted_by_snapshot")).get("repository_authorization")
            or hosting_mode == "zip"
        ):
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
        old_logo_key = str(artifact.get("plugin_logo_object_key") or "")
        created_keys: list[str] = []
        try:
            zip_assets = await _prepare_zip_publication_assets(
                self.storage, artifact, verified_archive, created_keys
            )
            if verified_archive is None:
                published = await self.storage.publish_if_absent(
                    str(artifact["quarantine_key"]),
                    published_key,
                    str(artifact["archive_sha256"]),
                    expected_size_bytes=int(artifact["size_bytes"]),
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
                published_metadata=zip_assets,
                expected_repo=(
                    ""
                    if hosting_mode == "zip"
                    else authorization["repo"]
                    if authorization
                    else artifact["plugin_repo"]
                ),
                expected_owner_user_id=(
                    authorization["owner_user_id"] if authorization else artifact["owner_user_id"]
                ),
            )
            if result is None:
                raise JobExecutionError(
                    "artifact_not_found", "Artifact disappeared during publish", retryable=False
                )
            if hosting_mode == "zip":
                invalidate = getattr(self, "seo_cache_invalidator", None)
                if callable(invalidate):
                    invalidate()
            new_logo_key = str(zip_assets.get("logo_object_key") or "")
            if old_logo_key and old_logo_key != new_logo_key:
                try:
                    await self._cleanup_logo(artifact, old_logo_key)
                except (ArtifactStorageError, JobExecutionError):
                    LOGGER.exception(
                        "Failed to clean up previous logo for %s", artifact["plugin_id"]
                    )
                    store = getattr(self.repository, "store", None)
                    if store is not None and hasattr(store, "enqueue_zip_cleanup"):
                        try:
                            await store_call(
                                store, "enqueue_zip_cleanup", old_logo_key, "published"
                            )
                        except Exception:
                            LOGGER.exception(
                                "Failed to queue previous logo cleanup for %s",
                                artifact["plugin_id"],
                            )
        except Exception:
            await self.repository.enqueue_job(
                {
                    "artifact_id": artifact["id"],
                    "type": JobType.CLEANUP_ORPHAN.value,
                    "payload": {
                        "published_key": published_key,
                        "asset_keys": created_keys,
                    },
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
        key = str(_mapping_or_empty(job.get("payload")).get("published_key") or "")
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
        for asset_key in _mapping_or_empty(job.get("payload")).get("asset_keys") or []:
            artifact = await self._artifact_for_job(job)
            await self._cleanup_logo(artifact, str(asset_key))

    async def _cleanup_logo(self, artifact: Mapping[str, Any], key: str) -> None:
        if not key.startswith(f"plugin-assets/{artifact['plugin_id']}/logo/"):
            return
        if not await self.repository.cleanup_orphan(
            artifact["id"], key, self.storage.revoke_published
        ):
            raise JobExecutionError("publication_in_progress", "插件图标正在发布", retryable=True)

    async def _artifact_for_job(
        self, job: Mapping[str, Any], *, publication: bool = False
    ) -> dict[str, Any]:
        artifact_id = str(job.get("artifact_id") or "")
        loader: Callable[[str], Awaitable[dict[str, Any] | None]] = (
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
                "suppress_email": _mapping_or_empty(job.get("payload")).get("suppress_email")
                is True,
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
            artifact_status_event(artifact, event_type, suffix, extra)
        )


def _job_failure(error: Exception) -> tuple[str, bool]:
    if isinstance(error, JobExecutionError):
        return error.code, error.retryable
    if isinstance(error, ExternalReviewProtocolError):
        return error.error_code, error.status_code in {429, 503}
    if isinstance(error, ArtifactStorageError):
        return error.code, error.retryable or error.code == "quarantine_object_missing"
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
        timestamp = str(isoformat()) if callable(isoformat) else str(data_updated_at)
        timestamp = timestamp.replace("+00:00", "Z")
    return {
        "ready": bool(ready),
        "reason": str(reason or "").strip(),
        "version": str(version or "").strip(),
        "data_updated_at": timestamp,
    }


def _utc_dt(value: Any) -> datetime | None:
    if value in {None, ""}:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _deadline_reached(now: datetime, deadline: datetime | None) -> bool:
    return deadline is not None and now >= deadline


def _timeout_classification(
    *,
    phase: str,
    now: datetime,
    queue_deadline_at: datetime | None,
    execution_deadline_at: datetime | None,
    deadline_at: datetime | None,
) -> tuple[str, str, str]:
    if phase in {"pending_dispatch", "queued"} and _deadline_reached(now, queue_deadline_at):
        return "queue_timeout", "queue_timeout", "queue_timeout"
    if phase == "running" and _deadline_reached(now, execution_deadline_at):
        return "execution_timeout", "execution_timeout", "execution_timeout"
    if _deadline_reached(now, deadline_at):
        return "external_review_timeout", "external_review_timeout", "external_review_timeout"
    return "external_review_timeout", "external_review_timeout", "external_review_timeout"
