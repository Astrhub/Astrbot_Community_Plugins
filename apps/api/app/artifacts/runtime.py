from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import ValidationError

from ..config import (
    ArtifactSettings,
    MarketReviewSettings,
    Settings,
    resolve_market_review_settings,
    plugin_tag_limit,
)
from ..github_app_recheck import store_call
from ..object_storage.models import StoragePurpose
from .archive import ArchivePrechecker
from .github_source import GithubSourceClient, RepositoryTokenLoader
from .jobs import ArtifactJobRunner, worker_id
from .models import DecisionAction, DecisionSource, JobStatus, JobType, ReviewRunType
from .notifications import ArtifactNotificationDispatcher
from .policy import (
    RETIRED_POLICY_STAGES,
    ReviewPolicyStage,
    ReviewPolicyV1,
    is_declaration_free_policy,
    parse_review_policy,
    policy_matches_sha256,
)
from .policy_service import (
    _external_instance_issues,
    _required_external_components,
    check_external_reviewer_readiness,
)
from .publication_authorization import PublicationAuthorizationClient
from .repository import InMemoryArtifactRepository, PgArtifactRepository
from .service import ArtifactService
from .storage import create_artifact_storage

LOGGER = logging.getLogger(__name__)


def _as_mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


@dataclass(slots=True)
class ArtifactRuntime:
    """Application-owned artifact components without an in-process worker."""

    config: ArtifactSettings
    settings: Settings
    database_url: str
    store: Any
    github_api_token: str = ""
    github_token_loader: RepositoryTokenLoader | None = None
    allow_in_memory_artifacts: bool = False
    worker_execution_enabled: bool = False
    started: bool = False
    generation: int = 0
    repository: Any | None = None
    storage: Any | None = None
    object_storage: Any | None = None
    storage_refresh: Any | None = None
    service: Any | None = None
    job_runner: Any | None = None
    external_review_client: Any | None = None
    clock: Callable[[], datetime] | None = None
    _component_errors: list[str] = field(default_factory=list)

    @property
    def configuration_errors(self) -> tuple[str, ...]:
        return (*self.config.validation_errors(self.database_url), *self._component_errors)

    @property
    def components_configured(self) -> bool:
        return all(
            component is not None
            for component in (self.repository, self.storage, self.service, self.job_runner)
        )

    @property
    def available(self) -> bool:
        return (
            self.config.enabled
            and self.started
            and self.components_configured
            and not self.configuration_errors
        )

    async def start(self, store: Any) -> None:
        self.rebind_store(store)
        if not self.components_configured:
            self._component_errors.clear()
        if self.config.enabled and not self.configuration_errors and not self.components_configured:
            if not hasattr(store, "_pool") and not self.allow_in_memory_artifacts:
                self.set_component_error("postgresql_artifact_store_required")
                self.started = True
                return
            try:
                repository = (
                    PgArtifactRepository(store)
                    if hasattr(store, "_pool")
                    else InMemoryArtifactRepository(store)
                )
                shared_object_storage = self.object_storage
                if shared_object_storage is not None and not (
                    shared_object_storage.get_binding(StoragePurpose.ARTIFACT_QUARANTINE)
                    is not None
                    and shared_object_storage.get_binding(StoragePurpose.ARTIFACT_PUBLISHED)
                    is not None
                ):
                    shared_object_storage = None
                storage = create_artifact_storage(
                    self.config,
                    object_storage=shared_object_storage,
                    master_key=self.settings.oauth_credential_key,
                )
                service = ArtifactService(
                    repository=repository,
                    storage=storage,
                    github=GithubSourceClient(
                        "" if self.github_token_loader else self.github_api_token,
                        token_loader=self.github_token_loader,
                    ),
                    max_upload_bytes=self.config.max_upload_bytes,
                    max_files=self.config.max_files,
                    lease_seconds=self.config.job_lease_seconds,
                )
                identity = worker_id()
                notifications = ArtifactNotificationDispatcher(
                    repository=repository,
                    store=store,
                    settings=self.settings,
                    worker_id=identity,
                    lease_seconds=self.config.job_lease_seconds,
                )
                job_runner = ArtifactJobRunner(
                    repository=repository,
                    storage=storage,
                    prechecker=ArchivePrechecker(self.config),
                    max_plugin_tags_loader=self._max_plugin_tags,
                    review_settings_loader=self._review_settings,
                    worker_id=identity,
                    lease_seconds=self.config.job_lease_seconds,
                    poll_seconds=self.config.worker_poll_seconds,
                    notification_dispatcher=notifications,
                    advanced_review_enabled=(
                        self.config.review.enabled or self.settings.market_review_mode == "external"
                    ),
                    auto_approve_enabled=self.config.review.auto_approve_enabled,
                    runtime_image_digest=self.config.external_review.runtime_image_digest,
                    publication_authorizer=PublicationAuthorizationClient(
                        self.settings.artifact_authorization_url,
                        self.settings.artifact_authorization_token,
                    ),
                    storage_refresh=self.storage_refresh,
                    external_review_settings=self.config.external_review,
                    external_review_client=self.external_review_client,
                    redis_client=getattr(store, "redis", None),
                    clock=self.clock,
                )
                self.attach_components(
                    repository=repository,
                    storage=storage,
                    service=service,
                    job_runner=job_runner,
                )
            except Exception:
                self.set_component_error("artifact_components_initialization_failed")
        self.started = True

    async def _max_plugin_tags(self) -> int:
        options = await store_call(self.store, "list_options")
        return plugin_tag_limit(options.get("MAX_PLUGIN_TAGS"), self.settings.max_plugin_tags)

    async def _review_settings(self) -> MarketReviewSettings:
        options: Mapping[str, object] = {}
        options_failed = False
        if self.store is not None and hasattr(self.store, "list_options"):
            try:
                raw = await store_call(self.store, "list_options")
                options = _as_mapping(raw)
            except Exception:
                options_failed = True
        if self.settings is None:
            return MarketReviewSettings(
                mode="external",
                auto_approve_enabled=bool(
                    getattr(self.config.review, "auto_approve_enabled", False)
                ),
                explicit=False,
            )
        resolved = resolve_market_review_settings(self.settings, options)
        if options_failed and resolved.mode == "off":
            return MarketReviewSettings(mode="manual", auto_approve_enabled=False, explicit=True)
        if options_failed and resolved.auto_approve_enabled:
            return MarketReviewSettings(
                mode=resolved.mode,
                auto_approve_enabled=False,
                explicit=resolved.explicit,
            )
        return resolved

    async def close(self) -> None:
        self.started = False
        for component in (self.job_runner, self.service, self.storage, self.repository):
            close = getattr(component, "close", None)
            if close:
                result = close()
                if hasattr(result, "__await__"):
                    await result

    def rebind_store(self, store: Any) -> None:
        self.store = store
        self.generation += 1
        rebind = getattr(self.repository, "rebind_store", None)
        if rebind:
            rebind(store)
        rebind_runner = getattr(self.job_runner, "rebind_store", None)
        if rebind_runner:
            rebind_runner(store)

    def update_settings(self, settings: Settings) -> None:
        self.settings = settings
        self.config = settings.artifacts
        self.database_url = settings.database_url
        self.github_api_token = settings.github_api_token
        dispatcher = getattr(self.job_runner, "notification_dispatcher", None)
        if dispatcher is not None:
            dispatcher.settings = settings
        if self.job_runner is not None:
            self.job_runner.configure_advanced_review(
                self.config.review.enabled or self.settings.market_review_mode == "external",
                auto_approve_enabled=self.config.review.auto_approve_enabled,
            )
            update_ext = getattr(self.job_runner, "update_external_review_settings", None)
            if update_ext is not None:
                update_ext(self.config.external_review)

    def attach_components(
        self,
        *,
        repository: Any,
        storage: Any,
        service: Any,
        job_runner: Any,
        object_storage: Any | None = None,
    ) -> None:
        self.repository = repository
        self.storage = storage
        self.object_storage = (
            object_storage
            if object_storage is not None
            else getattr(storage, "object_storage", None)
        )
        self.service = service
        self.job_runner = job_runner
        self._component_errors.clear()

    def set_component_error(self, code: str) -> None:
        if code not in self._component_errors:
            self._component_errors.append(code)

    def public_status(self) -> dict[str, object]:
        status = self.config.public_status(self.database_url)
        status.update(
            {
                "available": self.available,
                "started": self.started,
                "components_configured": self.components_configured,
                "worker_mode": "external",
                "worker_configured": self.job_runner is not None,
                # API 进程不把“已配置”冒充为外部 Worker 存活。
                "worker_ready": False,
                "storage_ready": self.storage is not None,
                "configuration_errors": list(self.configuration_errors),
            }
        )
        return status

    async def health_status(self) -> dict[str, object]:
        status = self.public_status()
        heartbeats, heartbeat_error = await self._review_heartbeats()
        status["worker_ready"] = any(
            item.get("worker_kind") == "artifact_worker" and item.get("live") is True
            for item in heartbeats
        )
        review = await self._review_health_status(
            heartbeats=heartbeats,
            heartbeat_error=heartbeat_error,
        )
        status["review"] = {
            "mode": str(
                review.get("mode") or getattr(self.settings, "market_review_mode", "external")
            ),
            "enabled": bool(review.get("enabled")),
            "configured": bool(review.get("configured")),
            "ready": bool(review.get("ready")),
            "degraded": bool(review.get("degraded")),
            "auto_approve_enabled": bool(review.get("auto_approve_enabled")),
        }
        return status

    async def _review_health_status(
        self,
        *,
        heartbeats: list[dict[str, Any]] | None = None,
        heartbeat_error: bool = False,
    ) -> dict[str, object]:
        review_settings = await self._review_settings()
        review = self.config.review.public_status()
        review["mode"] = review_settings.mode
        review["auto_approve_enabled"] = review_settings.auto_approve_enabled

        if review_settings.mode == "off":
            components = {
                name: _health_component(enabled=False, configured=False, ready=False, reasons=[])
                for name in ("runtime", "llm", "clamav", "yara", "dependency")
            }
            components["policy"] = _health_component(
                enabled=False, configured=True, ready=True, reasons=[]
            )
            review.update(
                {
                    "enabled": False,
                    "configured": True,
                    "ready": True,
                    "degraded": False,
                    "auto_approve_enabled": False,
                    "policy_auto_approve_enabled": False,
                    "auto_approve_effective": True,
                    "components": components,
                }
            )
            return review

        if not self.config.review.enabled and review_settings.mode != "external":
            return review
        if self.repository is None:
            return _finalize_review_status(
                review,
                policy=_health_component(
                    enabled=True,
                    configured=False,
                    ready=False,
                    reasons=["policy_repository_unavailable"],
                ),
                policy_model=None,
                tool_health={},
                config=self.config,
            )
        try:
            active = await self.repository.get_active_review_policy()
        except Exception:
            return _finalize_review_status(
                review,
                policy=_health_component(
                    enabled=True,
                    configured=False,
                    ready=False,
                    reasons=["active_policy_lookup_failed"],
                ),
                policy_model=None,
                tool_health={},
                config=self.config,
            )

        if review_settings.mode == "manual":
            components = {
                name: _health_component(enabled=False, configured=False, ready=False, reasons=[])
                for name in ("runtime", "llm", "clamav", "yara", "dependency")
            }
            components["policy"] = _health_component(
                enabled=True, configured=True, ready=True, reasons=[]
            )
            review.update(
                {
                    "enabled": True,
                    "configured": True,
                    "ready": True,
                    "degraded": False,
                    "auto_approve_enabled": False,
                    "policy_auto_approve_enabled": False,
                    "auto_approve_effective": False,
                    "components": components,
                }
            )
            return review

        declaration_free_policy = False
        if active is not None:
            try:
                declaration_free_policy = is_declaration_free_policy(active.get("policy") or {})
            except (TypeError, ValueError, ValidationError):
                declaration_free_policy = False
        if review_settings.mode == "external" and (active is None or declaration_free_policy):
            resolved_heartbeats = heartbeats
            if resolved_heartbeats is None:
                resolved_heartbeats, heartbeat_error = await self._review_heartbeats()
            ext_configured = self.config.external_review.configured
            ext_reasons = (
                [] if ext_configured else list(self.config.external_review.validation_errors())
            )
            workers = _worker_health_projection(
                resolved_heartbeats,
                heartbeat_error=heartbeat_error,
                reviewer_id=self.config.external_review.reviewer_id,
            )
            ext_worker = next(
                (item for item in workers if item.get("kind") == "external_reviewer"),
                None,
            )
            ext_ready = bool(ext_configured and ext_worker and ext_worker.get("ready"))
            policy_reasons = list(ext_reasons)
            if ext_configured and not ext_ready and ext_worker:
                policy_reasons.extend(str(item) for item in ext_worker.get("reasons") or [])
            components = {
                name: _health_component(enabled=False, configured=False, ready=False, reasons=[])
                for name in ("runtime", "llm", "clamav", "yara", "dependency")
            }
            components["policy"] = _health_component(
                enabled=True,
                configured=ext_configured,
                ready=ext_ready,
                reasons=policy_reasons,
            )
            review.update(
                {
                    "enabled": True,
                    "configured": ext_configured,
                    "ready": ext_ready,
                    "degraded": not ext_ready,
                    "auto_approve_enabled": review_settings.auto_approve_enabled,
                    "policy_auto_approve_enabled": review_settings.auto_approve_enabled,
                    "auto_approve_effective": bool(
                        review_settings.auto_approve_enabled and ext_ready
                    ),
                    "components": components,
                }
            )
            return review

        if not active:
            return _finalize_review_status(
                review,
                policy=_health_component(
                    enabled=True,
                    configured=False,
                    ready=False,
                    reasons=["active_policy_missing"],
                ),
                policy_model=None,
                tool_health={},
                config=self.config,
            )

        policy_model: ReviewPolicyV1 | None = None
        reasons: list[str] = []
        try:
            policy_model = parse_review_policy(active.get("policy") or {})
        except ValidationError:
            reasons.append("active_policy_schema_invalid")
        if policy_model:
            if (
                policy_model.metadata_runtime
                and not self.config.external_review.runtime_image_digest
            ):
                reasons.append("runtime_image_digest_missing")
            summary = dict(active.get("validation_summary") or {})
            if summary.get("valid") is not True:
                reasons.append("active_policy_not_validated")
            if str(summary.get("policy_sha256") or "") != str(active.get("policy_sha256") or ""):
                reasons.append("active_policy_validation_stale")
            if not policy_matches_sha256(policy_model, str(active.get("policy_sha256") or "")):
                reasons.append("active_policy_hash_mismatch")
        policy_component = _health_component(
            enabled=True,
            configured=not reasons,
            ready=not reasons,
            reasons=reasons,
        )
        resolved_heartbeats = heartbeats
        if resolved_heartbeats is None:
            resolved_heartbeats, heartbeat_error = await self._review_heartbeats()
        latest_runs = await self._latest_tool_runs()
        tool_health = _resolved_tool_health(
            policy_model,
            resolved_heartbeats,
            latest_runs,
            heartbeat_error=heartbeat_error,
            require_freshness=True,
            reviewer_id=self.config.external_review.reviewer_id,
            now=self.clock() if self.clock else None,
        )
        return _finalize_review_status(
            review,
            policy=policy_component,
            policy_model=policy_model if not reasons else None,
            tool_health=tool_health,
            config=self.config,
            remote_tools=not self.worker_execution_enabled,
        )

    async def review_policy_readiness_issues(
        self,
        policy: ReviewPolicyV1,
    ) -> list[dict[str, str]]:
        review_settings = await self._review_settings()
        if review_settings.mode != "external":
            return []
        if self.repository is None:
            return [
                {
                    "path": "tools.external_reviewer",
                    "code": "external_reviewer_heartbeat_unavailable",
                    "message": "External reviewer heartbeat storage is unavailable",
                }
            ]
        now = self.clock() if self.clock else None
        issues = await check_external_reviewer_readiness(
            self.repository,
            policy,
            reviewer_id=self.config.external_review.reviewer_id,
            now=now,
        )
        if policy.metadata_runtime and not self.config.external_review.runtime_image_digest:
            issues.append(
                {
                    "path": "metadata_runtime",
                    "code": "runtime_image_digest_missing",
                    "message": "Configure EXTERNAL_REVIEW_RUNTIME_IMAGE_DIGEST on API and worker",
                }
            )
        if not self.config.review.enabled:
            issues.append(
                {
                    "path": "policy",
                    "code": "advanced_review_disabled",
                    "message": "Advanced review must be enabled before activating a policy",
                }
            )
        return issues[:100]

    async def review_operations_status(self) -> dict[str, Any]:
        now = (self.clock() if self.clock else datetime.now(UTC)).astimezone(UTC)
        heartbeats, heartbeat_error = await self._review_heartbeats()
        review = await self._review_health_status(
            heartbeats=heartbeats,
            heartbeat_error=heartbeat_error,
        )
        latest_runs = await self._latest_tool_runs()
        active = None
        if self.repository is not None:
            try:
                active = await self.repository.get_active_review_policy()
            except Exception:
                active = None
        policy_model = None
        if active:
            try:
                policy_model = parse_review_policy(active.get("policy") or {})
            except ValidationError:
                policy_model = None
        tool_health = _resolved_tool_health(
            policy_model,
            heartbeats,
            latest_runs,
            heartbeat_error=heartbeat_error,
            require_freshness=True,
            reviewer_id=self.config.external_review.reviewer_id,
            now=now,
        )
        snapshot = _empty_observability_snapshot(now - timedelta(hours=24))
        metrics_available = False
        if self.repository is not None:
            try:
                snapshot = await self.repository.get_review_observability_snapshot(
                    now - timedelta(hours=24)
                )
                metrics_available = True
            except Exception as exc:
                LOGGER.warning("Artifact review metrics unavailable: %s", type(exc).__name__)
        workers = _worker_health_projection(
            heartbeats,
            heartbeat_error=heartbeat_error,
            reviewer_id=self.config.external_review.reviewer_id,
        )
        oldest = _parse_timestamp(snapshot.get("oldest_queued_at"))
        alert_after = self.config.external_review.queue_wait_alert_seconds
        if oldest and (now - oldest).total_seconds() >= alert_after:
            for worker in workers:
                if worker["kind"] == "external_reviewer":
                    worker["reasons"].append("external_review_queue_wait_exceeded")
                    worker.update(status="degraded", ready=False, degraded=True)
        return {
            "health": {
                "review": review,
                "workers": workers,
                "tools": _tool_health_projection(review, tool_health, active),
            },
            "metrics": _metrics_projection(
                snapshot,
                collected_at=now,
                available=metrics_available,
            ),
        }

    async def _review_heartbeats(self) -> tuple[list[dict[str, Any]], bool]:
        if self.repository is None:
            return [], True
        list_heartbeats = getattr(self.repository, "list_review_worker_heartbeats", None)
        if list_heartbeats is None:
            return [], True
        try:
            heartbeat_rows: list[dict[str, Any]] = list(await list_heartbeats(100))
            return heartbeat_rows, False
        except Exception:
            return [], True

    async def _latest_tool_runs(self) -> list[dict[str, Any]]:
        if self.repository is None:
            return []
        list_runs = getattr(self.repository, "list_latest_review_tool_runs", None)
        if list_runs is None:
            return []
        try:
            runs: list[dict[str, Any]] = list(await list_runs())
            return runs
        except Exception:
            return []


