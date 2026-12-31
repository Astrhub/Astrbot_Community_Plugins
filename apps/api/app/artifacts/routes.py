from __future__ import annotations

import asyncio
import hashlib
import inspect
import unicodedata
import re
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request, Response
from pydantic import ValidationError
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException
from starlette.types import Message

from ..auth import PluginManagementAccess, is_admin, is_core_admin, resolve_plugin_management_access
from ..config import Settings
from ..github_authorization import require_plugin_repository_access, require_repository_access
from ..github_app_recheck import store_call
from ..oauth_identities import (
    can_submit_zip_plugin,
    has_submission_authorization,
    is_developer_tier,
    resolve_account_tier,
)
from ..plugin_identity import PluginIdentityConflict
from ..store import ZipSubmissionConflict
from ..plugin_name import PLUGIN_NAME_INVALID_MESSAGE, is_valid_plugin_name
from .archive import PrecheckError, normalize_supported_git_repo
from .author_rereview import request_author_rereview, request_author_upload_rereview
from .comments import ReviewCommentError
from .content import ArtifactContentError
from .external_review import (
    ExternalReviewProtocolError,
    handle_archive_download,
    handle_review_callback,
    handle_reviewer_heartbeat,
)
from .findings import StableRiskError
from .github_source import GithubSourceError
from .history import ReviewHistoryError
from .maintenance import require_review_intake
from .models import ArtifactStateError
from .policy import parse_review_policy, policy_is_external_compatible
from .policy_service import (
    ReviewPolicyPermissionError,
    ReviewPolicyService,
    ReviewPolicyServiceError,
    redacted_policy_diff,
)
from .schemas import (
    ActiveReviewPolicyResponse,
    ArtifactDecisionPayload,
    ArtifactDetailResponse,
    ArtifactDiffContentResponse,
    ArtifactDiffListResponse,
    ArtifactEnvelope,
    ArtifactFileContentResponse,
    ArtifactFileListResponse,
    ArtifactGroup,
    ArtifactGroupQuery,
    ArtifactPolicyMigratePayload,
    ArtifactQueuePage,
    ArtifactQueueQuery,
    ArtifactRevokePayload,
    AuthorRereviewPayload,
    AuthorRereviewResult,
    GithubArtifactSubmission,
    ManualReviewPayload,
    PluginRegistrationPayload,
    PublicArtifact,
    ReviewCommentAddressedPayload,
    ReviewCommentBodyMutationPayload,
    ReviewCommentCreatePayload,
    ReviewCommentEnvelope,
    ReviewCommentListResponse,
    ReviewCommentStateMutationPayload,
    ReviewContextResponse,
    ReviewFindingListResponse,
    ReviewHistoryResponse,
    ReviewOperationsResponse,
    ReviewPolicyDraftPayload,
    ReviewPolicyEnvelope,
    ReviewPolicyListResponse,
    ReviewPolicyTransitionPayload,
    ReviewPolicyValidatePayload,
    ReviewRunListResponse,
    StableRiskPayload,
    StableRiskResponse,
    ZipPrecheckResponse,
)
from .service import (
    ArtifactService,
    ArtifactServiceError,
    public_artifact,
    public_review_finding,
    public_review_run,
    public_review_decision,
)
from .storage import ArtifactStorageError
from .zip_precheck import ZipPrecheckFailure, inspect_zip_upload

ZIP_FILENAME_PATTERN = re.compile(r"\.zip$", re.IGNORECASE)
PRIVATE_READ_HEADERS = {
    "Cache-Control": "no-store, private",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
}


