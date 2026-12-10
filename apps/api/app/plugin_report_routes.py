"""Private submission and admin moderation routes for market plugin reports."""

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .plugin_reports import (
    AdminPluginReport,
    PluginReportAlreadyResolved,
    PluginReportPage,
    PluginReportRateLimited,
    PluginReportReceipt,
    PluginReportResolution,
    PluginReportSubmission,
    ReportStatus,
)


def build_plugin_report_router(
    *,
    call_store: Callable[..., Awaitable[Any]],
    require_user: Callable[[Request], Awaitable[dict[str, Any]]],
    require_admin: Callable[[Request], Awaitable[dict[str, Any]]],
) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/v1/plugins/{plugin_id}/reports",
        tags=["user"],
        summary="举报已上架插件",
        status_code=201,
        response_model=PluginReportReceipt,
        responses={
            401: {"description": "未登录"},
            404: {"description": "插件不存在或未上架"},
            429: {
                "description": "已达到北京时间当天的五条举报限额",
                "headers": {
                    "Retry-After": {
                        "description": "距次日零点的秒数",
                        "schema": {"type": "integer"},
                    }
                },
            },
        },
    )
    async def submit_plugin_report(
        request: Request,
        plugin_id: str,
        payload: PluginReportSubmission,
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        try:
            report = await call_store(
                request, "create_plugin_report", plugin_id, user["id"], payload
            )
        except PluginReportRateLimited as exc:
            raise HTTPException(
                429,
                {"code": "plugin_report_rate_limited", "error": str(exc)},
                headers={"Retry-After": str(exc.retry_after)},
            ) from exc
        if report is None:
            raise HTTPException(404, {"code": "plugin_not_found", "error": "插件不存在或未上架"})
        return report

    @router.get(
        "/v1/admin/plugin-reports",
        tags=["admin"],
        summary="按状态查看插件举报",
        response_model=PluginReportPage,
        dependencies=[Depends(require_admin)],
        responses={401: {"description": "未登录"}, 403: {"description": "需要管理员权限"}},
    )
    async def list_plugin_reports(
        request: Request,
        status: ReportStatus = "pending",
        limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0, le=2**63 - 1),
    ) -> dict[str, Any]:
        return await call_store(request, "list_plugin_reports", status, limit, offset)

    @router.patch(
        "/v1/admin/plugin-reports/{report_id}",
        tags=["admin"],
        summary="处理待审核的插件举报",
        response_model=AdminPluginReport,
        responses={
            401: {"description": "未登录"},
            403: {"description": "需要管理员权限"},
            404: {"description": "举报不存在"},
            409: {"description": "该举报已经处理"},
        },
    )
    async def resolve_plugin_report(
        request: Request,
        report_id: str,
        payload: PluginReportResolution,
        admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            report = await call_store(
                request, "resolve_plugin_report", report_id, admin["id"], payload
            )
        except PluginReportAlreadyResolved as exc:
            raise HTTPException(
                409, {"code": "plugin_report_already_resolved", "error": "该举报已经处理"}
            ) from exc
        if report is None:
            raise HTTPException(404, {"code": "plugin_report_not_found", "error": "举报不存在"})
        return report

    return router