def build_artifact_runtime(
    settings: Settings,
    store: Any,
    *,
    allow_in_memory_artifacts: bool = True,
    worker_execution_enabled: bool = False,
    object_storage: Any | None = None,
    storage_refresh: Any | None = None,
    external_review_client: Any | None = None,
    clock: Callable[[], datetime] | None = None,
) -> ArtifactRuntime:
    """Build the shared runtime shell without starting an in-process worker."""
    return ArtifactRuntime(
        config=settings.artifacts,
        settings=settings,
        database_url=settings.database_url,
        store=store,
        github_api_token=settings.github_api_token,
        allow_in_memory_artifacts=allow_in_memory_artifacts,
        worker_execution_enabled=worker_execution_enabled,
        object_storage=object_storage,
        storage_refresh=storage_refresh,
        external_review_client=external_review_client,
        clock=clock,
    )


def _finalize_review_status(
    review: dict[str, object],
    *,
    policy: Mapping[str, object],
    policy_model: ReviewPolicyV1 | None,
    tool_health: Mapping[str, Mapping[str, object]],
    config: ArtifactSettings,
    remote_tools: bool = False,
) -> dict[str, object]:
    components: dict[str, object] = dict(_as_mapping(review.get("components")))
    components["policy"] = policy
    extra_not_ready = False
    if policy_model:
        required = set(policy_model.external_stages)
        policy_tools = {
            "runtime": (
                ReviewPolicyStage.RUNTIME in required
                or bool(policy_model.runtime_targets or policy_model.metadata_runtime)
            ),
            "llm": policy_model.llm.enabled or policy_model.category.enabled,
            "clamav": policy_model.malware.clamav or ReviewPolicyStage.CLAMAV in required,
            "yara": bool(policy_model.malware.yara_ruleset) or ReviewPolicyStage.YARA in required,
            "dependency": (
                policy_model.dependency.enabled or ReviewPolicyStage.DEPENDENCY in required
            ),
        }
        ext_configured = config.external_review.configured or remote_tools
        for name, enabled in policy_tools.items():
            if not enabled:
                components[name] = _health_component(
                    enabled=False,
                    configured=False,
                    ready=False,
                    reasons=[],
                )
                continue
            if name == "clamav":
                components[name] = _health_component(
                    enabled=True,
                    configured=False,
                    ready=False,
                    reasons=["retired_policy_clamav"],
                )
                continue
            if name == "llm":
                retired = any(
                    stage in RETIRED_POLICY_STAGES
                    for stage in (
                        ReviewPolicyStage.CATEGORY,
                        ReviewPolicyStage.LLM_PACKAGE,
                        ReviewPolicyStage.LLM_FILE,
                        ReviewPolicyStage.LLM_SUMMARY,
                    )
                    if stage in required
                )
                components[name] = _health_component(
                    enabled=True,
                    configured=False,
                    ready=False,
                    reasons=["retired_policy_llm"] if retired else ["legacy_llm_retired"],
                )
                continue
            configuration = {
                "enabled": True,
                "configured": ext_configured,
                "reasons": []
                if ext_configured
                else list(config.external_review.validation_errors()),
            }
            components[name] = _tool_component(
                name,
                enabled=True,
                configuration=configuration,
                reference_errors=[],
                health=tool_health.get(name),
            )
        ocr_required = ReviewPolicyStage.OCR_DEEP_REVIEW in required or (
            policy_model.ocr is not None and policy_model.ocr.mode == "required"
        )
        for remote_name in _REMOTE_TOOL_NAMES:
            if remote_name == "pyright_typecheck":
                continue
            if remote_name == "ocr_deep_review" and not ocr_required:
                continue
            remote_entry = tool_health.get(remote_name)
            if isinstance(remote_entry, Mapping) and remote_entry.get("enabled"):
                if not remote_entry.get("ready"):
                    extra_not_ready = True

    enabled_components = [
        _as_mapping(component)
        for component in components.values()
        if isinstance(component, Mapping) and component.get("enabled")
    ]
    configured_all = bool(policy.get("ready")) and all(
        bool(component.get("configured")) for component in enabled_components
    )
    ready_all = (
        bool(policy.get("ready"))
        and all(bool(component.get("ready")) for component in enabled_components)
        and not extra_not_ready
    )
    review.update(
        {
            "configured": configured_all,
            "ready": ready_all,
            "degraded": not ready_all,
            "components": components,
            "policy_auto_approve_enabled": bool(policy_model and policy_model.routing.auto_approve),
            "auto_approve_effective": bool(
                policy_model
                and policy_model.routing.auto_approve
                and bool(review.get("auto_approve_enabled", config.review.auto_approve_enabled))
                and ready_all
            ),
        }
    )
    return review