def build_artifact_router(
    *, runtime_settings_for_app: Callable[[FastAPI], Awaitable[Settings]]
) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/v1/artifacts/{artifact_id}/review-context",
        tags=["reviews"],
        response_model=ReviewContextResponse,
    )
    async def review_context(request: Request, artifact_id: str) -> dict[str, Any]:
        service = _require_service(request)
        artifact = await _visible_artifact(service, artifact_id, await _require_user(request))
        return {
            "artifact": public_artifact(artifact),
            "decisions": [
                public_review_decision(item)
                for item in await service.repository.list_review_decisions(artifact_id)
            ],
        }

    @router.post(
        "/v1/artifacts/{artifact_id}/author-rereview",
        tags=["artifacts"],
        summary="所有者从登记仓库默认分支重新拉取源码或复用现有 ZIP 重审",
        response_model=AuthorRereviewResult,
        status_code=202,
        responses={429: {"description": "同一所有者在滚动 3600 秒内已发起 5 次重审"}},
    )
    async def author_rereview(
        request: Request, artifact_id: str, payload: AuthorRereviewPayload
    ) -> dict[str, Any]:
        service = _require_service(request)
        actor = await _require_user(request)
        _ensure_submission_allowed(actor)
        require_review_intake(request.app.state.artifact_runtime)
        if request.query_params:
            raise _http_error(422, "unexpected_query", "此端点不接受查询参数")
        try:
            return await request_author_rereview(
                request,
                service,
                actor,
                artifact_id,
                payload.idempotency_key,
                mode=payload.mode,
                max_plugin_tags=(await runtime_settings_for_app(request.app)).max_plugin_tags,
            )
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.get("/v1/admin/artifacts/{artifact_id}/retry-review-preview", tags=["reviews"])
    async def retry_review_preview(request: Request, artifact_id: str) -> dict[str, Any]:
        service = _require_service(request)
        artifact = await _visible_artifact(service, artifact_id, await _require_admin(request))
        jobs = await service.repository.list_artifact_jobs(artifact_id)
        active_request = await service.repository.get_active_external_review_request(artifact_id)
        policy_version_id = artifact.get("policy_version_id")
        policy_compatible = True
        if policy_version_id:
            policy_row = await service.repository.get_review_policy(str(policy_version_id))
            if policy_row is None:
                policy_compatible = False
            else:
                try:
                    parsed = parse_review_policy(policy_row.get("policy") or {})
                    policy_compatible, _ = policy_is_external_compatible(parsed)
                except Exception:
                    policy_compatible = False
        return {
            "artifact_id": artifact_id,
            "archive_sha256": artifact["archive_sha256"],
            "policy_version_id": policy_version_id,
            "policy_compatible": policy_compatible,
            "running": (
                any(
                    job["status"] == "running" and job.get("stage_name") != "runtime:shadow"
                    for job in jobs
                )
                or active_request is not None
            ),
            "runs": [
                public_review_run(run)
                for run in await service.repository.list_review_runs(artifact_id)
            ],
        }

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/review-action",
        tags=["reviews"],
        response_model=ArtifactEnvelope,
    )
    async def manual_review_action(
        request: Request, artifact_id: str, payload: ManualReviewPayload
    ) -> dict[str, Any]:
        service = _require_service(request)
        actor = await _require_admin(request)
        if payload.action == "retry_review":
            require_review_intake(request.app.state.artifact_runtime)
        try:
            artifact = await service.repository.review_action(
                artifact_id,
                actor=actor,
                **payload.model_dump(),
            )
            if artifact is None:
                raise _http_error(404, "artifact_not_found", "Artifact 不存在")
            return {"artifact": public_artifact(artifact)}
        except ValueError as exc:
            messages = {
                "review_still_running": "仍有扫描任务运行，请等待结束后重跑；人工放行不受此限制",
                "external_review_active": "仍有在途外部审查请求，请等待结束后再重试审查",
                "artifact_policy_incompatible": "当前版本绑定的审查策略包含已退役阶段，请先由核心管理员迁移策略",
                "review_policy_unavailable": "当前版本绑定的审查策略不可用，请先由核心管理员迁移策略",
                "artifact_not_reviewable": "版本状态已变化，请刷新后重试",
                "artifact_manifest_missing": "插件包尚未完成结构与完整性校验，暂不能发布",
                "review_confirmation_required": "请确认人工决定",
                "self_approval_forbidden": "持有该插件协作者授权的管理员不能代为批准",
                "review_version_mismatch": "送审目标与插件包内的版本不一致",
                "review_snapshot_incomplete": "缺少可核实的提交包或来源快照",
                "review_target_changed": "这个版本已选定其他工件或源码，不能放行当前包",
                "review_target_unconfirmed": "这个版本的固定源码尚未绑定到具体工件",
                "approved_version_conflict": "这个版本号已有其他工件获批",
                "published_version_conflict": "这个版本号已经发布过，不能替换原包",
                "cdn_disabled_or_changed": "CDN 已关闭或授权已变化",
                "artifact_identity_changed": "提交包已变化，请刷新后确认",
                "idempotency_key_conflict": "重复请求内容不一致，请刷新后重试",
            }
            code = getattr(exc, "code", str(exc))
            status = 403 if code == "self_approval_forbidden" else 409
            raise _http_error(status, code, messages.get(code, "审查操作未通过校验")) from exc

    @router.post(
        "/v1/plugins/registrations",
        tags=["artifacts"],
        summary="登记插件身份",
    )
    async def register_plugin(
        request: Request, payload: PluginRegistrationPayload
    ) -> dict[str, Any]:
        _require_service(request)
        user = await _require_user(request)
        _ensure_submission_allowed(user)
        store = request.app.state.store
        if not is_admin(user) and not await has_submission_authorization(store, user):
            raise _http_error(
                403,
                "oauth_binding_required",
                "请先绑定 OAuth 账号或 GitHub App 安装后再登记插件",
            )
        data = payload.model_dump()
        data["category_explicit"] = "category" in payload.model_fields_set
        try:
            canonical_repo = normalize_supported_git_repo(data["repo"])
        except PrecheckError as exc:
            raise _http_error(400, exc.code, str(exc)) from exc
        if not is_valid_plugin_name(data["name"]):
            raise _http_error(400, "plugin_name_invalid", PLUGIN_NAME_INVALID_MESSAGE)
        proof = await require_repository_access(request, user, canonical_repo, admin_override=True)
        data["repo"] = proof["repo"]
        data["repo_provider"] = str(proof.get("provider") or "")
        data["repo_external_id"] = str(proof.get("repo_external_id") or proof.get("id") or "")
        data["normalized_repo"] = str(proof.get("normalized_repo") or canonical_repo)
        try:
            plugin = await _call_store(request, "register_plugin", user, data)
            if not isinstance(plugin, dict):
                raise _http_error(500, "plugin_registration_failed", "插件登记结果无效")
            from ..cdn import CdnSubscriptions

            if not plugin.get("cdn_enabled", True):
                raise _http_error(409, "cdn_disabled", "请先在个人界面开启社区源 CDN")
            plugin = await CdnSubscriptions(request.app.state.store).configure(
                plugin["id"],
                enabled=True,
                actor=user,
                authorization=(
                    None
                    if plugin.get("cdn_whitelist") is True and proof.get("mode") == "site_admin"
                    else proof
                ),
                queue_review=False,
            )
        except PermissionError as exc:
            raise _http_error(403, "plugin_owner_mismatch", "插件已由其他用户登记") from exc
        return {"plugin": plugin}

    @router.post(
        "/v1/plugins/zip/precheck",
        tags=["user"],
        summary="预检插件 ZIP",
        response_model=ZipPrecheckResponse,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file"],
                            "properties": {
                                "file": {"type": "string", "format": "binary"},
                                "plugin_id": {"type": "string"},
                            },
                        }
                    }
                },
            }
        },
    )
    async def precheck_zip(request: Request, response: Response) -> dict[str, Any]:
        user = await _require_user(request, read_only=True)
        _private_read_headers(response)
        _ensure_submission_allowed(user)
        store = request.app.state.store
        if not user.get("email_verified_at") and not is_developer_tier(
            await resolve_account_tier(store, user)
        ):
            raise _http_error(403, "email_verification_required", "请先在个人设置中完成邮箱验证")
        config = request.app.state.artifact_runtime.config
        await _enforce_rate_limit(request, user, "zip_precheck", config.zip_precheck_rpm)
        with tempfile.TemporaryDirectory(prefix="zip-precheck-") as directory:
            archive_path = Path(directory) / "source.zip"
            plugin_id = await _save_precheck_upload(request, archive_path, config.max_upload_bytes)
            settings = await runtime_settings_for_app(request.app)
            if not plugin_id and not settings.market_submissions_enabled:
                raise HTTPException(status_code=403, detail="Plugin submissions are closed")
            plugin: dict[str, Any] = {}
            if plugin_id:
                plugin, _ = await _managed_plugin(request, plugin_id, user)
            try:
                report = await inspect_zip_upload(
                    archive_path,
                    config,
                    plugin=plugin or {"hosting_mode": "zip"},
                    max_plugin_tags=settings.max_plugin_tags,
                    raise_on_invalid=False,
                )
            except Exception as exc:
                _raise_artifact_error(exc)
        return report.to_dict()

    @router.post(
        "/v1/plugins/zip/submissions",
        tags=["user"],
        status_code=202,
        summary="提交纯 ZIP 插件",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file"],
                            "properties": {
                                "file": {"type": "string", "format": "binary"},
                                "category": {"type": "string"},
                                "idempotency_key": {
                                    "type": "string",
                                    "maxLength": 128,
                                    "pattern": r"^[^\x00-\x1f\x7f\x80-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]*$",
                                },
                            },
                        }
                    }
                },
            }
        },
    )
    async def submit_zip_plugin(request: Request, response: Response) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request, read_only=True)
        _private_read_headers(response)
        _ensure_submission_allowed(user)
        settings = await runtime_settings_for_app(request.app)
        if not settings.market_submissions_enabled:
            raise HTTPException(status_code=403, detail="Plugin submissions are closed")
        store = request.app.state.store
        tier = await resolve_account_tier(store, user)
        if not can_submit_zip_plugin(user, tier):
            raise _http_error(403, "email_verification_required", "请先完成邮箱验证")
        require_review_intake(request.app.state.artifact_runtime)
        config = request.app.state.artifact_runtime.config
        await _enforce_rate_limit(request, user, "zip_submission", config.zip_submission_rpm)
        with tempfile.TemporaryDirectory(prefix="zip-submission-") as directory:
            archive_path = Path(directory) / "source.zip"
            fields = await _save_upload_form(request, archive_path, config.max_upload_bytes)
            key = _validate_idempotency_key(fields["idempotency_key"])
            with archive_path.open("rb") as source:
                digest = await asyncio.to_thread(hashlib.file_digest, source, "sha256")
            try:
                result = await service.submit_zip_plugin(
                    user=user,
                    archive_path=archive_path,
                    config=config,
                    max_plugin_tags=settings.max_plugin_tags,
                    category=fields["category"],
                    archive_sha256=digest.hexdigest(),
                    key=key.strip(),
                )
            except ZipSubmissionConflict as exc:
                raise _http_error(409, exc.code, str(exc)) from exc
            except PluginIdentityConflict as exc:
                raise _http_error(409, "plugin_name_taken", str(exc)) from exc
            except Exception as exc:
                _raise_artifact_error(exc)
        return result

    @router.post(
        "/v1/plugins/{plugin_id}/artifacts/upload",
        tags=["artifacts"],
        summary="上传插件 ZIP",
        status_code=202,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file"],
                            "properties": {
                                "file": {"type": "string", "format": "binary"},
                                "supersedes_artifact_id": {"type": "string"},
                                "mode": {"type": "string"},
                                "target_artifact_id": {"type": "string"},
                                "idempotency_key": {"type": "string", "maxLength": 128},
                            },
                        }
                    }
                },
            }
        },
    )
    async def upload_artifact(
        request: Request,
        plugin_id: str,
    ) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        _ensure_submission_allowed(user)
        require_review_intake(request.app.state.artifact_runtime)
        await _enforce_submission_rate_limit(request, user)
        plugin = await _owned_plugin(request, plugin_id, user)
        config = request.app.state.artifact_runtime.config
        settings = await runtime_settings_for_app(request.app)
        with tempfile.TemporaryDirectory(prefix="artifact-upload-route-") as directory:
            archive_path = Path(directory) / "source.zip"
            fields = await _save_upload_form(request, archive_path, config.max_upload_bytes)
            _validate_idempotency_key(fields["idempotency_key"])
            cleaned_mode = fields["mode"]
            cleaned_target = fields["target_artifact_id"]
            cleaned_key = fields["idempotency_key"].strip()
            cleaned_supersedes = fields["supersedes_artifact_id"]
            try:
                if cleaned_mode or cleaned_target or cleaned_key:
                    if (
                        cleaned_mode != "upload_new"
                        or cleaned_supersedes
                        or not cleaned_target
                        or not cleaned_key
                    ):
                        raise _http_error(
                            400,
                            "invalid_rereview_mode",
                            "上传重审仅支持 mode=upload_new 并提供 target_artifact_id 与 idempotency_key",
                        )
                    try:
                        parsed_key = uuid.UUID(cleaned_key)
                    except ValueError as exc:
                        raise _http_error(
                            400,
                            "invalid_rereview_mode",
                            "上传重审的 idempotency_key 必须为合法 UUID",
                        ) from exc
                    return await request_author_upload_rereview(
                        request,
                        service,
                        user,
                        plugin_id,
                        cleaned_target,
                        parsed_key,
                        stream=_path_stream(archive_path),
                        filename=fields["filename"],
                        max_plugin_tags=settings.max_plugin_tags,
                    )
                artifact = await service.submit_upload(
                    plugin=plugin,
                    user=user,
                    stream=_path_stream(archive_path),
                    supersedes_artifact_id=cleaned_supersedes,
                    precheck_config=config,
                    max_plugin_tags=settings.max_plugin_tags,
                )
                return {"artifact": artifact}
            except Exception as exc:
                _raise_artifact_error(exc)

    @router.post(
        "/v1/plugins/{plugin_id}/artifacts/github",
        tags=["artifacts"],
        summary="从 GitHub 创建插件包",
        status_code=202,
    )
    async def submit_github_artifact(
        request: Request,
        plugin_id: str,
        payload: GithubArtifactSubmission,
    ) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        _ensure_submission_allowed(user)
        require_review_intake(request.app.state.artifact_runtime)
        await _enforce_submission_rate_limit(request, user)
        plugin = await _owned_plugin(request, plugin_id, user)
        if plugin.get("hosting_mode") == "zip":
            raise _http_error(400, "zip_plugin_git_unsupported", "纯 ZIP 插件不支持 Git 拉包")
        try:
            artifact = await service.submit_github(
                plugin=plugin,
                user=user,
                source_ref=payload.source_ref,
                supersedes_artifact_id=payload.supersedes_artifact_id,
            )
        except Exception as exc:
            _raise_artifact_error(exc)
        return {"artifact": artifact}

    @router.get(
        "/v1/me/artifacts",
        tags=["artifacts"],
        summary="我的插件版本",
    )
    async def my_artifacts(
        request: Request,
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        store = request.app.state.store
        tier = await resolve_account_tier(store, user)
        if not is_developer_tier(tier) and not await store_call(
            store, "has_any_active_incoming_plugin_grant", str(user["id"])
        ):
            raise _http_error(
                403,
                "developer_required",
                "仅开发者及以上身份可访问插件审查工作台",
            )
        items = await service.repository.list_user_artifacts(str(user["id"]), limit, offset)
        return {
            "items": [public_artifact(item) for item in items],
            "limit": limit,
            "offset": offset,
        }

    @router.get(
        "/v1/artifacts/{artifact_id}",
        tags=["artifacts"],
        summary="查看插件版本审查详情",
        response_model=ArtifactDetailResponse,
    )
    async def artifact_detail(request: Request, artifact_id: str) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        artifact = await _visible_artifact(service, artifact_id, user)
        return await service.artifact_detail(artifact, include_diagnostics=is_admin(user))

    @router.get(
        "/v1/artifacts/{artifact_id}/runs",
        tags=["artifacts"],
        summary="查看自动审查运行记录",
        response_model=ReviewRunListResponse,
    )
    async def artifact_runs(request: Request, artifact_id: str) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        await _visible_artifact(service, artifact_id, user)
        return {
            "items": [
                public_review_run(run, include_diagnostics=is_admin(user))
                for run in await service.repository.list_review_runs(
                    artifact_id, include_shadow=True
                )
            ]
        }

    @router.get(
        "/v1/artifacts/{artifact_id}/findings",
        tags=["artifacts"],
        summary="查看结构化风险发现",
        response_model=ReviewFindingListResponse,
    )
    async def artifact_findings(request: Request, artifact_id: str) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        await _visible_artifact(service, artifact_id, user)
        return {
            "items": [
                public_review_finding(finding)
                for finding in await service.repository.list_findings(artifact_id)
            ]
        }

    @router.get(
        "/v1/artifacts/{artifact_id}/files",
        tags=["artifacts"],
        summary="查看 Artifact 文件树",
        response_model=ArtifactFileListResponse,
    )
    async def artifact_files(
        request: Request,
        response: Response,
        artifact_id: str,
        limit: int = Query(default=200),
        offset: int = Query(default=0),
    ) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        artifact = await _visible_artifact(service, artifact_id, user)
        _private_read_headers(response)
        try:
            return await service.artifact_files(artifact, limit=limit, offset=offset)
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.get(
        "/v1/artifacts/{artifact_id}/history",
        tags=["artifacts"],
        summary="查看 Artifact 审查时间线",
        response_model=ReviewHistoryResponse,
    )
    async def artifact_history(
        request: Request,
        response: Response,
        artifact_id: str,
        limit: int = Query(default=30),
        cursor: str = Query(default="", max_length=1000),
    ) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        artifact = await _visible_artifact(service, artifact_id, user)
        _private_read_headers(response)
        try:
            return await service.artifact_history(artifact, limit=limit, cursor=cursor)
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.get(
        "/v1/artifacts/{artifact_id}/files/{file_id}/content",
        tags=["artifacts"],
        summary="分页读取 Artifact 文本文件",
        response_model=ArtifactFileContentResponse,
    )
    async def artifact_file_content(
        request: Request,
        response: Response,
        artifact_id: str,
        file_id: str,
        start_line: int = Query(default=1),
        line_limit: int = Query(default=200),
    ) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        artifact = await _visible_artifact(service, artifact_id, user)
        _private_read_headers(response)
        try:
            return await service.artifact_file_content(
                artifact,
                file_id,
                start_line=start_line,
                line_limit=line_limit,
            )
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.get(
        "/v1/artifacts/{artifact_id}/diff",
        tags=["artifacts"],
        summary="查看 Artifact 文件差异",
        response_model=ArtifactDiffListResponse,
    )
    async def artifact_diffs(
        request: Request,
        response: Response,
        artifact_id: str,
        limit: int = Query(default=200),
        offset: int = Query(default=0),
    ) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        artifact = await _visible_artifact(service, artifact_id, user)
        _private_read_headers(response)
        try:
            return await service.artifact_diffs(artifact, limit=limit, offset=offset)
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.get(
        "/v1/artifacts/{artifact_id}/diff/{diff_id}",
        tags=["artifacts"],
        summary="读取 Artifact 受限 Diff Hunks",
        response_model=ArtifactDiffContentResponse,
    )
    async def artifact_diff_content(
        request: Request,
        response: Response,
        artifact_id: str,
        diff_id: str,
        hunk_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        artifact = await _visible_artifact(service, artifact_id, user)
        _private_read_headers(response)
        try:
            return await service.artifact_diff_content(
                artifact,
                diff_id,
                hunk_id=hunk_id,
            )
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.get(
        "/v1/artifacts/{artifact_id}/comments",
        tags=["artifacts"],
        summary="查看 Artifact 行级审查评论",
        response_model=ReviewCommentListResponse,
    )
    async def artifact_comments(
        request: Request,
        response: Response,
        artifact_id: str,
        limit: int = Query(default=20),
        offset: int = Query(default=0),
    ) -> dict[str, Any]:
        service = _require_service(request)
        user = await _require_user(request)
        artifact = await _visible_artifact(service, artifact_id, user)
        _private_read_headers(response)
        try:
            return await service.artifact_comments(artifact, limit=limit, offset=offset)
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/comments",
        tags=["reviews"],
        summary="创建 Artifact 行级审查评论",
        response_model=ReviewCommentEnvelope,
        status_code=201,
    )
    async def create_artifact_comment(
        request: Request,
        response: Response,
        artifact_id: str,
        payload: ReviewCommentCreatePayload,
    ) -> dict[str, Any]:
        service = _require_service(request)
        actor = await _require_admin(request)
        artifact = await _visible_artifact(service, artifact_id, actor)
        _private_read_headers(response)
        try:
            comment = await service.create_review_comment(
                artifact=artifact,
                actor=actor,
                file_id=payload.file_id,
                side=payload.side,
                line_start=payload.line_start,
                line_end=payload.line_end,
                body=payload.body,
                diff_id=payload.diff_id,
                hunk_id=payload.hunk_id,
                source_thread_id=payload.source_thread_id,
                idempotency_key=_request_idempotency_key(request, payload.idempotency_key),
            )
            return {"comment": comment}
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/artifacts/{artifact_id}/comments/{thread_id}/replies",
        tags=["artifacts"],
        summary="回复 Artifact 审查评论",
        response_model=ReviewCommentEnvelope,
    )
    async def reply_artifact_comment(
        request: Request,
        response: Response,
        artifact_id: str,
        thread_id: str,
        payload: ReviewCommentBodyMutationPayload,
    ) -> dict[str, Any]:
        service = _require_service(request)
        actor = await _require_user(request)
        artifact = await _visible_artifact(service, artifact_id, actor)
        _private_read_headers(response)
        try:
            comment = await service.mutate_review_comment(
                artifact=artifact,
                thread_id=thread_id,
                actor=actor,
                event_type="reply",
                expected_version=payload.expected_version,
                body=payload.body,
                idempotency_key=_request_idempotency_key(request, payload.idempotency_key),
            )
            return {"comment": comment}
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/artifacts/{artifact_id}/comments/{thread_id}/author-addressed",
        tags=["artifacts"],
        summary="标记 Artifact 审查评论已处理",
        response_model=ReviewCommentEnvelope,
    )
    async def address_artifact_comment(
        request: Request,
        response: Response,
        artifact_id: str,
        thread_id: str,
        payload: ReviewCommentAddressedPayload,
    ) -> dict[str, Any]:
        service = _require_service(request)
        actor = await _require_user(request)
        artifact = await _visible_artifact(service, artifact_id, actor)
        _private_read_headers(response)
        try:
            comment = await service.mutate_review_comment(
                artifact=artifact,
                thread_id=thread_id,
                actor=actor,
                event_type="author_addressed",
                expected_version=payload.expected_version,
                body=payload.body,
                idempotency_key=_request_idempotency_key(request, payload.idempotency_key),
            )
            return {"comment": comment}
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/comments/{thread_id}/edit",
        tags=["reviews"],
        summary="编辑自己的 Artifact 审查评论",
        response_model=ReviewCommentEnvelope,
    )
    async def edit_artifact_comment(
        request: Request,
        response: Response,
        artifact_id: str,
        thread_id: str,
        payload: ReviewCommentBodyMutationPayload,
    ) -> dict[str, Any]:
        return await _admin_comment_mutation(
            request,
            response,
            artifact_id,
            thread_id,
            payload.expected_version,
            payload.body,
            _request_idempotency_key(request, payload.idempotency_key),
            "edit",
        )

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/comments/{thread_id}/resolve",
        tags=["reviews"],
        summary="解决 Artifact 审查评论",
        response_model=ReviewCommentEnvelope,
    )
    async def resolve_artifact_comment(
        request: Request,
        response: Response,
        artifact_id: str,
        thread_id: str,
        payload: ReviewCommentStateMutationPayload,
    ) -> dict[str, Any]:
        return await _admin_comment_mutation(
            request,
            response,
            artifact_id,
            thread_id,
            payload.expected_version,
            "",
            _request_idempotency_key(request, payload.idempotency_key),
            "resolve",
        )

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/comments/{thread_id}/reopen",
        tags=["reviews"],
        summary="重开 Artifact 审查评论",
        response_model=ReviewCommentEnvelope,
    )
    async def reopen_artifact_comment(
        request: Request,
        response: Response,
        artifact_id: str,
        thread_id: str,
        payload: ReviewCommentStateMutationPayload,
    ) -> dict[str, Any]:
        return await _admin_comment_mutation(
            request,
            response,
            artifact_id,
            thread_id,
            payload.expected_version,
            "",
            _request_idempotency_key(request, payload.idempotency_key),
            "reopen",
        )

    async def _admin_comment_mutation(
        request: Request,
        response: Response,
        artifact_id: str,
        thread_id: str,
        expected_version: int,
        body: str,
        idempotency_key: str,
        event_type: str,
    ) -> dict[str, Any]:
        service = _require_service(request)
        actor = await _require_admin(request)
        artifact = await _visible_artifact(service, artifact_id, actor)
        _private_read_headers(response)
        try:
            comment = await service.mutate_review_comment(
                artifact=artifact,
                thread_id=thread_id,
                actor=actor,
                event_type=event_type,
                expected_version=expected_version,
                body=body,
                idempotency_key=idempotency_key,
            )
        except Exception as exc:
            _raise_artifact_error(exc)
        return {"comment": comment}

    @router.get(
        "/v1/admin/review-policies/active",
        tags=["reviews"],
        summary="查看当前生效审查策略",
        response_model=ActiveReviewPolicyResponse,
    )
    async def active_review_policy(
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        policy_service = _require_policy_service(request)
        await _require_admin(request)
        _private_read_headers(response)
        try:
            active = await policy_service.repository.get_active_review_policy()
        except Exception as exc:
            raise _http_error(
                503,
                "review_policy_unavailable",
                "Review policy snapshot is temporarily unavailable",
            ) from exc
        return {"policy": _public_review_policy(active) if active else None}

    @router.get(
        "/v1/core-admin/review-policies",
        tags=["core-admin"],
        summary="列出审查策略版本",
        response_model=ReviewPolicyListResponse,
    )
    async def list_review_policies(
        request: Request,
        response: Response,
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        policy_service = _require_policy_service(request)
        await _require_core_admin(request)
        _private_read_headers(response)
        try:
            items = await policy_service.repository.list_review_policies(limit, offset)
        except Exception as exc:
            raise _http_error(
                503,
                "review_policy_unavailable",
                "Review policies are temporarily unavailable",
            ) from exc
        return {
            "items": [_public_review_policy(item) for item in items],
            "limit": limit,
            "offset": offset,
        }

    @router.post(
        "/v1/core-admin/review-policies",
        tags=["core-admin"],
        summary="创建审查策略草稿",
        response_model=ReviewPolicyEnvelope,
        status_code=201,
    )
    async def create_review_policy(
        request: Request,
        response: Response,
        payload: ReviewPolicyDraftPayload,
    ) -> dict[str, Any]:
        policy_service = _require_policy_service(request)
        actor = await _require_core_admin(request)
        _private_read_headers(response)
        try:
            policy = await policy_service.create_draft(
                version=payload.version,
                policy=payload.policy,
                actor=actor,
                request_id=_policy_request_id(request),
                idempotency_key=_policy_idempotency_key(request, payload.idempotency_key),
                reason=payload.reason,
                base_policy_id=payload.base_policy_id,
            )
            return await _policy_envelope(policy_service, policy)
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/core-admin/review-policies/{policy_id}/validate",
        tags=["core-admin"],
        summary="校验审查策略草稿",
        response_model=ReviewPolicyEnvelope,
    )
    async def validate_review_policy(
        request: Request,
        response: Response,
        policy_id: str,
        payload: ReviewPolicyValidatePayload,
    ) -> dict[str, Any]:
        policy_service = _require_policy_service(request)
        actor = await _require_core_admin(request)
        _private_read_headers(response)
        try:
            policy = await policy_service.validate_draft(
                policy_id,
                actor=actor,
                request_id=_policy_request_id(request),
                idempotency_key=_policy_idempotency_key(request, payload.idempotency_key),
                reason=payload.reason,
            )
            return await _policy_envelope(policy_service, policy)
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/core-admin/review-policies/{policy_id}/activate",
        tags=["core-admin"],
        summary="激活审查策略",
        response_model=ReviewPolicyEnvelope,
    )
    async def activate_review_policy(
        request: Request,
        response: Response,
        policy_id: str,
        payload: ReviewPolicyTransitionPayload,
    ) -> dict[str, Any]:
        return await _transition_policy(
            request,
            response,
            policy_id,
            payload,
            action="activate",
        )

    @router.post(
        "/v1/core-admin/review-policies/{policy_id}/retire",
        tags=["core-admin"],
        summary="退役审查策略",
        response_model=ReviewPolicyEnvelope,
    )
    async def retire_review_policy(
        request: Request,
        response: Response,
        policy_id: str,
        payload: ReviewPolicyTransitionPayload,
    ) -> dict[str, Any]:
        return await _transition_policy(
            request,
            response,
            policy_id,
            payload,
            action="retire",
        )

    @router.post(
        "/v1/core-admin/review-policies/{policy_id}/rollback",
        tags=["core-admin"],
        summary="回滚到审查策略版本",
        response_model=ReviewPolicyEnvelope,
    )
    async def rollback_review_policy(
        request: Request,
        response: Response,
        policy_id: str,
        payload: ReviewPolicyTransitionPayload,
    ) -> dict[str, Any]:
        return await _transition_policy(
            request,
            response,
            policy_id,
            payload,
            action="rollback",
        )

    @router.post(
        "/v1/core-admin/artifacts/{artifact_id}/migrate-policy",
        tags=["core-admin"],
        summary="迁移审查中版本到兼容审查策略",
        response_model=ArtifactEnvelope,
    )
    async def migrate_artifact_policy(
        request: Request,
        response: Response,
        artifact_id: str,
        payload: ArtifactPolicyMigratePayload,
    ) -> dict[str, Any]:
        policy_service = _require_policy_service(request)
        actor = await _require_core_admin(request)
        _private_read_headers(response)
        try:
            migrated = await policy_service.migrate_artifact_snapshot(
                artifact_id,
                payload.target_policy_id,
                actor=actor,
                request_id=_policy_request_id(request),
                idempotency_key=_policy_idempotency_key(request, payload.idempotency_key),
                reason=payload.reason,
            )
            return {"artifact": public_artifact(migrated)}
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.get(
        "/v1/core-admin/review-tools/health",
        tags=["core-admin"],
        summary="查看审查工具健康与指标",
        response_model=ReviewOperationsResponse,
    )
    async def review_tools_health(
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        _require_service(request)
        await _require_core_admin(request)
        _private_read_headers(response)
        return await request.app.state.artifact_runtime.review_operations_status()

    @router.get(
        "/v1/admin/artifact-groups",
        tags=["reviews"],
        summary="按插件查看版本审查队列",
        response_model=ArtifactQueuePage[ArtifactGroup],
    )
    async def admin_artifact_groups(
        request: Request, query: Annotated[ArtifactGroupQuery, Query()]
    ) -> ArtifactQueuePage[ArtifactGroup]:
        await _require_admin(request)
        return await _require_service(request).repository.list_artifact_groups(query)

    @router.get(
        "/v1/admin/artifact-groups/{plugin_id}/versions",
        tags=["reviews"],
        summary="查看插件的匹配版本",
        response_model=ArtifactQueuePage[PublicArtifact],
    )
    async def admin_artifact_group_versions(
        request: Request, plugin_id: str, query: Annotated[ArtifactQueueQuery, Query()]
    ) -> dict[str, Any]:
        await _require_admin(request)
        repository = _require_service(request).repository
        rows = await repository.list_artifact_group_versions(plugin_id, query)
        return _queue_page(query, [public_artifact(row) for row in rows])

    @router.get(
        "/v1/admin/artifacts",
        tags=["reviews"],
        summary="待审 Artifact 队列",
    )
    async def admin_artifacts(
        request: Request,
        review_status: str = Query(default=""),
        risk_level: str = Query(default=""),
        limit: int = Query(default=50, ge=1, le=100),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        service = _require_service(request)
        await _require_admin(request)
        items = await service.repository.list_review_queue(
            review_status=review_status,
            risk_level=risk_level,
            limit=limit,
            offset=offset,
        )
        return {
            "items": [public_artifact(item) for item in items],
            "limit": limit,
            "offset": offset,
        }

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/findings/{finding_id}/stable-risk",
        tags=["reviews"],
        summary="确认 critical finding 影响当前稳定版本并紧急撤回",
        response_model=StableRiskResponse,
    )
    async def request_stable_risk_revoke(
        request: Request,
        artifact_id: str,
        finding_id: str,
        payload: StableRiskPayload,
    ) -> dict[str, Any]:
        service = _require_service(request)
        actor = await _require_admin(request)
        try:
            return await service.request_stable_risk_revoke(
                candidate_artifact_id=artifact_id,
                finding_id=finding_id,
                actor=actor,
                expected_version=payload.expected_version,
                reason=payload.reason,
                confirm_affects_current_release=payload.confirm_affects_current_release,
                idempotency_key=_request_idempotency_key(request, payload.idempotency_key),
            )
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/approve",
        tags=["reviews"],
        summary="批准并排队发布 Artifact",
        response_model=ArtifactEnvelope,
    )
    async def approve_artifact(
        request: Request,
        artifact_id: str,
        payload: ArtifactDecisionPayload,
    ) -> dict[str, Any]:
        service = _require_service(request)
        reviewer = await _require_admin(request)
        try:
            artifact = await service.approve(
                artifact_id=artifact_id,
                reviewer=reviewer,
                reason=payload.reason,
                idempotency_key=payload.idempotency_key
                or request.headers.get("idempotency-key", "").strip(),
            )
            if artifact.get("review_status") == "approved":
                await service.enqueue_status_event(
                    artifact=artifact,
                    event_type="artifact_approved",
                    suffix="approved",
                )
            return {"artifact": artifact}
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/reject",
        tags=["reviews"],
        summary="拒绝 Artifact",
        response_model=ArtifactEnvelope,
    )
    async def reject_artifact(
        request: Request,
        artifact_id: str,
        payload: ArtifactDecisionPayload,
    ) -> dict[str, Any]:
        service = _require_service(request)
        reviewer = await _require_admin(request)
        try:
            artifact = await service.reject(
                artifact_id=artifact_id,
                reviewer=reviewer,
                reason=payload.reason,
                idempotency_key=payload.idempotency_key
                or request.headers.get("idempotency-key", "").strip(),
            )
            return {"artifact": artifact}
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/request-changes",
        tags=["reviews"],
        summary="要求修改 Artifact",
        response_model=ArtifactEnvelope,
    )
    async def request_artifact_changes(
        request: Request,
        artifact_id: str,
        payload: ArtifactDecisionPayload,
    ) -> dict[str, Any]:
        service = _require_service(request)
        reviewer = await _require_admin(request)
        try:
            artifact = await service.request_changes(
                artifact_id=artifact_id,
                reviewer=reviewer,
                reason=payload.reason,
                idempotency_key=payload.idempotency_key
                or request.headers.get("idempotency-key", "").strip(),
            )
            return {"artifact": artifact}
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/retry-publish",
        tags=["reviews"],
        summary="重试发布 Artifact",
    )
    async def retry_publish(request: Request, artifact_id: str) -> dict[str, Any]:
        service = _require_service(request)
        reviewer = await _require_admin(request)
        try:
            return await service.retry_publish(artifact_id, reviewer=reviewer)
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/admin/artifacts/{artifact_id}/revoke",
        tags=["reviews"],
        summary="按工件 ID 撤回当前或历史 CDN 包",
        response_model=ArtifactEnvelope,
    )
    async def revoke_artifact(
        request: Request, artifact_id: str, payload: ArtifactRevokePayload
    ) -> dict[str, Any]:
        service = _require_service(request)
        reviewer = await _require_admin(request)
        try:
            return await service.request_revoke(
                artifact_id=artifact_id,
                reviewer=reviewer,
                reason=payload.reason,
                historical=payload.target == "historical",
                idempotency_key=payload.idempotency_key
                or request.headers.get("idempotency-key", "").strip(),
            )
        except Exception as exc:
            _raise_artifact_error(exc)

    @router.post(
        "/v1/admin/plugins/{plugin_id}/revoke-release",
        tags=["reviews"],
        summary="撤回当前 CDN 版本",
    )
    async def revoke_release(
        request: Request,
        plugin_id: str,
        payload: ArtifactDecisionPayload,
    ) -> dict[str, Any]:
        service = _require_service(request)
        reviewer = await _require_admin(request)
        plugin = await _call_store(request, "get_plugin", plugin_id)
        if not isinstance(plugin, dict):
            raise _http_error(404, "plugin_not_found", "插件不存在")
        artifact_id = str(plugin.get("current_artifact_id") or "")
        if not artifact_id:
            raise _http_error(409, "published_artifact_missing", "插件没有当前 CDN 版本")
        try:
            result = await service.request_revoke(
                artifact_id=artifact_id,
                reason=payload.reason,
                idempotency_key=payload.idempotency_key
                or request.headers.get("idempotency-key", "").strip(),
                reviewer=reviewer,
            )
        except Exception as exc:
            _raise_artifact_error(exc)
        return result

    @router.get(
        "/v1/internal/artifacts/review-requests/{request_id}/archives/{archive_sha256}",
        include_in_schema=False,
    )
    async def internal_external_review_archive_download(
        request: Request,
        request_id: str,
        archive_sha256: str,
    ) -> Response:
        redis_client = getattr(getattr(request.app.state, "store", None), "redis", None)
        try:
            return await handle_archive_download(
                request,
                request_id=request_id,
                archive_sha256=archive_sha256,
                runtime=request.app.state.artifact_runtime,
                redis_client=redis_client,
            )
        except ExternalReviewProtocolError as exc:
            return exc.to_response()

    @router.post(
        "/v1/internal/artifacts/review-callback",
        include_in_schema=False,
    )
    async def internal_external_review_callback(request: Request) -> Response:
        redis_client = getattr(getattr(request.app.state, "store", None), "redis", None)
        try:
            return await handle_review_callback(
                request,
                runtime=request.app.state.artifact_runtime,
                redis_client=redis_client,
            )
        except ExternalReviewProtocolError as exc:
            return exc.to_response()

    @router.post(
        "/v1/internal/artifacts/reviewer-heartbeat",
        include_in_schema=False,
    )
    async def internal_external_reviewer_heartbeat(request: Request) -> Response:
        redis_client = getattr(getattr(request.app.state, "store", None), "redis", None)
        try:
            return await handle_reviewer_heartbeat(
                request,
                runtime=request.app.state.artifact_runtime,
                redis_client=redis_client,
            )
        except ExternalReviewProtocolError as exc:
            return exc.to_response()

    return router


