import type {
  ArtifactPublicationStatus,
  ArtifactReviewRunType,
  ArtifactReviewStatus,
  ArtifactRiskLevel,
  AuthorRereviewMode,
  ExternalReviewPhase,
  ExternalReviewRequestState,
  ExternalReviewStatus,
  PluginArtifact,
} from "@/types/artifacts";

export const REVIEW_STATUS_LABELS: Record<ArtifactReviewStatus, string> = {
  quarantined: "隔离中",
  prechecking: "基础校验",
  scanning: "自动审查中",
  pending_review: "待人工审查",
  changes_requested: "需要修改",
  approved: "已批准",
  rejected: "已拒绝",
  withdrawn: "已撤回",
  processing_failed: "处理失败",
};

export const PUBLICATION_STATUS_LABELS: Record<ArtifactPublicationStatus, string> = {
  unpublished: "未发布",
  publishing: "发布中",
  published: "CDN 已发布",
  publish_failed: "发布失败",
  revoking: "撤回中",
  revoked: "已撤回",
  revoke_failed: "撤回失败",
};

export const RISK_LABELS: Record<ArtifactRiskLevel, string> = {
  none: "无命中",
  low: "低风险",
  medium: "中风险",
  high: "高风险",
  critical: "严重风险",
};

export const LEGACY_REVIEW_RUN_TYPES = new Set<ArtifactReviewRunType>([
  "clamav",
  "category",
  "llm_package",
  "llm_file",
  "llm_summary",
]);

export const REVIEW_RUN_TYPE_LABELS: Record<ArtifactReviewRunType, string> = {
  precheck: "基础预检",
  archive_verify: "归档完整性校验",
  decision_model: "决策模型",
  static: "静态分析",
  diff: "版本 Diff",
  import_graph: "导入依赖图",
  yara: "YARA 规则扫描",
  runtime: "沙盒运行时",
  dependency: "依赖安全检查",
  egress_observation: "外连行为观测",
  triage_small_llm: "小模型初筛",
  ocr_deep_review: "深度推理复核",
  pyright_typecheck: "Pyright 类型侧照",
  routing: "自动路由决策",
  clamav: "ClamAV 病毒扫描（历史记录）",
  category: "分类补全（历史记录）",
  llm_package: "LLM 包级审查（历史记录）",
  llm_file: "LLM 文件级审查（历史记录）",
  llm_summary: "LLM 汇总审查（历史记录）",
};

export const EXTERNAL_REVIEW_PHASE_LABELS: Record<ExternalReviewPhase, string> = {
  pending_dispatch: "待派发",
  queued: "远端排队中",
  running: "远端执行中",
  completed: "已完成",
  degraded: "降级完成",
  failed: "执行失败",
  queue_timeout: "排队超时",
  execution_timeout: "执行超时",
  external_review_timeout: "远端失联超时",
  cancelled: "已取消",
};

export const EXTERNAL_REVIEW_STATE_LABELS: Record<ExternalReviewRequestState, string> = {
  active: "进行中",
  terminal: "已终结",
  superseded: "已被替代",
  cancelled: "已取消",
};

export const AUTHOR_REREVIEW_MODE_LABELS: Record<AuthorRereviewMode, string> = {
  git_refresh: "重新拉取仓库源码",
  reuse_existing: "复用当前原包",
  upload_new: "上传新 ZIP",
};