def _tool_component(
    name: str,
    *,
    enabled: bool,
    configuration: Mapping[str, object],
    reference_errors: list[str],
    health: Mapping[str, object] | None,
) -> dict[str, object]:
    if not enabled:
        return _health_component(
            enabled=False,
            configured=False,
            ready=False,
            reasons=[],
        )
    reasons = _string_list(configuration.get("reasons"))
    if not configuration.get("enabled"):
        reasons = [f"{name}_disabled"]
    reasons.extend(reference_errors)
    configured = bool(configuration.get("configured")) and not reference_errors
    ready = configured and bool((health or {}).get("ready"))
    if configured and health is None:
        reasons = ["health_unknown"]
    elif configured and not ready:
        reason = str((health or {}).get("reason") or "tool_degraded")
        reasons = [reason]
    elif ready:
        reasons = []
    return _health_component(
        enabled=True,
        configured=configured,
        ready=ready,
        reasons=reasons,
    )


def _health_component(
    *,
    enabled: bool,
    configured: bool,
    ready: bool,
    reasons: list[str],
) -> dict[str, object]:
    status = "disabled"
    if enabled:
        status = "ready" if ready else "degraded"
    return {
        "enabled": enabled,
        "configured": configured,
        "ready": ready,
        "degraded": enabled and not ready,
        "status": status,
        "reasons": reasons,
    }