def _validate_idempotency_key(value: str) -> str:
    if len(value) > 128 or any(unicodedata.category(char) in {"Cc", "Cf"} for char in value):
        raise _http_error(
            400,
            "invalid_idempotency_key",
            "幂等键最多 128 个字符且不能含控制或格式字符",
        )
    return value.strip()


async def _save_upload_form(request: Request, path: Path, max_bytes: int) -> dict[str, str]:
    body_limit = max_bytes + 256 * 1024
    declared = request.headers.get("content-length", "").strip()
    if declared.isdecimal() and (len(declared) > 20 or int(declared) > body_limit):
        raise _http_error(413, "archive_too_large", "插件包超过上传大小限制")
    received = 0

    async def bounded_receive() -> Message:
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > body_limit:
            raise MultiPartException("archive_too_large")
        return message

    bounded_request = Request(request.scope, receive=bounded_receive)
    try:
        async with bounded_request.form(max_files=1, max_fields=8, max_part_size=64 * 1024) as form:
            file = form.get("file")
            if not isinstance(file, StarletteUploadFile):
                raise _http_error(422, "zip_file_required", "请上传 ZIP 文件")
            if not file.filename or not file.filename.lower().endswith(".zip"):
                raise _http_error(400, "invalid_zip_filename", "请上传 .zip 文件")
            size = 0
            with path.open("wb") as output:
                async for chunk in _upload_stream(file):
                    size += len(chunk)
                    if size > max_bytes:
                        raise _http_error(413, "archive_too_large", "插件包超过上传大小限制")
                    await asyncio.to_thread(output.write, chunk)
            return {
                "filename": file.filename or "",
                "idempotency_key": str(form.get("idempotency_key", "") or ""),
                **{
                    key: str(form.get(key, "") or "").strip()
                    for key in (
                        "plugin_id",
                        "supersedes_artifact_id",
                        "mode",
                        "target_artifact_id",
                        "category",
                    )
                },
            }
    except HTTPException:
        raise
    except (MultiPartException, MultipartParseError, StarletteHTTPException) as exc:
        if received > body_limit:
            raise _http_error(413, "archive_too_large", "插件包超过上传大小限制") from exc
        raise _http_error(400, "invalid_multipart", "ZIP 上传表单格式无效") from exc