export const EXTERNAL_REVIEW_REASON_LABELS: Record<string, string> = {
  plugin_import_failed: "插件在目标版本中加载失败",
  plugin_initialize_failed: "插件初始化失败",
  plugin_dependency_missing: "未找到已声明的前置插件",
  plugin_dependency_disabled: "前置插件未启用",
  plugin_dependency_version_mismatch: "前置插件版本不符合要求",
  plugin_dependency_multiple_active: "同时加载了多个同名依赖",
  plugin_dependency_cycle: "插件之间存在循环依赖",
  plugin_dependency_initialization_failed: "前置插件初始化失败",
  plugin_dependency_invalid: "前置插件声明格式不正确",
  plugin_dependency_unverified: "当前环境未能验证前置插件",
  runtime_platform_unverified: "审查环境未能验证运行结果",
  runtime_image_digest_mismatch: "探针镜像与派发记录不符",
  runtime_selection_image_digest_mismatch: "探针镜像与预检记录不符",
  runtime_smoke_not_passed: "插件加载测试未通过",
  import_graph_incomplete: "部分导入关系无法静态确认",
  static_analysis_incomplete: "静态分析未覆盖全部源码",
  graph_file_too_many_lines: "超过单文件分析行数上限",
  graph_total_lines_exceeded: "超过累计分析行数上限",
  dynamic_import: "动态导入",
  invalid_response: "模型返回格式无效",
  unconfigured: "审查端未配置模型",
  model_timeout: "模型请求超时",
  manual_review: "转人工复核",
  required_stage_degraded: "部分必要检查未完成",
  required_stage_blocked: "必要检查发现阻断问题",
  required_stage_missing: "缺少必要的检查记录",
  finding_requires_manual_review: "有待核实的风险",
  deterministic_finding_reject: "确认存在严重风险",
  all_auto_approve_gates_passed: "满足自动批准条件",
  auto_approve_disabled: "未启用自动批准",
  external_review_terminal_failed: "托管审查未完成",
  skip_ocr: "无需深审",
  needs_ocr: "需要深审",
  passed: "通过",
  failed: "失败",
  skipped: "跳过",
  unknown: "未验证",
  ok: "正常",
  source_unavailable: "源码包不可用或已失效",
  source_size_mismatch: "源码包大小与记录不符",
  source_digest_mismatch: "源码包摘要与记录不符",
  source_tree_mismatch: "源码文件树摘要与记录不符",
  sandbox_timeout: "运行时沙盒超时",
  runtime_target_incomplete: "运行时目标覆盖不完整",
  sbom_missing: "缺少运行时 SBOM 清单",
  vulnerability_data_stale: "漏洞库数据已过期",
  llm_unavailable: "推理模型服务不可用",
  ocr_budget_exhausted: "深度推理预算已耗尽",
  ocr_timeout: "深度推理超时",
  ocr_partial: "深度推理仅部分完成",
  reviewer_internal_error: "远端审查器内部异常",
  reviewer_busy: "远端审查队列繁忙",
  reviewer_restarting: "远端审查器正在重启",
  queue_timeout: "远端排队超时",
  execution_timeout: "远端执行超时",
  external_review_timeout: "远端心跳失联超时",
  manual_decided: "人工审查已提前决定",
  manual_approve: "管理员已人工批准",
  approve: "管理员已批准",
  reject: "管理员已拒绝此版本",
  request_changes: "管理员已要求修改",
  auto_approve: "策略已自动批准",
  auto_reject: "策略已自动拒绝",
  policy_migrated: "版本已迁移到新策略",
  superseded_by_author_rereview: "作者已发起新一轮重审",
  superseded: "已有更新的审查请求替代",
  cancelled: "审查请求已取消",
  policy_incompatible: "绑定策略包含已退役阶段",
};

export function reviewRunTypeLabel(type: string): string {
  return REVIEW_RUN_TYPE_LABELS[type as ArtifactReviewRunType] || type;
}

export function isLegacyReviewRunType(type: string): boolean {
  return LEGACY_REVIEW_RUN_TYPES.has(type as ArtifactReviewRunType);
}

export const PYRIGHT_MODE_LABELS: Record<string, string> = {
  basic: "basic",
  standard: "standard",
  strict: "strict",
};

export const PYRIGHT_CONFIG_SOURCE_LABELS: Record<string, string> = {
  default_basic: "默认基线",
  repo_sanitized: "仓库配置净化",
  repo_upgraded_to_basic: "仓库 off 已提档至 basic",
};

export const PYRIGHT_VENV_MODE_LABELS: Record<string, string> = {
  runtime_venv: "复用运行时环境（venv）",
  no_venv_fallback: "无依赖环境回退（无 venv）",
};

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function lookupPyrightLabel(labels: Record<string, string>, value: unknown): string {
  if ((typeof value !== "string" && typeof value !== "number") || value === "") return "—";
  const key = String(value);
  return labels[key] || key;
}

