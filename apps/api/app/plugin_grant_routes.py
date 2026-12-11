"""Session-bound plugin management delegation routes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator

from .auth import is_admin
from .cdn import list_grant_oauth_cdn_subscriptions
from .config import Settings
from .github_app_recheck import store_call
from .plugin_grant_store import MAX_GRANT_NOTE_LENGTH, user_summary
from .site_links import site_action

GRANTS_PATH = "/v1/me/plugin-grants"
COLLABORATION_PATH = "/settings/personal?section=collaboration"
PRIVATE_HEADERS = {"Cache-Control": "private, no-store"}

SettingsLoader = Callable[[Any], Awaitable[Settings]]
RequireUser = Callable[[Request], Awaitable[dict[str, Any]]]
StoreCaller = Callable[..., Awaitable[Any]]
NotificationCreator = Callable[[Request, str, str, str, str, dict[str, Any]], Awaitable[Any]]


class PluginGrantCreatePayload(BaseModel):
    grantee_username: str = Field(min_length=1, max_length=100)
    scope: Literal["selected", "all_future"]
    plugin_ids: list[str] = Field(default_factory=list, max_length=200)
    note: str = Field(default="", max_length=MAX_GRANT_NOTE_LENGTH)

    @field_validator("grantee_username", "note", mode="before")
    @classmethod
    def strip_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("plugin_ids", mode="before")
    @classmethod
    def clean_plugin_ids(cls, value: Any) -> list[str]:
        return [str(item).strip() for item in value or [] if str(item or "").strip()]


class PluginGrantUpdatePayload(BaseModel):
    scope: Literal["selected", "all_future"]
    plugin_ids: list[str] = Field(default_factory=list, max_length=200)

    @field_validator("plugin_ids", mode="before")
    @classmethod
    def clean_plugin_ids(cls, value: Any) -> list[str]:
        return [str(item).strip() for item in value or [] if str(item or "").strip()]


def _actor_display_name(user: dict[str, Any]) -> str:
    return user_summary(user)["display_name"] or str(user["id"])


async def _default_settings(request: Request) -> Settings:
    return request.app.state.settings


async def _default_require_user(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    token = request.cookies.get(settings.session_cookie_name, "")
    user = (
        await store_call(request.app.state.store, "get_user_by_session", token) if token else None
    )
    if not user:
        raise HTTPException(401, "Not authenticated")
    return user


async def _default_call_store(request: Request, method: str, *args: Any, **kwargs: Any) -> Any:
    return await store_call(request.app.state.store, method, *args, **kwargs)


async def _default_create_notification(
    request: Request,
    recipient_user_id: str,
    title: str,
    body: str,
    notification_type: str,
    metadata: dict[str, Any],
) -> Any:
    return await _default_call_store(
        request, "create_notification", recipient_user_id, title, body, notification_type, metadata
    )


async def _resolve_grantee(
    call_store: StoreCaller, request: Request, username: str
) -> dict[str, Any]:
    for method in (
        "get_user_by_public_username",
        "get_user_by_github_login",
        "get_user_by_internal_username",
    ):
        user = await call_store(request, method, username)
        if user:
            return user
    raise HTTPException(404, {"code": "user_not_found", "error": "未找到该协作者用户"})


async def _notify_cdn_reconfirm(
    request: Request,
    settings: Settings,
    call_store: StoreCaller,
    notify: NotificationCreator,
    grant: dict[str, Any],
    plugin_ids: set[str] | None = None,
) -> None:
    if plugin_ids is not None and not plugin_ids:
        return
    affected = await list_grant_oauth_cdn_subscriptions(
        request.app.state.store, grant["id"], sorted(plugin_ids) if plugin_ids is not None else None
    )
    if not affected:
        return
    names = []
    for row in affected:
        plugin = await call_store(request, "get_plugin", row["plugin_id"])
        names.append(
            str(
                (plugin or {}).get("display_name") or (plugin or {}).get("name") or row["plugin_id"]
            )
        )
    action = site_action(settings.web_url, COLLABORATION_PATH)
    collaborator = grant.get("grantee_display_name") or grant.get("grantee_username") or "协作者"
    metadata = {
        "action_path": action.path if action else COLLABORATION_PATH,
        "action_label": action.label if action else "协同管理",
        "grant_id": grant["id"],
        "plugin_ids": [row["plugin_id"] for row in affected],
    }
    await notify(
        request,
        grant["owner_user_id"],
        "插件 CDN 授权需要重新确认",
        f"{collaborator} 的协作授权已变更，以下插件的 CDN 订阅此前使用了该协作者的个人 OAuth 授权，"
        f"后续自动送审与发布已暂停，请重新确认：{'、'.join(names)}",
        "plugin_grant_cdn_reconfirm",
        metadata,
    )


def build_plugin_grant_router(
    runtime_settings_for_app: SettingsLoader | None = None,
    *,
    require_user: RequireUser | None = None,
    call_store: StoreCaller | None = None,
    create_notification: NotificationCreator | None = None,
) -> APIRouter:
    router = APIRouter(tags=["user"])
    load_settings = runtime_settings_for_app or _default_settings
    current_user = require_user or _default_require_user
    store_caller = call_store or _default_call_store
    notify = create_notification or _default_create_notification

    async def _send(
        request: Request,
        recipient_user_id: str,
        notification_type: str,
        title: str,
        body: str,
        grant_id: str,
    ) -> None:
        settings = await load_settings(request.app)
        action = site_action(settings.web_url, COLLABORATION_PATH)
        metadata = {
            "action_path": action.path if action else COLLABORATION_PATH,
            "action_label": action.label if action else "协同管理",
            "grant_id": grant_id,
        }
        await notify(request, recipient_user_id, title, body, notification_type, metadata)

    @router.get(GRANTS_PATH, summary="列出我发起和收到的插件协作授权")
    async def list_grants(request: Request, response: Response) -> dict[str, Any]:
        user = await current_user(request)
        response.headers.update(PRIVATE_HEADERS)
        return await store_caller(request, "list_plugin_management_grants", user["id"])

    @router.post(GRANTS_PATH, status_code=201, summary="邀请协作者管理插件")
    async def create_grant(
        request: Request, response: Response, payload: PluginGrantCreatePayload
    ) -> dict[str, Any]:
        user = await current_user(request)
        response.headers.update(PRIVATE_HEADERS)
        grantee = await _resolve_grantee(store_caller, request, payload.grantee_username)
        grant = await store_caller(
            request,
            "create_plugin_management_grant",
            user["id"],
            grantee["id"],
            payload.scope,
            payload.plugin_ids,
            payload.note,
        )
        owner_name = _actor_display_name(user)
        scope_text = "全部插件（含未来新增）" if payload.scope == "all_future" else "指定插件"
        await _send(
            request,
            grantee["id"],
            "plugin_grant_invited",
            "收到插件协作管理邀请",
            f"{owner_name} 邀请你协助管理其{scope_text}，请在 7 天内前往协同管理接受或拒绝。",
            grant["id"],
        )
        return grant

    @router.patch(GRANTS_PATH + "/{grant_id}", summary="修改插件协作授权范围")
    async def update_grant(
        request: Request, response: Response, grant_id: str, payload: PluginGrantUpdatePayload
    ) -> dict[str, Any]:
        user = await current_user(request)
        response.headers.update(PRIVATE_HEADERS)
        previous = await store_caller(request, "get_plugin_management_grant", grant_id)
        if not previous:
            raise HTTPException(404, {"code": "plugin_grant_not_found", "error": "协作授权不存在"})
        if previous["owner_user_id"] != user["id"]:
            raise HTTPException(
                403, {"code": "plugin_grant_forbidden", "error": "只有主号可以修改该授权"}
            )
        grant = await store_caller(
            request,
            "update_plugin_management_grant",
            grant_id,
            user["id"],
            scope=payload.scope,
            plugin_ids=payload.plugin_ids,
        )
        removed: set[str] | None = None
        if previous["scope"] == "all_future" and grant["scope"] == "selected":
            affected_rows = await list_grant_oauth_cdn_subscriptions(
                request.app.state.store, grant["id"]
            )
            removed = {row["plugin_id"] for row in affected_rows} - set(grant["plugin_ids"])
        elif grant["scope"] == "selected":
            removed = set(previous["plugin_ids"]) - set(grant["plugin_ids"])
        changed = previous["scope"] != grant["scope"] or set(previous["plugin_ids"]) != set(
            grant["plugin_ids"]
        )
        if changed:
            owner_name = _actor_display_name(user)
            await _send(
                request,
                grant["grantee_user_id"],
                "plugin_grant_updated",
                "插件协作授权范围已更新",
                f"{owner_name} 更新了你的协作授权范围，新范围已立即生效。",
                grant["id"],
            )
        settings = await load_settings(request.app)
        await _notify_cdn_reconfirm(request, settings, store_caller, notify, grant, removed)
        return grant

    @router.delete(GRANTS_PATH + "/{grant_id}", summary="撤销插件协作授权")
    async def revoke_grant(request: Request, response: Response, grant_id: str) -> dict[str, Any]:
        user = await current_user(request)
        response.headers.update(PRIVATE_HEADERS)
        grant = await store_caller(
            request,
            "revoke_plugin_management_grant",
            grant_id,
            user["id"],
            allow_admin=is_admin(user),
        )
        actor_name = _actor_display_name(user)
        is_emergency_admin = user["id"] != grant["owner_user_id"]
        revoke_body = (
            f"站点管理员 {actor_name} 已紧急撤销你的插件协作授权，相关管理权限立即失效。"
            if is_emergency_admin
            else f"{actor_name} 已撤销你的插件协作授权，相关管理权限立即失效。"
        )
        await _send(
            request,
            grant["grantee_user_id"],
            "plugin_grant_revoked",
            "插件协作授权已撤销",
            revoke_body,
            grant["id"],
        )
        if is_emergency_admin:
            grantee_label = (
                grant.get("grantee_display_name")
                or grant.get("grantee_username")
                or grant["grantee_user_id"]
            )
            await _send(
                request,
                grant["owner_user_id"],
                "plugin_grant_revoked",
                "插件协作授权已被管理员撤销",
                f"站点管理员 {actor_name} 紧急撤销了你发给 {grantee_label} 的插件协作授权，"
                "相关管理权限立即失效。",
                grant["id"],
            )
        settings = await load_settings(request.app)
        await _notify_cdn_reconfirm(request, settings, store_caller, notify, grant)
        return grant

    @router.post(GRANTS_PATH + "/{grant_id}/accept", summary="接受插件协作管理邀请")
    async def accept_grant(request: Request, response: Response, grant_id: str) -> dict[str, Any]:
        user = await current_user(request)
        response.headers.update(PRIVATE_HEADERS)
        grant = await store_caller(request, "accept_plugin_management_grant", grant_id, user["id"])
        grantee_name = _actor_display_name(user)
        await _send(
            request,
            grant["owner_user_id"],
            "plugin_grant_accepted",
            "协作者已接受管理邀请",
            f"{grantee_name} 已接受你的插件协作管理邀请，现在可以按授权范围协助管理插件。",
            grant["id"],
        )
        return grant

    @router.post(GRANTS_PATH + "/{grant_id}/decline", summary="拒绝插件协作管理邀请")
    async def decline_grant(request: Request, response: Response, grant_id: str) -> dict[str, Any]:
        user = await current_user(request)
        response.headers.update(PRIVATE_HEADERS)
        grant = await store_caller(request, "decline_plugin_management_grant", grant_id, user["id"])
        grantee_name = _actor_display_name(user)
        await _send(
            request,
            grant["owner_user_id"],
            "plugin_grant_declined",
            "协作者已拒绝管理邀请",
            f"{grantee_name} 拒绝了你的插件协作管理邀请。",
            grant["id"],
        )
        return grant

    @router.post(GRANTS_PATH + "/{grant_id}/leave", summary="退出插件协作管理")
    async def leave_grant(request: Request, response: Response, grant_id: str) -> dict[str, Any]:
        user = await current_user(request)
        response.headers.update(PRIVATE_HEADERS)
        grant = await store_caller(request, "leave_plugin_management_grant", grant_id, user["id"])
        grantee_name = _actor_display_name(user)
        await _send(
            request,
            grant["owner_user_id"],
            "plugin_grant_left",
            "协作者已退出插件协作管理",
            f"{grantee_name} 已退出你的插件协作管理，相关管理权限立即失效。",
            grant["id"],
        )
        settings = await load_settings(request.app)
        await _notify_cdn_reconfirm(request, settings, store_caller, notify, grant)
        return grant

    @router.get(
        GRANTS_PATH + "/{grant_id}/repositories",
        summary="列出全部插件授权下主号可代提交的 GitHub 仓库",
    )
    async def grant_repositories(
        request: Request, response: Response, grant_id: str
    ) -> dict[str, Any]:
        user = await current_user(request)
        response.headers.update(PRIVATE_HEADERS)
        grant = await store_caller(request, "get_plugin_management_grant", grant_id)
        if (
            not grant
            or grant["grantee_user_id"] != user["id"]
            or grant["status"] != "active"
            or grant["scope"] != "all_future"
        ):
            raise HTTPException(
                403,
                {
                    "code": "plugin_grant_forbidden",
                    "error": "仅生效中的全部插件管理授权可查询主号可代提交的仓库",
                },
            )
        owner_id = grant["owner_user_id"]
        installations = await store_caller(request, "list_user_github_app_installations", owner_id)
        rows = await store_caller(request, "list_user_github_app_repos", owner_id)
        items = [
            {
                "id": str(row["repo_external_id"]),
                "name": row["full_name"].partition("/")[2],
                "full_name": row["full_name"],
                "repo": row["normalized_repo"],
                "repo_url": row["repo_url"],
                "owner": row["owner_login"],
                "owner_id": str(row["owner_id"]),
                "description": row.get("description") or "",
                "fork": bool(row.get("fork")),
                "auth_source": "github_app",
                "installation_id": row["installation_id"],
            }
            for row in rows
            if row["full_name"].partition("/")[2].startswith("astrbot_plugin_")
            and row["active"]
            and not row["is_private"]
            and not row["is_archived"]
            and not row["disabled"]
        ]
        return {
            "items": items,
            "has_github_app_installations": any(row["status"] == "active" for row in installations),
        }

    return router