_TOOL_HEARTBEAT_SOURCE = {
    "runtime": (("external_reviewer", "runtime"),),
    "llm": (),
    "clamav": (),
    "yara": (("external_reviewer", "yara_offline"),),
    "dependency": (("external_reviewer", "osv_dependency"),),
    "archive_verify": (("external_reviewer", "archive_verify"),),
    "static_ast_graph": (("external_reviewer", "static_ast_graph"),),
    "yara_offline": (("external_reviewer", "yara_offline"),),
    "osv_dependency": (("external_reviewer", "osv_dependency"),),
    "egress_observation": (("external_reviewer", "egress_observation"),),
    "decision_model": (("external_reviewer", "decision_model"),),
    "triage_small_llm": (("external_reviewer", "triage_small_llm"),),
    "ocr_deep_review": (("external_reviewer", "ocr_deep_review"),),
    "pyright_typecheck": (("external_reviewer", "pyright_typecheck"),),
}
_REMOTE_TOOL_NAMES = (
    "archive_verify",
    "static_ast_graph",
    "yara_offline",
    "osv_dependency",
    "egress_observation",
    "decision_model",
    "triage_small_llm",
    "ocr_deep_review",
    "pyright_typecheck",
)
_REMOTE_TOOL_RUN_TYPES = {
    "runtime": {"runtime"},
    "archive_verify": {"archive_verify"},
    "static_ast_graph": {"static", "import_graph"},
    "yara_offline": {"yara"},
    "yara": {"yara"},
    "osv_dependency": {"dependency"},
    "dependency": {"dependency"},
    "egress_observation": {"egress_observation"},
    "decision_model": {"decision_model"},
    "triage_small_llm": {"triage_small_llm"},
    "ocr_deep_review": {"ocr_deep_review"},
    "pyright_typecheck": {"pyright_typecheck"},
}
_TOOL_NAMES = (
    "policy",
    "runtime",
    "llm",
    "clamav",
    "yara",
    "dependency",
    *_REMOTE_TOOL_NAMES,
)
_WORKER_KINDS = ("artifact_worker", "external_reviewer", "runtime_runner")
_RUN_TYPES = frozenset(item.value for item in ReviewRunType)
_JOB_TYPES = frozenset(item.value for item in JobType)
_JOB_STATUSES = frozenset(item.value for item in JobStatus)
_DECISION_ACTIONS = frozenset(item.value for item in DecisionAction)
_DECISION_SOURCES = frozenset(item.value for item in DecisionSource)


