import type { ReviewMode } from "@/schemas/site";

export const REVIEW_MODE_LABELS: Record<ReviewMode, string> = {
  off: "关闭审查",
  manual: "人工审核",
  external: "外部托管",
};

export const REVIEW_MODE_OPTIONS = [
  {
    value: "off" as const,
    label: REVIEW_MODE_LABELS.off,
    description: "基础检查通过后直接上架，Git、Git+CDN 和纯 ZIP 都适用。",
  },
  {
    value: "manual" as const,
    label: REVIEW_MODE_LABELS.manual,
    description: "提交后进入队列，由管理员人工审核。",
  },
  {
    value: "external" as const,
    label: REVIEW_MODE_LABELS.external,
    description: "主站派发并接收结果，审查端自行决定检查清单、版本和限额。",
  },
] as const;

export function resolveReviewMode(
  market: { review_mode?: unknown; plugin_auto_approve_enabled?: unknown } | undefined,
): ReviewMode {
  const mode = market?.review_mode;
  if (mode === "off" || mode === "manual" || mode === "external") return mode;
  if (mode == null && market?.plugin_auto_approve_enabled === true) return "off";
  return "manual";
}

export function reviewModeDescription(mode: ReviewMode): string {
  return REVIEW_MODE_OPTIONS.find((option) => option.value === mode)?.description || "";
}

export function isExternalReviewMode(mode: ReviewMode): boolean {
  return mode === "external";
}