async def _save_precheck_upload(request: Request, path: Path, max_bytes: int) -> str:
    fields = await _save_upload_form(request, path, max_bytes)
    return fields["plugin_id"]


async def _path_stream(path: Path) -> AsyncIterator[bytes]:
    with path.open("rb") as source:
        while chunk := await asyncio.to_thread(source.read, 1024 * 1024):
            yield chunk


async def _upload_stream(file: StarletteUploadFile) -> AsyncIterator[bytes]:
    while chunk := await file.read(1024 * 1024):
        yield chunk


def _queue_page(query: ArtifactQueueQuery, rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "items": rows[: query.limit],
        "limit": query.limit,
        "offset": query.offset,
        "has_more": len(rows) > query.limit,
    }


def _require_service(request: Request) -> ArtifactService:
    runtime = request.app.state.artifact_runtime
    service = runtime.service
    if not runtime.available or service is None:
        raise _http_error(503, "artifact_service_unavailable", "插件包服务尚未启用或配置不完整")
    return service


def _require_policy_service(request: Request) -> ReviewPolicyService:
    _require_service(request)
    runtime = request.app.state.artifact_runtime
    repository = runtime.repository
    if repository is None:
        raise _http_error(
            503,
            "review_policy_unavailable",
            "Review policy repository is unavailable",
        )
    return ReviewPolicyService(
        repository,
        readiness_checker=runtime.review_policy_readiness_issues,
    )