def _resolved_tool_health(
    policy: ReviewPolicyV1 | None,
    heartbeats: list[dict[str, Any]],
    latest_runs: list[dict[str, Any]],
    *,
    heartbeat_error: bool,
    require_freshness: bool,
    reviewer_id: str = "",
    now: datetime | None = None,
) -> dict[str, dict[str, object]]:
    reference_now = (now or datetime.now(UTC)).astimezone(UTC)
    selected_row = _select_reviewer_heartbeat(
        heartbeats,
        policy=policy,
        reviewer_id=reviewer_id,
        require_freshness=require_freshness,
        now=reference_now,
    )
    target_reviewer_id = str(reviewer_id or "").strip()
    has_reviewer_rows = any(
        item.get("worker_kind") == "external_reviewer"
        and (not target_reviewer_id or str(item.get("worker_id") or "") == target_reviewer_id)
        for item in heartbeats
    )
    detail_reason = (
        "external_reviewer_heartbeat_stale"
        if has_reviewer_rows
        else "external_reviewer_heartbeat_missing"
    )
    result: dict[str, dict[str, object]] = {
        name: _heartbeat_component_status(
            name,
            selected_row,
            heartbeat_error=heartbeat_error,
            detail_reason=detail_reason,
        )
        for name in _TOOL_HEARTBEAT_SOURCE
    }
    if policy is None:
        result["pyright_typecheck"]["enabled"] = True
        return result

    required = set(policy.external_stages)
    enabled = {
        "runtime": (
            ReviewPolicyStage.RUNTIME in required
            or bool(policy.runtime_targets or policy.metadata_runtime)
        ),
        "llm": policy.llm.enabled or policy.category.enabled,
        "clamav": policy.malware.clamav or ReviewPolicyStage.CLAMAV in required,
        "yara": bool(policy.malware.yara_ruleset) or ReviewPolicyStage.YARA in required,
        "dependency": policy.dependency.enabled or ReviewPolicyStage.DEPENDENCY in required,
        "archive_verify": ReviewPolicyStage.ARCHIVE_VERIFY in required,
        "static_ast_graph": (
            ReviewPolicyStage.STATIC in required or ReviewPolicyStage.IMPORT_GRAPH in required
        ),
        "yara_offline": bool(policy.malware.yara_ruleset) or ReviewPolicyStage.YARA in required,
        "osv_dependency": policy.dependency.enabled or ReviewPolicyStage.DEPENDENCY in required,
        "egress_observation": (
            ReviewPolicyStage.EGRESS_OBSERVATION in required
            or (policy.egress_observation is not None and policy.egress_observation.enabled)
        ),
        "triage_small_llm": ReviewPolicyStage.TRIAGE_SMALL_LLM in required,
        "decision_model": ReviewPolicyStage.DECISION_MODEL in required,
        "ocr_deep_review": (
            ReviewPolicyStage.OCR_DEEP_REVIEW in required
            or (policy.ocr is not None and policy.ocr.mode != "disabled")
        ),
        "pyright_typecheck": True,
    }
    for name, is_enabled in enabled.items():
        result[name]["enabled"] = is_enabled
        if not is_enabled:
            continue
        latest = _latest_run_for_tool(name, latest_runs)
        if latest and not result[name].get("version"):
            result[name]["version"] = str(
                latest.get("tool_version") or latest.get("ruleset_version") or ""
            )
        data_updated_at = _tool_data_updated_at(name, result[name], latest)
        result[name]["data_updated_at"] = data_updated_at
        freshness = _freshness_status(name, data_updated_at, policy, now=reference_now)
        result[name]["freshness"] = freshness
        if require_freshness and freshness in {"unknown", "stale"}:
            result[name]["ready"] = False
            result[name]["reason"] = f"{name}_data_{freshness}"
    return result


