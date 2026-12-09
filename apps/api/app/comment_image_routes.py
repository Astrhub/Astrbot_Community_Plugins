"""Authenticated comment image upload endpoint with dedicated purpose and avatar fallback."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.formparsers import MultiPartException

from .comment_image_upload import (
    MAX_COMMENT_IMAGE_BYTES,
    CommentImageValidationError,
    NormalizedCommentImage,
    normalize_comment_image,
)
from .config import Settings
from .object_storage.models import ObjectStorageError, StorageObjectStatus, StoragePurpose

LOGGER = logging.getLogger("astrbot_market.comment_images")

COMMENT_IMAGE_UPLOADS_PER_HOUR = 20
COMMENT_IMAGE_RATE_LIMIT_SECONDS = 3600
PRIVATE_NO_STORE = "private, no-store"
COMMENT_IMAGE_OWNER_TYPE = "comment_image"


def _error(status_code: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "error": message, **extra},
        headers={"Cache-Control": PRIVATE_NO_STORE},
    )


def _storage_manager(request: Request) -> Any:
    manager = getattr(request.app.state, "storage_manager", None)
    if manager is None:
        raise _error(503, "storage_manager_unavailable", "存储管理服务不可用")
    return manager


async def _reserve_upload_slot(
    call_store: Callable[..., Awaitable[Any]], request: Request, user: dict[str, Any]
) -> None:
    key = (
        f"comment_image_upload:{user['id']}:{int(time.time()) // COMMENT_IMAGE_RATE_LIMIT_SECONDS}"
    )
    reserved = await call_store(
        request,
        "reserve_rate_limit",
        key,
        COMMENT_IMAGE_UPLOADS_PER_HOUR,
        COMMENT_IMAGE_RATE_LIMIT_SECONDS,
    )
    if not reserved:
        raise _error(
            429,
            "comment_image_rate_limited",
            f"评论图片上传过于频繁，每小时最多 {COMMENT_IMAGE_UPLOADS_PER_HOUR} 次",
            retry_after=COMMENT_IMAGE_RATE_LIMIT_SECONDS,
        )


async def _read_upload(request: Request) -> bytes:
    declared = request.headers.get("content-length", "").strip()
    if declared.isdigit() and int(declared) > MAX_COMMENT_IMAGE_BYTES + 64 * 1024:
        raise _error(413, "comment_image_too_large", "图片不能超过 5 MB")
    try:
        async with request.form(max_files=1, max_fields=8, max_part_size=64 * 1024) as form:
            upload = form.get("file")
            if not isinstance(upload, StarletteUploadFile):
                raise _error(422, "comment_image_file_required", "请上传图片文件")
            return await upload.read(MAX_COMMENT_IMAGE_BYTES + 1)
    except MultiPartException as exc:
        raise _error(400, "comment_image_invalid_multipart", "图片上传表单格式无效") from exc


async def _find_active_record(
    manager: Any, *, profile_id: str, namespace: str, key: str
) -> Any | None:
    record = manager.service.find_object_record(
        profile_id=profile_id,
        namespace=namespace,
        key=key,
    )
    if record is not None and record.status == StorageObjectStatus.ACTIVE:
        return record
    repository = getattr(manager, "repository", None)
    if repository is not None:
        repo_record = await repository.find_active_object(
            profile_id=profile_id,
            namespace=namespace,
            key=key,
        )
        if repo_record is not None and repo_record.status == StorageObjectStatus.ACTIVE:
            return repo_record
    return None


async def _resolve_comment_image_storage(manager: Any) -> tuple[StoragePurpose, str]:
    comment_binding = await manager.repository.get_binding(StoragePurpose.COMMENT_IMAGE)
    if comment_binding is not None:
        return StoragePurpose.COMMENT_IMAGE, comment_binding.profile_id
    avatar_binding = await manager.repository.get_binding(StoragePurpose.AVATAR)
    if avatar_binding is not None:
        return StoragePurpose.AVATAR, avatar_binding.profile_id
    raise _error(
        503,
        "comment_image_storage_unbound",
        "站点尚未配置评论图片存储，请联系管理员在基础设施页绑定评论图片或用户头像用途",
    )


async def _discard_unreferenced_failed_object(
    manager: Any,
    *,
    purpose: StoragePurpose,
    profile_id: str,
    namespace: str,
    key: str,
    existed_before: bool,
) -> None:
    if existed_before:
        return
    active = await _find_active_record(
        manager,
        profile_id=profile_id,
        namespace=namespace,
        key=key,
    )
    if active is not None:
        return
    try:
        await manager.service.discard_failed_object(
            purpose=purpose,
            namespace=namespace,
            key=key,
        )
    except Exception:
        LOGGER.exception("Failed to discard failed comment image object %s/%s", namespace, key)


async def _store_comment_image(
    manager: Any, *, user: dict[str, Any], image: NormalizedCommentImage
) -> Any:
    """Persist a normalized comment image under comments/<user_id> and return its active record."""
    namespace = f"comments/{user['id']}"
    digest = image.sha256
    key = f"{digest}.webp"
    purpose, profile_id = await _resolve_comment_image_storage(manager)
    service_binding = manager.service.get_binding(purpose)
    if service_binding is None or service_binding.profile_id != profile_id:
        await manager.refresh()
    existed_before = (
        await _find_active_record(
            manager,
            profile_id=profile_id,
            namespace=namespace,
            key=key,
        )
        is not None
    )

    try:
        await manager.service.put_object(
            purpose=purpose,
            namespace=namespace,
            key=key,
            data=image.content,
            content_type=image.content_type,
            max_bytes=MAX_COMMENT_IMAGE_BYTES,
            expected_sha256=digest,
            owner_type=COMMENT_IMAGE_OWNER_TYPE,
            owner_id=str(user["id"]),
            if_absent=True,
        )
    except ObjectStorageError as exc:
        LOGGER.warning("Comment image storage write failed for user %s: %s", user["id"], exc.code)
        await _discard_unreferenced_failed_object(
            manager,
            purpose=purpose,
            profile_id=profile_id,
            namespace=namespace,
            key=key,
            existed_before=existed_before,
        )
        raise _error(503, exc.code, "评论图片写入存储失败") from exc

    record = await _find_active_record(
        manager,
        profile_id=profile_id,
        namespace=namespace,
        key=key,
    )
    if record is None:
        await _discard_unreferenced_failed_object(
            manager,
            purpose=purpose,
            profile_id=profile_id,
            namespace=namespace,
            key=key,
            existed_before=existed_before,
        )
        raise _error(503, "comment_image_record_missing", "评论图片存储记录未生成")
    if (
        record.size_bytes != image.size_bytes
        or record.sha256 != image.sha256
        or record.content_type != image.content_type
    ):
        if not existed_before:
            try:
                await manager.service.discard_failed_object(
                    purpose=purpose,
                    namespace=namespace,
                    key=key,
                )
            except Exception:
                LOGGER.exception(
                    "Failed to discard unverified comment image object %s/%s", namespace, key
                )
        raise _error(503, "comment_image_verification_failed", "评论图片写入校验失败")

    return record


def build_comment_image_router(
    *,
    runtime_settings_for_app: Callable[[Any], Awaitable[Settings]],
    call_store: Callable[..., Awaitable[Any]],
    require_user: Callable[[Request], Awaitable[dict[str, Any]]],
    parse_iso_datetime: Callable[[Any], datetime | None],
) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/v1/comments/images",
        status_code=201,
        tags=["comments"],
        summary="上传评论图片",
        description=(
            "上传 PNG、JPEG 或 WebP 图片用于插件评论。服务端会校正方向、"
            "按比例限制最长边不超过 2048px 并转码为 WebP；原文件不超过 5 MB。"
        ),
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file"],
                            "properties": {
                                "file": {
                                    "type": "string",
                                    "format": "binary",
                                    "description": "评论图片文件（PNG、JPEG 或 WebP，不超过 5 MB）",
                                }
                            },
                        }
                    }
                },
            }
        },
        responses={
            400: {"description": "上传表单格式无效或图片为空"},
            401: {"description": "未登录"},
            403: {"description": "评论功能已关闭或用户被禁言"},
            413: {"description": "图片超过 5 MB 或像素总量超限"},
            415: {"description": "图片格式不支持或解码失败"},
            422: {"description": "缺少图片文件"},
            429: {"description": "上传过于频繁"},
            503: {"description": "图片存储未配置或写入失败"},
        },
    )
    async def upload_comment_image(request: Request, response: Response) -> dict[str, Any]:
        # Gate auth, comments switch, mute status, rate limit, storage binding, and Content-Length
        # before parsing multipart payloads.
        user = await require_user(request)
        response.headers["Cache-Control"] = PRIVATE_NO_STORE
        settings = await runtime_settings_for_app(request.app)
        if not settings.market_comments_enabled:
            raise _error(403, "comments_disabled", "评论功能已关闭")
        muted_until = parse_iso_datetime(user.get("muted_until"))
        if muted_until and muted_until > datetime.now(UTC):
            raise _error(403, "user_muted", "禁言期间无法上传评论图片")
        await _reserve_upload_slot(call_store, request, user)
        manager = _storage_manager(request)
        await manager.initialize()
        await _resolve_comment_image_storage(manager)

        content = await _read_upload(request)
        try:
            normalized = normalize_comment_image(content)
        except CommentImageValidationError as exc:
            raise _error(exc.status_code, exc.code, exc.message) from exc

        record = await _store_comment_image(manager, user=user, image=normalized)
        return {
            "url": f"/v1/storage/public/{record.id}",
            "content_type": normalized.content_type,
            "size_bytes": normalized.size_bytes,
            "sha256": normalized.sha256,
            "width": normalized.width,
            "height": normalized.height,
        }

    return router