async def _call_store(request: Request, method_name: str, *args: Any) -> Any:
    method = getattr(request.app.state.store, method_name)
    result = method(*args)
    return await result if inspect.isawaitable(result) else result


async def _require_user(request: Request, *, read_only: bool = False) -> dict[str, Any]:
    settings = request.app.state.settings
    token = request.cookies.get(settings.session_cookie_name)
    if token:
        user = await store_call(
            request.app.state.store, "get_user_by_session", token, read_only=read_only
        )
        if isinstance(user, dict):
            return user
    if settings.enable_dev_auth:
        login = request.headers.get("x-dev-github-login", "").strip()
        if login:
            if read_only:
                user = await _call_store(request, "get_user_by_github_login", login)
                if not isinstance(user, dict):
                    raise _http_error(401, "not_authenticated", "Not authenticated")
                return user
            user = await _call_store(
                request,
                "upsert_github_user",
                {"login": login, "name": login},
            )
            if not isinstance(user, dict):
                raise _http_error(401, "not_authenticated", "Not authenticated")
            return user
    raise _http_error(401, "not_authenticated", "Not authenticated")


async def _require_admin(request: Request) -> dict[str, Any]:
    user = await _require_user(request)
    if not is_admin(user):
        raise _http_error(403, "admin_required", "Forbidden")
    return user