def _select_reviewer_heartbeat(
    heartbeats: list[dict[str, Any]],
    *,
    policy: ReviewPolicyV1 | None,
    reviewer_id: str,
    require_freshness: bool,
    now: datetime,
) -> dict[str, Any] | None:
    target_reviewer_id = str(reviewer_id or "").strip()
    ready_rows: list[dict[str, Any]] = []
    for row in heartbeats:
        if row.get("worker_kind") != "external_reviewer" or row.get("live") is not True:
            continue
        if target_reviewer_id and str(row.get("worker_id") or "") != target_reviewer_id:
            continue
        components = _as_mapping(row.get("components"))
        reviewer = _as_mapping(components.get("reviewer"))
        if reviewer.get("ready") is True:
            ready_rows.append(row)
    if not ready_rows:
        return None
    if policy is None:
        return ready_rows[0]

    required_components = _required_external_components(policy)
    freshness_targets: list[tuple[str, int]] = []
    if require_freshness:
        if policy.malware.yara_ruleset or ReviewPolicyStage.YARA in policy.required_stages:
            freshness_targets.append(("yara_offline", policy.malware.max_database_age_hours))
        if "osv_dependency" in required_components:
            freshness_targets.append(("osv_dependency", policy.dependency.max_data_age_hours))

    candidates: list[tuple[int, int]] = []
    for index, row in enumerate(ready_rows):
        issues = _external_instance_issues(
            row,
            required_components=required_components,
            freshness_targets=freshness_targets,
            moment=now,
        )
        candidates.append((len(issues), index))
    return ready_rows[min(candidates)[1]]