export function pyrightModeLabel(mode: unknown): string {
  return lookupPyrightLabel(PYRIGHT_MODE_LABELS, mode);
}

export function pyrightConfigSourceLabel(configSource: unknown): string {
  return lookupPyrightLabel(PYRIGHT_CONFIG_SOURCE_LABELS, configSource);
}

export function pyrightVenvModeLabel(venvMode: unknown): string {
  return lookupPyrightLabel(PYRIGHT_VENV_MODE_LABELS, venvMode);
}

// 非阻断侧照 run 包括 Pyright 类型侧照与运行时影子检查，不影响必检与路由判定。
export function isAdvisorySideRun(run: {
  type?: string;
  label?: string;
  tool_name?: string;
  coverage?: unknown;
}): boolean {
  if (isPyrightRun(run)) return true;
  const coverage = asRecord(run.coverage);
  return (
    coverage.stage_name === "runtime:shadow" ||
    run.label === "影子检查（不参与审核）" ||
    run.tool_name === "runtime-shadow"
  );
}

export function isPyrightRun(run: { type?: string; label?: string; coverage?: unknown }): boolean {
  return (
    run.type === "pyright_typecheck" ||
    run.label === "静态类型侧照（不参与审核）" ||
    asRecord(run.coverage).stage_name === "pyright_typecheck"
  );
}

export function isPyrightFinding(
  finding: { metadata?: unknown; run_id?: string },
  run?: { type?: string; label?: string; coverage?: unknown } | null,
): boolean {
  const metadata = asRecord(finding.metadata);
  if (metadata.check_id === "pyright_typecheck" || metadata.advisory_side_check === true) {
    return true;
  }
  return run ? isPyrightRun(run) : false;
}

export function isFrameworkBaselineFinding(finding: {
  source?: string;
  metadata?: unknown;
  correlation?: unknown;
}): boolean {
  if (finding.source && finding.source !== "dependency") return false;
  const metadata = asRecord(finding.metadata);
  if (metadata.origin === "framework" || metadata.framework_baseline === true) return true;
  return asRecord(asRecord(finding.correlation).dependency).origin === "framework";
}

export function externalReviewPhaseLabel(phase: string): string {
  return EXTERNAL_REVIEW_PHASE_LABELS[phase as ExternalReviewPhase] || phase;
}

export function externalReviewPhaseTagType(
  phase: ExternalReviewPhase,
): "default" | "info" | "success" | "warning" | "error" {
  if (phase === "completed") return "success";
  if (
    phase === "failed" ||
    phase === "queue_timeout" ||
    phase === "execution_timeout" ||
    phase === "external_review_timeout"
  ) {
    return "error";
  }
  if (phase === "degraded") return "warning";
  if (phase === "cancelled") return "default";
  return "info";
}

export function externalReviewReasonLabel(reason: string): string {
  return EXTERNAL_REVIEW_REASON_LABELS[reason] || reason;
}

export function formatDurationBetween(start?: string | null, end?: string | null): string {
  if (!start || !end) return "—";
  const startMs = new Date(start).getTime();
  const endMs = new Date(end).getTime();
  if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs < startMs) return "—";
  const seconds = Math.round((endMs - startMs) / 1000);
  if (seconds < 60) return `${seconds} 秒`;
  const minutes = Math.floor(seconds / 60);
  const remainSeconds = seconds % 60;
  return remainSeconds ? `${minutes} 分 ${remainSeconds} 秒` : `${minutes} 分`;
}

export function reviewTagType(
  status: ArtifactReviewStatus,
): "default" | "info" | "success" | "warning" | "error" {
  if (status === "approved") return "success";
  if (status === "rejected" || status === "processing_failed") return "error";
  if (status === "pending_review" || status === "changes_requested") return "warning";
  return "info";
}