async def _require_core_admin(request: Request) -> dict[str, Any]:
    user = await _require_user(request)
    if not is_core_admin(user):
        raise _http_error(403, "core_admin_required", "Forbidden")
    return user


async def _managed_plugin(
    request: Request, plugin_id: str, user: Mapping[str, Any]
) -> tuple[dict[str, Any], PluginManagementAccess]:
    plugin = await _call_store(request, "get_plugin", plugin_id)
    if not isinstance(plugin, dict):
        raise _http_error(404, "plugin_not_found", "插件不存在")
    store = request.app.state.store
    access = await resolve_plugin_management_access(store, user, plugin)
    if access.role == "none":
        raise _http_error(403, "plugin_owner_required", "只能提交自己名下或协管的插件")
    return plugin, access


async def _owned_plugin(request: Request, plugin_id: str, user: dict[str, Any]) -> dict[str, Any]:
    plugin, access = await _managed_plugin(request, plugin_id, user)
    if plugin.get("hosting_mode") == "zip":
        return {
            **plugin,
            "_management_grant_id": (str(access.grant.get("id") or "") if access.grant else ""),
        }
    await require_plugin_repository_access(request, user, plugin, access, admin_override=True)
    return plugin


async def _visible_artifact(
    service: ArtifactService, artifact_id: str, user: Mapping[str, Any]
) -> dict[str, Any]:
    artifact = await service.repository.get_artifact(artifact_id)
    if not artifact:
        raise _http_error(404, "artifact_not_found", "Artifact 不存在")
    user_id = str(user.get("id") or "")
    owner_id = str(artifact.get("owner_user_id") or "")
    visible = is_admin(user) or bool(user_id) and user_id == owner_id
    if not visible and user_id and str(artifact.get("submitted_by") or "") == user_id:
        visible = not owner_id
    if not visible:
        store = getattr(service.repository, "store", None)
        plugin = await store_call(store, "get_plugin", str(artifact.get("plugin_id") or ""))
        if isinstance(plugin, Mapping):
            access = await resolve_plugin_management_access(store, user, plugin)
            visible = access.role == "collaborator"
    if not visible:
        raise _http_error(403, "artifact_forbidden", "无权查看该 Artifact")
    return artifact