def _heartbeat_component_status(
    name: str,
    row: Mapping[str, Any] | None,
    *,
    heartbeat_error: bool,
    detail_reason: str = "external_reviewer_heartbeat_missing",
) -> dict[str, object]:
    if heartbeat_error:
        return {
            "ready": False,
            "reason": "health_lookup_failed",
            "version": "",
            "data_updated_at": "",
            "freshness": "unknown",
            "observed_at": "",
        }
    sources = _TOOL_HEARTBEAT_SOURCE[name]
    components = _as_mapping(row.get("components")) if row is not None else {}
    component: Mapping[str, object] | None = None
    if sources:
        raw_component = components.get(sources[0][1])
        if isinstance(raw_component, Mapping):
            component = _as_mapping(raw_component)
    if component is not None:
        ready = component.get("ready") is True
        data_updated_at = str(component.get("data_updated_at") or "")
        if (
            not data_updated_at
            and name in {"yara_offline", "yara", "osv_dependency", "dependency"}
            and row is not None
            and row.get("ruleset_updated_at")
            and component.get("data_updated_at_independent") is not True
        ):
            parsed = _parse_timestamp(row.get("ruleset_updated_at"))
            if parsed is not None:
                data_updated_at = parsed.isoformat().replace("+00:00", "Z")
        return {
            "ready": ready,
            "reason": str(component.get("reason") or ("" if ready else f"{name}_degraded")),
            "version": str(component.get("version") or ""),
            "data_updated_at": data_updated_at,
            "data_updated_at_independent": component.get("data_updated_at_independent") is True,
            "freshness": "unknown",
            "observed_at": str(row.get("observed_at") or "") if row is not None else "",
        }
    return {
        "ready": False,
        "reason": "health_unknown",
        "detail_reason": detail_reason,
        "version": "",
        "data_updated_at": "",
        "freshness": "unknown",
        "observed_at": "",
    }


def _latest_run_for_tool(
    name: str,
    latest_runs: list[dict[str, Any]],
) -> dict[str, Any] | None:
    run_types = _REMOTE_TOOL_RUN_TYPES.get(name) or {
        "llm": {"llm_package", "llm_file", "llm_summary"},
        "clamav": {"clamav"},
    }.get(name, set())
    if not run_types:
        return None
    matches = [item for item in latest_runs if item.get("type") in run_types]
    matches.sort(
        key=lambda item: (
            _parse_timestamp(item.get("completed_at") or item.get("created_at"))
            or datetime.fromtimestamp(0, UTC)
        ),
        reverse=True,
    )
    return matches[0] if matches else None


def _tool_data_updated_at(
    name: str,
    health: Mapping[str, object],
    latest: Mapping[str, Any] | None,
) -> str:
    observed = _parse_timestamp(str(health.get("data_updated_at") or ""))
    return observed.isoformat().replace("+00:00", "Z") if observed else ""


def _freshness_status(
    name: str,
    value: str,
    policy: ReviewPolicyV1,
    *,
    now: datetime | None = None,
) -> str:
    if name not in {"yara_offline", "yara", "osv_dependency", "dependency"}:
        return "not_applicable"
    observed = _parse_timestamp(value)
    if observed is None:
        return "unknown"
    reference = (now or datetime.now(UTC)).astimezone(UTC)
    max_age = (
        policy.malware.max_database_age_hours
        if name in {"yara_offline", "yara"}
        else policy.dependency.max_data_age_hours
    )
    if observed > reference + timedelta(minutes=5):
        return "stale"
    return "current" if reference - observed <= timedelta(hours=max_age) else "stale"


def _worker_health_reasons(
    worker_kind: str,
    rows: list[dict[str, Any]],
    live: list[dict[str, Any]],
    *,
    heartbeat_error: bool,
) -> list[str]:
    if heartbeat_error:
        return ["health_lookup_failed"]
    if not live:
        return [f"{worker_kind}_heartbeat_stale" if rows else f"{worker_kind}_heartbeat_missing"]
    if worker_kind != "external_reviewer":
        return []
    reason = ""
    for item in live:
        components = _as_mapping(item.get("components"))
        component = _as_mapping(components.get("reviewer"))
        if not component:
            continue
        if component.get("ready") is True:
            return []
        if not reason:
            reason = str(component.get("reason") or "")
    return [reason or "external_reviewer_not_ready"]