export function riskTagType(
  risk: ArtifactRiskLevel,
): "default" | "info" | "success" | "warning" | "error" {
  if (risk === "critical" || risk === "high") return "error";
  if (risk === "medium") return "warning";
  if (risk === "low") return "info";
  return "success";
}

export function formatArtifactTime(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

export function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  const index = Math.min(Math.floor(Math.log(value) / Math.log(1024)), units.length - 1);
  return `${(value / 1024 ** index).toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

export const REVIEW_PROGRESS_ACTIVE_INTERVAL_MS = 5000;
export const REVIEW_PROGRESS_MANUAL_INTERVAL_MS = 30000;

export interface ArtifactReviewProgress {
  label: string;
  description: string;
  tagType: ReturnType<typeof reviewTagType>;
  pollIntervalMs: number | null;
  queuePosition: number | null;
  attempt: number | null;
  lastHeartbeatAt: string | null;
  reviewedAt: string | null;
}

export function awaitingFirstProgress(review: ExternalReviewStatus): boolean {
  return (
    review.request_state === "active" &&
    review.phase === "queued" &&
    review.queue_position == null &&
    !review.last_heartbeat_at
  );
}

function scanningProgress(
  review: ExternalReviewStatus | null,
): Pick<ArtifactReviewProgress, "label" | "description"> {
  const active = review?.request_state === "active" ? review : null;
  if (!review || active?.phase === "pending_dispatch") {
    return {
      label: EXTERNAL_REVIEW_PHASE_LABELS.pending_dispatch,
      description: "主站正在准备派发审查任务。",
    };
  }
  if (active?.phase === "queued") {
    if (awaitingFirstProgress(active)) {
      return {
        label: "已受理，等待进度",
        description: "审查服务已收到插件包的审查请求，还没有上报执行进度。",
      };
    }
    return {
      label: "排队中",
      description: "审查服务正在等待空闲的执行资源。",
    };
  }
  if (active?.phase === "running") {
    return {
      label: "执行中",
      description: "审查服务正在隔离环境中检查插件包。",
    };
  }
  const phaseLabel = externalReviewPhaseLabel(review.phase);
  return {
    label: "等待主站处理",
    description: `外部审查${phaseLabel}，等待主站汇总结果并处理。`,
  };
}

export function resolveArtifactReviewProgress(
  artifact: PluginArtifact,
  externalReview?: ExternalReviewStatus | null,
): ArtifactReviewProgress {
  const status = artifact.review_status;
  const review = externalReview ?? null;
  const activeQueue =
    status === "scanning" && review?.request_state === "active" && review.phase === "queued";
  let label: string;
  let description: string;
  let pollIntervalMs: number | null = REVIEW_PROGRESS_ACTIVE_INTERVAL_MS;

  if (status === "quarantined") {
    label = REVIEW_STATUS_LABELS.quarantined;
    description = "插件包已进入隔离区，等待预检。";
  } else if (status === "prechecking") {
    label = "预检中";
    description = "主站正在检查插件包的结构和完整性。";
  } else if (status === "scanning") {
    ({ label, description } = scanningProgress(review));
  } else if (status === "pending_review") {
    label = REVIEW_STATUS_LABELS.pending_review;
    description = "正在等待审核人员处理这个版本。";
    pollIntervalMs = REVIEW_PROGRESS_MANUAL_INTERVAL_MS;
  } else if (status === "processing_failed") {
    label = REVIEW_STATUS_LABELS.processing_failed;
    description = "自动审查失败，审核人员可以重新审查或手动处理。";
    pollIntervalMs = REVIEW_PROGRESS_MANUAL_INTERVAL_MS;
  } else {
    label = REVIEW_STATUS_LABELS[status];
    description = `版本审查已有最终决定：${label}。`;
    pollIntervalMs = null;
  }

  return {
    label,
    description,
    tagType: reviewTagType(status),
    pollIntervalMs,
    queuePosition: activeQueue ? (review?.queue_position ?? null) : null,
    attempt: review?.attempt ?? null,
    lastHeartbeatAt: review?.last_heartbeat_at || null,
    reviewedAt: pollIntervalMs === null ? (artifact.reviewed_at ?? null) : null,
  };
}