def _raise_artifact_error(exc: Exception) -> NoReturn:
    if isinstance(exc, ZipPrecheckFailure):
        raise HTTPException(status_code=400, detail=exc.detail()) from exc
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, ArtifactServiceError):
        raise _http_error(exc.status_code, exc.code, str(exc)) from exc
    if isinstance(exc, ExternalReviewProtocolError):
        raise _http_error(exc.status_code, exc.error_code, exc.message) from exc
    if isinstance(exc, ReviewPolicyPermissionError):
        raise _http_error(403, exc.code, "Forbidden") from exc
    if isinstance(exc, ReviewPolicyServiceError):
        status = 400
        if exc.code in {
            "idempotency_key_conflict",
            "review_policy_version_conflict",
            "review_policy_activation_conflict",
            "artifact_policy_incompatible",
            "artifact_policy_snapshot_conflict",
            "artifact_policy_migration_forbidden",
            "external_review_active",
        }:
            status = 409
        elif exc.code == "review_policy_unavailable":
            status = 503
        raise _http_error(status, exc.code, "Review policy request was rejected") from exc
    if isinstance(exc, ValidationError):
        raise _http_error(400, "review_policy_invalid", "Review policy is invalid") from exc
    if isinstance(exc, ReviewHistoryError):
        raise _http_error(
            exc.status_code,
            exc.code,
            str(exc),
            headers=PRIVATE_READ_HEADERS,
        ) from exc
    if isinstance(exc, StableRiskError):
        raise _http_error(exc.status_code, exc.code, str(exc)) from exc
    if isinstance(exc, ReviewCommentError):
        raise _http_error(
            exc.status_code,
            exc.code,
            str(exc),
            headers=PRIVATE_READ_HEADERS,
        ) from exc
    if isinstance(exc, ArtifactContentError):
        raise _http_error(
            exc.status_code,
            exc.code,
            str(exc),
            headers=PRIVATE_READ_HEADERS,
        ) from exc
    if isinstance(exc, GithubSourceError):
        status = 503 if exc.retryable else 400
        raise _http_error(status, exc.code, str(exc)) from exc
    if isinstance(exc, ArtifactStorageError):
        status = 413 if exc.code == "archive_too_large" else 400
        raise _http_error(status, exc.code, str(exc)) from exc
    if isinstance(exc, PrecheckError):
        raise _http_error(400, exc.code, str(exc)) from exc
    if isinstance(exc, ArtifactStateError):
        status = 403 if exc.code == "self_approval_forbidden" else 409
        raise _http_error(status, exc.code, str(exc)) from exc
    if isinstance(exc, ValueError):
        code = str(exc)
        if code in {
            "artifact_policy_incompatible",
            "artifact_policy_snapshot_conflict",
            "artifact_policy_migration_forbidden",
            "external_review_active",
            "external_review_conflict",
        }:
            raise _http_error(409, code, code) from exc
        if code == "invalid_rereview_mode":
            raise _http_error(400, code, "无效的重审模式参数") from exc
        if code == "external_review_not_found":
            raise _http_error(404, code, "外部审查请求不存在") from exc
        if code == "external_review_unavailable":
            raise _http_error(503, code, "外部审查服务暂不可用") from exc
    raise exc


