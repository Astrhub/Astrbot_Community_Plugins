import type { z } from "zod";
import { parseMarketResponse } from "@/schemas/plugin";
import {
  adminPluginReportSchema,
  pluginReportPageSchema,
  pluginReportSubmissionSchema,
} from "@/schemas/pluginReport";
import type { ReportCategory, ReportStatus, ResolutionStatus } from "./pluginReports";

export type { AdminPluginReport, PluginReportPage, ReportReceipt } from "@/schemas/pluginReport";

export class PluginReportApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code: string,
  ) {
    super(message);
  }
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  return undefined;
}

function nonemptyText(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value : undefined;
}

async function request<S extends z.ZodType>(
  schema: S,
  url: string,
  init: RequestInit,
): Promise<z.output<S>> {
  const response = await fetch(url, { credentials: "include", cache: "no-store", ...init });
  const raw: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const body = asRecord(raw);
    const detail = body?.detail;
    const detailObject = asRecord(detail);
    const message =
      nonemptyText(body?.error) ??
      nonemptyText(detailObject?.error) ??
      nonemptyText(detailObject?.message) ??
      nonemptyText(detail) ??
      (Array.isArray(detail)
        ? detail.map((item) => nonemptyText(asRecord(item)?.msg)).find(Boolean)
        : undefined);
    throw new PluginReportApiError(
      message ?? `请求失败（HTTP ${response.status}）`,
      response.status,
      nonemptyText(body?.code) ?? nonemptyText(detailObject?.code) ?? "",
    );
  }
  const parsed = parseMarketResponse(schema, raw, "插件举报");
  if (parsed === null) {
    throw new PluginReportApiError(
      "服务器返回的举报结果异常，请刷新后核对",
      response.status,
      "invalid_response",
    );
  }
  return parsed;
}

export function reportErrorMessage(error: unknown): string {
  if (!(error instanceof PluginReportApiError)) return "没有收到有效响应，请检查网络后重试。";
  if (error.status === 401) return "登录状态已失效，请重新登录。";
  if (error.status === 403) return "当前账号没有此操作的权限。";
  return error.message;
}

export function submitPluginReport(
  base: string,
  pluginId: string | number,
  category: ReportCategory,
  reason: string,
) {
  return request(
    pluginReportSubmissionSchema,
    `${base}/v1/plugins/${encodeURIComponent(pluginId)}/reports`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category, reason }),
    },
  );
}

const queuePath = "/v1/admin/plugin-reports";
export const reportPageSize = 20;

export function listPluginReports(
  base: string,
  status: ReportStatus,
  page: number,
  signal: AbortSignal,
) {
  const query = new URLSearchParams({
    status,
    limit: String(reportPageSize),
    offset: String((page - 1) * reportPageSize),
  });
  return request(pluginReportPageSchema, `${base}${queuePath}?${query}`, { signal });
}

export function resolvePluginReport(
  base: string,
  id: string,
  status: ResolutionStatus,
  note: string,
) {
  const schema = adminPluginReportSchema
    .refine((item) => item.id === id, { path: ["id"] })
    .refine((item) => item.status === status, { path: ["status"] });
  return request(schema, `${base}${queuePath}/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status, resolution_note: note }),
  });
}
