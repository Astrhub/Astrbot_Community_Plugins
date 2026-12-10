import type { ReportCategory, ReportStatus, ResolutionStatus } from "./pluginReports";

interface ReportReceipt {
  id: string;
  status: ReportStatus;
  created_at: string;
}

export interface AdminPluginReport extends ReportReceipt {
  plugin_id: string;
  plugin_name: string;
  category: ReportCategory;
  reason: string;
  reporter_id: string;
  resolution_note: string | null;
  resolved_at: string | null;
  resolved_by: string | null;
}

export interface PluginReportPage {
  items: AdminPluginReport[];
  total: number;
  limit: number;
  offset: number;
}

export class PluginReportApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code: string,
  ) {
    super(message);
  }
}

async function request<T>(url: string, init: RequestInit): Promise<T> {
  const response = await fetch(url, { credentials: "include", cache: "no-store", ...init });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const detail = body?.detail;
    const message = body?.error || (Array.isArray(detail) ? detail[0]?.msg : detail);
    throw new PluginReportApiError(
      typeof message === "string" ? message : `请求失败（HTTP ${response.status}）`,
      response.status,
      body?.code || "",
    );
  }
  return response.json();
}

export function reportErrorMessage(error: unknown): string {
  if (!(error instanceof PluginReportApiError)) return "没有收到有效响应，请检查网络后重试。";
  if (error.status === 401) return "登录状态已失效，请重新登录。";
  if (error.status === 403) return "当前账号没有此操作的权限。";
  return error.message;
}

export async function submitPluginReport(
  base: string,
  pluginId: string | number,
  category: ReportCategory,
  reason: string,
): Promise<ReportReceipt> {
  const receipt = await request<ReportReceipt>(
    `${base}/v1/plugins/${encodeURIComponent(pluginId)}/reports`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category, reason }),
    },
  );
  if (!receipt?.id) throw new Error("没有收到举报编号");
  return receipt;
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
  return request<PluginReportPage>(`${base}${queuePath}?${query}`, { signal });
}

export function resolvePluginReport(
  base: string,
  id: string,
  status: ResolutionStatus,
  note: string,
) {
  return request<AdminPluginReport>(`${base}${queuePath}/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status, resolution_note: note }),
  });
}