def _ensure_submission_allowed(user: Mapping[str, Any]) -> None:
    value = str(user.get("muted_until") or "").strip()
    if not value:
        return
    try:
        muted_until = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return
    if muted_until.astimezone(UTC) > datetime.now(UTC):
        raise _http_error(403, "user_muted", "账号禁言期间不能提交插件版本")


async def _enforce_submission_rate_limit(request: Request, user: Mapping[str, Any]) -> None:
    runtime = request.app.state.artifact_runtime
    await _enforce_rate_limit(request, user, "artifact_submission", runtime.config.submission_rpm)


async def _enforce_rate_limit(
    request: Request, user: Mapping[str, Any], action: str, rpm: int
) -> None:
    if rpm <= 0:
        return
    now = int(datetime.now(UTC).timestamp())
    window = now // 60
    retry_after = 60 - (now % 60)
    user_id = str(user.get("id") or user.get("github_login") or "unknown")
    client_ip = str(request.client.host if request.client else "unknown")
    for scope, subject in (("user", user_id), ("ip", client_ip)):
        key = f"rate_limit:{action}:{scope}:{subject}:{window}"
        count = await _increment_rate_limit(request, key, now + retry_after, now)
        if count > rpm:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": f"{action}_rate_limited",
                    "message": f"提交过于频繁，请在 {retry_after} 秒后重试",
                },
                headers={"Retry-After": str(retry_after)},
            )


async def _increment_rate_limit(request: Request, key: str, expires_at: int, now: int) -> int:
    redis_client = getattr(getattr(request.app.state, "store", None), "redis", None)
    if redis_client is not None:
        try:
            count = int(await redis_client.incr(key))
            if count == 1:
                await redis_client.expire(key, max(1, expires_at - now + 5))
            return count
        except Exception:
            pass
    counters = getattr(request.app.state, "rate_limit_counters", None)
    if not isinstance(counters, dict):
        counters = {}
        request.app.state.rate_limit_counters = counters
    if len(counters) > 1000:
        for counter_key, entry in list(counters.items()):
            if int(entry.get("expires_at") or 0) <= now:
                counters.pop(counter_key, None)
    entry = counters.get(key)
    if not entry or int(entry.get("expires_at") or 0) <= now:
        entry = {"count": 0, "expires_at": expires_at}
        counters[key] = entry
    entry["count"] = int(entry.get("count") or 0) + 1
    return int(entry["count"])


def _http_error(
    status: int,
    code: str,
    message: str,
    *,
    headers: Mapping[str, str] | None = None,
) -> HTTPException:
    return HTTPException(
        status_code=status,
        detail={"code": code, "message": message},
        headers=dict(headers or {}),
    )


def _private_read_headers(response: Response) -> None:
    response.headers.update(PRIVATE_READ_HEADERS)


def _request_idempotency_key(request: Request, payload_value: str | None) -> str:
    return str(payload_value or request.headers.get("idempotency-key", "")).strip()


def _policy_idempotency_key(request: Request, payload_value: str | None) -> str:
    value = _request_idempotency_key(request, payload_value)
    if not value:
        raise _http_error(400, "idempotency_key_required", "Idempotency key is required")
    return value


def _policy_request_id(request: Request) -> str:
    value = request.headers.get("x-request-id", "").strip()
    return value or f"policy-request-{uuid.uuid4().hex}"


def _public_review_policy(policy: Mapping[str, Any]) -> dict[str, Any]:
    summary_value = policy.get("validation_summary")
    summary: Mapping[str, Any] = summary_value if isinstance(summary_value, Mapping) else {}
    policy_value = policy.get("policy")
    public_policy = dict(policy_value) if isinstance(policy_value, Mapping) else {}
    issues_value = summary.get("issues")
    issues: list[Mapping[str, Any]] = []
    if isinstance(issues_value, list):
        for item in issues_value:
            if isinstance(item, Mapping):
                issues.append(item)
    return {
        "id": str(policy["id"]),
        "version": str(policy["version"]),
        "schema_version": str(policy["schema_version"]),
        "status": str(policy["status"]),
        "is_default": bool(policy.get("is_default", True)),
        "policy": public_policy,
        "policy_sha256": str(policy.get("policy_sha256") or ""),
        "base_policy_id": policy.get("base_policy_id"),
        "created_by_nickname": str(policy.get("created_by_nickname") or ""),
        "validation_summary": {
            "valid": summary.get("valid") is True,
            "schema_version": str(summary.get("schema_version") or ""),
            "policy_sha256": str(summary.get("policy_sha256") or ""),
            "readiness_checked": summary.get("readiness_checked") is True,
            "issues": [
                {
                    "path": str(item.get("path") or "")[:300],
                    "code": str(item.get("code") or "validation_error")[:100],
                    "message": str(item.get("message") or "Invalid policy")[:300],
                }
                for item in issues
            ][:100],
        },
        "validated_at": policy.get("validated_at"),
        "activated_at": policy.get("activated_at"),
        "retired_at": policy.get("retired_at"),
        "created_at": policy["created_at"],
        "updated_at": policy["updated_at"],
    }


async def _policy_envelope(
    service: ReviewPolicyService,
    policy: Mapping[str, Any],
) -> dict[str, Any]:
    base = None
    base_policy_id = str(policy.get("base_policy_id") or "")
    if base_policy_id:
        try:
            base = await service.repository.get_review_policy(base_policy_id)
        except Exception:
            # The mutation has already committed. A best-effort diff lookup must not
            # turn a successful policy transition into a misleading API failure.
            base = None
    return {
        "policy": _public_review_policy(policy),
        "diff": redacted_policy_diff(
            base.get("policy") if base else None,
            policy.get("policy") or {},
        ),
    }


async def _transition_policy(
    request: Request,
    response: Response,
    policy_id: str,
    payload: ReviewPolicyTransitionPayload,
    *,
    action: str,
) -> dict[str, Any]:
    service = _require_policy_service(request)
    actor = await _require_core_admin(request)
    _private_read_headers(response)
    method: Callable[..., Awaitable[dict[str, Any]]] = {
        "activate": service.activate,
        "retire": service.retire,
        "rollback": service.rollback,
    }[action]
    try:
        policy = await method(
            policy_id,
            actor=actor,
            request_id=_policy_request_id(request),
            idempotency_key=_policy_idempotency_key(request, payload.idempotency_key),
            reason=payload.reason,
        )
        return await _policy_envelope(service, policy)
    except Exception as exc:
        _raise_artifact_error(exc)