def _worker_health_projection(
    heartbeats: list[dict[str, Any]],
    *,
    heartbeat_error: bool,
    reviewer_id: str = "",
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for worker_kind in _WORKER_KINDS:
        rows = [
            item
            for item in heartbeats
            if item.get("worker_kind") == worker_kind
            and (
                worker_kind != "external_reviewer"
                or not reviewer_id
                or str(item.get("worker_id") or "") == reviewer_id
            )
        ]
        live = [item for item in rows if item.get("live") is True]
        observed = [
            value for value in (_parse_timestamp(item.get("observed_at")) for item in rows) if value
        ]
        reasons = _worker_health_reasons(worker_kind, rows, live, heartbeat_error=heartbeat_error)
        ready = not reasons
        result.append(
            {
                "kind": worker_kind,
                "status": "ready" if ready else "degraded",
                "ready": ready,
                "degraded": not ready,
                "live_instances": len(live),
                "stale_instances": len(rows) - len(live),
                "capacity": sum(int(item.get("capacity") or 0) for item in live),
                "active_count": sum(int(item.get("active_count") or 0) for item in live),
                "queue_length": sum(int(item.get("queue_length") or 0) for item in live),
                "last_observed_at": (
                    max(observed).isoformat().replace("+00:00", "Z") if observed else None
                ),
                "reasons": reasons,
            }
        )
    return result


def _tool_health_projection(
    review: Mapping[str, object],
    tool_health: Mapping[str, Mapping[str, object]],
    active_policy: Mapping[str, object] | None,
) -> list[dict[str, Any]]:
    components = _as_mapping(review.get("components"))
    result: list[dict[str, Any]] = []
    for name in _TOOL_NAMES:
        health = tool_health.get(name) or {}
        component: Mapping[str, object]
        if name in _REMOTE_TOOL_NAMES:
            enabled = bool(health.get("enabled"))
            ready = enabled and bool(health.get("ready"))
            status = "disabled" if not enabled else ("ready" if ready else "degraded")
            reasons = (
                [] if (not enabled or ready) else [str(health.get("reason") or "health_unknown")]
            )
            component = {
                "enabled": enabled,
                "configured": enabled,
                "ready": ready,
                "degraded": enabled and not ready,
                "status": status,
                "reasons": reasons,
            }
        else:
            raw_component = components.get(name)
            if isinstance(raw_component, Mapping):
                component = _as_mapping(raw_component)
            else:
                component = _health_component(
                    enabled=False,
                    configured=False,
                    ready=False,
                    reasons=[],
                )
        result.append(
            {
                "name": name,
                "enabled": bool(component.get("enabled")),
                "configured": bool(component.get("configured")),
                "ready": bool(component.get("ready")),
                "degraded": bool(component.get("degraded")),
                "status": str(component.get("status") or "disabled"),
                "reasons": [item[:96] for item in _string_list(component.get("reasons"))],
                "version": (
                    str(active_policy.get("version") or "")
                    if name == "policy" and active_policy
                    else str(health.get("version") or "")
                ),
                "data_updated_at": str(health.get("data_updated_at") or "") or None,
                "freshness": (
                    "current"
                    if name == "policy" and component.get("ready")
                    else (
                        "not_applicable"
                        if not component.get("enabled")
                        else str(health.get("freshness") or "unknown")
                    )
                ),
                "observed_at": str(health.get("observed_at") or "") or None,
            }
        )
    return result


def _empty_observability_snapshot(window_started_at: datetime) -> dict[str, Any]:
    return {
        "window_started_at": window_started_at,
        "queue": [],
        "stages": [],
        "manual_wait": {
            "waiting_count": 0,
            "average_wait_seconds": 0,
            "max_wait_seconds": 0,
        },
        "routing": [],
        "revoke": [],
    }


def _metrics_projection(
    snapshot: Mapping[str, Any],
    *,
    collected_at: datetime,
    available: bool,
) -> dict[str, Any]:
    queue = [
        {
            "job_type": str(item.get("type")),
            "status": str(item.get("status")),
            "count": max(0, int(item.get("count") or 0)),
        }
        for item in snapshot.get("queue") or []
        if isinstance(item, Mapping)
        and item.get("type") in _JOB_TYPES
        and item.get("status") in _JOB_STATUSES
    ]
    stages = [
        {
            "run_type": str(item.get("type")),
            "sample_count": max(0, int(item.get("sample_count") or 0)),
            "failure_count": max(0, int(item.get("failure_count") or 0)),
            "timeout_count": max(0, int(item.get("timeout_count") or 0)),
            "average_duration_ms": max(0.0, float(item.get("average_duration_ms") or 0)),
            "p95_duration_ms": max(0.0, float(item.get("p95_duration_ms") or 0)),
        }
        for item in snapshot.get("stages") or []
        if isinstance(item, Mapping) and item.get("type") in _RUN_TYPES
    ]
    routing = [
        {
            "action": str(item.get("action")),
            "source": str(item.get("source")),
            "count": max(0, int(item.get("count") or 0)),
        }
        for item in snapshot.get("routing") or []
        if isinstance(item, Mapping)
        and item.get("action") in _DECISION_ACTIONS
        and item.get("source") in _DECISION_SOURCES
    ]
    revoke = [
        {
            "status": str(item.get("status")),
            "count": max(0, int(item.get("count") or 0)),
        }
        for item in snapshot.get("revoke") or []
        if isinstance(item, Mapping) and item.get("status") in _JOB_STATUSES
    ]
    manual = snapshot.get("manual_wait")
    manual = manual if isinstance(manual, Mapping) else {}
    started_at = _parse_timestamp(snapshot.get("window_started_at")) or (
        collected_at - timedelta(hours=24)
    )
    return {
        "available": available,
        "window_started_at": started_at.isoformat().replace("+00:00", "Z"),
        "collected_at": collected_at.isoformat().replace("+00:00", "Z"),
        "queue": queue,
        "stages": stages,
        "manual_wait": {
            "waiting_count": max(0, int(manual.get("waiting_count") or 0)),
            "average_wait_seconds": max(0.0, float(manual.get("average_wait_seconds") or 0)),
            "max_wait_seconds": max(0.0, float(manual.get("max_wait_seconds") or 0)),
        },
        "routing": routing,
        "revoke": revoke,
    }


def _parse_timestamp(value: Any) -> datetime | None:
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
        return None
    return parsed.astimezone(UTC)
