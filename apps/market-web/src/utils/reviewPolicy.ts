import type {
  ReviewOcrMode,
  ReviewPolicyDocument,
  ReviewPolicyStage,
  ReviewToolHealth,
  ReviewWorkerHealth,
} from "@/types/artifacts";

export const ACTIVE_REVIEW_POLICY_STAGES: readonly ReviewPolicyStage[] = [
  "archive_verify",
  "static",
  "diff",
  "import_graph",
  "yara",
  "runtime",
  "dependency",
  "egress_observation",
  "triage_small_llm",
  "ocr_deep_review",
];

export const LEGACY_REVIEW_POLICY_STAGES: readonly ReviewPolicyStage[] = [
  "clamav",
  "category",
  "llm_package",
  "llm_file",
  "llm_summary",
];

const LEGACY_STAGE_SET = new Set<ReviewPolicyStage>(LEGACY_REVIEW_POLICY_STAGES);

export const REVIEW_POLICY_STAGE_LABELS: Record<ReviewPolicyStage, string> = {
  archive_verify: "归档完整性校验",
  static: "静态分析",
  diff: "版本 Diff",
  import_graph: "导入依赖图",
  yara: "YARA 离线规则",
  runtime: "沙盒运行时",
  dependency: "OSV 依赖检查",
  egress_observation: "外连行为观测",
  triage_small_llm: "小模型初筛",
  ocr_deep_review: "深度推理复核",
  clamav: "ClamAV（已退役）",
  category: "分类补全（已退役）",
  llm_package: "LLM 包级（已退役）",
  llm_file: "LLM 文件级（已退役）",
  llm_summary: "LLM 汇总（已退役）",
};

export const REVIEW_OCR_MODE_LABELS: Record<ReviewOcrMode, string> = {
  disabled: "关闭",
  optional: "可选（低风险高置信可跳过）",
  required: "强制执行",
};

export const REVIEW_WORKER_LABELS: Record<ReviewWorkerHealth["kind"], string> = {
  artifact_worker: "主站派发进程 (Artifact Worker)",
  external_reviewer: "远端审查器 (External Reviewer)",
  runtime_runner: "运行时执行器 (Runtime Runner · 历史只读)",
};

export const REVIEW_TOOL_LABELS: Record<ReviewToolHealth["name"], string> = {
  policy: "策略引擎",
  runtime: "沙盒运行时",
  archive_verify: "归档完整性校验",
  static_ast_graph: "静态 AST 与导入图",
  yara_offline: "YARA 离线规则库",
  osv_dependency: "OSV 依赖漏洞库",
  egress_observation: "外连行为观测",
  triage_small_llm: "小模型初筛",
  ocr_deep_review: "深度推理复核",
  pyright_typecheck: "Pyright 类型侧照",
  llm: "LLM 审查（历史）",
  clamav: "ClamAV（已退役）",
  yara: "YARA（历史）",
  dependency: "依赖检查（历史）",
};

export const REVIEW_HEALTH_STATUS_LABELS: Record<"ready" | "degraded" | "disabled", string> = {
  ready: "就绪",
  degraded: "降级",
  disabled: "未启用",
};

export const REVIEW_FRESHNESS_LABELS: Record<ReviewToolHealth["freshness"], string> = {
  current: "最新",
  stale: "已过期",
  unknown: "未知",
  not_applicable: "不适用",
};

export const REVIEW_HEALTH_REASON_LABELS: Record<string, string> = {
  health_lookup_failed: "健康状态查询失败",
  health_unknown: "健康状态未知",
  external_reviewer_not_ready: "远端审查器未就绪",
  external_reviewer_heartbeat_missing: "缺少远端审查器心跳",
  external_reviewer_heartbeat_stale: "远端审查器心跳已过期",
  artifact_worker_heartbeat_missing: "缺少主站派发进程心跳",
  artifact_worker_heartbeat_stale: "主站派发进程心跳已过期",
  runtime_runner_heartbeat_missing: "缺少历史运行时心跳",
  runtime_runner_heartbeat_stale: "历史运行时心跳已过期",
  archive_verify_heartbeat_missing: "缺少归档校验心跳",
  static_ast_graph_heartbeat_missing: "缺少静态 AST 与图分析心跳",
  yara_offline_heartbeat_missing: "缺少离线 YARA 心跳",
  osv_dependency_heartbeat_missing: "缺少 OSV 依赖扫描心跳",
  egress_observation_heartbeat_missing: "缺少外连观测心跳",
  triage_small_llm_heartbeat_missing: "缺少小模型初筛心跳",
  ocr_deep_review_heartbeat_missing: "缺少深度推理复核心跳",
  yara_offline_data_stale: "YARA 规则库已过期",
  osv_dependency_data_stale: "OSV 漏洞库已过期",
  dependency_data_stale: "漏洞库数据已过期",
  clamav_data_stale: "ClamAV 病毒库已过期",
  review_tool_readiness_unavailable: "无法验证审查工具就绪状态",
  legacy_llm_retired: "本地 LLM 审查与分类补全已退役",
  retired_policy_llm: "策略仍在使用已退役的本地 LLM 审查",
  retired_policy_category: "策略仍在使用已退役的分类补全",
  retired_policy_clamav: "策略仍在使用已退役的 ClamAV",
  runtime_image_digest_missing: "请在 API 和 Worker 配置探针镜像摘要",
  external_review_queue_wait_exceeded: "审查请求排队时间超过告警阈值",
};

export function isLegacyReviewStage(stage: string): boolean {
  return LEGACY_STAGE_SET.has(stage as ReviewPolicyStage);
}

export function isLegacyReviewPolicy(policy: ReviewPolicyDocument): boolean {
  return getLegacyReviewPolicyReasons(policy).length > 0;
}

export function getLegacyReviewPolicyReasons(policy: ReviewPolicyDocument): string[] {
  const reasons: string[] = [];
  if (policy.malware?.clamav) reasons.push("开启了已退役的 ClamAV 开关");
  if (policy.llm.enabled) reasons.push("开启了已退役的本地 LLM 审查");
  if (policy.category.enabled) reasons.push("开启了已退役的分类补全");
  const legacyStages = policy.required_stages.filter(isLegacyReviewStage);
  if (legacyStages.length) {
    reasons.push(
      `包含已退役阶段：${legacyStages.map((stage) => REVIEW_POLICY_STAGE_LABELS[stage]).join("、")}`,
    );
  }
  return reasons;
}

export function reviewHealthReasonLabel(reason: string): string {
  return REVIEW_HEALTH_REASON_LABELS[reason] || reason;
}

export function reviewPolicyStageLabel(stage: string): string {
  if (stage === "malware.clamav") return REVIEW_POLICY_STAGE_LABELS.clamav;
  if (stage === "llm.enabled") return "本地 LLM 审查（已退役）";
  if (stage === "category.enabled") return REVIEW_POLICY_STAGE_LABELS.category;
  return REVIEW_POLICY_STAGE_LABELS[stage as ReviewPolicyStage] || stage;
}

export function reviewWorkerLabel(kind: ReviewWorkerHealth["kind"]): string {
  return REVIEW_WORKER_LABELS[kind] || kind;
}

export function reviewToolLabel(name: ReviewToolHealth["name"]): string {
  return REVIEW_TOOL_LABELS[name] || name;
}

export function createDefaultReviewPolicy(): ReviewPolicyDocument {
  return {
    schema_version: "1",
    required_stages: ["archive_verify", "static", "diff", "import_graph"],
    runtime_targets: [],
    ocr: {
      mode: "disabled",
      min_skip_confidence: 0.95,
    },
    egress_observation: {
      enabled: false,
    },
    limits: {
      cpu: 1,
      memory_mb: 768,
      pids: 128,
      timeout_seconds: 120,
      disk_mb: 2048,
      tmpfs_mb: 512,
      max_log_bytes: 1_048_576,
    },
    network_profiles: {
      install: "pypi-only-v1",
      smoke: "none",
      on_unverified: "fail_closed",
    },
    llm: {
      enabled: false,
      provider_config_ref: "config:llm-default",
      model: "",
      prompt_version: "v1",
      max_tokens: 0,
      max_cost_microusd: 0,
      input_cost_microusd_per_million_tokens: 0,
      output_cost_microusd_per_million_tokens: 0,
      max_files: 20,
      max_file_bytes: 262_144,
      required_files: [],
      timeout_seconds: 90,
      max_retries: 2,
    },
    malware: {
      clamav: false,
      clamav_config_ref: "config:clamav-default",
      yara_ruleset: null,
      max_database_age_hours: 24,
      on_unknown: "fail_closed",
      max_files: 2000,
      max_file_bytes: 8 * 1024 * 1024,
      max_total_bytes: 128 * 1024 * 1024,
      timeout_seconds: 60,
      per_file_timeout_seconds: 10,
      max_matches: 200,
      max_offsets_per_match: 16,
      max_output_bytes: 256 * 1024,
      subprocess_memory_mb: 512,
    },
    dependency: {
      enabled: false,
      advisory_config_ref: "config:dependency-default",
      max_severity: "high",
      max_data_age_hours: 24,
      on_unavailable: "manual_review",
      allow_direct_urls: false,
      allow_vcs: false,
      denied_licenses: [],
      private_package_prefixes: [],
    },
    category: {
      enabled: false,
      provider_config_ref: "config:llm-default",
      model: "",
      minimum_confidence: 0.8,
      allowed_categories: [
        "utility",
        "ai_context",
        "entertainment",
        "game",
        "media",
        "productivity",
        "integration",
        "platform_adapter",
        "provider_adapter",
        "other",
      ],
      default_category: "other",
      max_input_chars: 32_000,
      max_output_tokens: 512,
      prompt_version: "category-prompt-v1",
    },
    routing: {
      auto_approve: false,
      manual_review_at: "low",
      deterministic_reject_at: "critical",
      degraded_action: "manual_review",
      require_complete_coverage: true,
    },
  };
}

export function cloneReviewPolicy(policy: ReviewPolicyDocument): ReviewPolicyDocument {
  return JSON.parse(JSON.stringify(policy)) as ReviewPolicyDocument;
}

export function sanitizeReviewPolicyForDraft(policy: ReviewPolicyDocument): ReviewPolicyDocument {
  const cloned = cloneReviewPolicy(policy);
  const activeStages = cloned.required_stages.filter((stage) => !isLegacyReviewStage(stage));
  cloned.required_stages = activeStages.length ? activeStages : ["static"];
  cloned.malware = {
    ...cloned.malware,
    clamav: false,
  };
  cloned.llm = {
    ...cloned.llm,
    enabled: false,
    model: "",
    max_tokens: 0,
    max_cost_microusd: 0,
    input_cost_microusd_per_million_tokens: 0,
    output_cost_microusd_per_million_tokens: 0,
  };
  cloned.category = { ...cloned.category, enabled: false, model: "" };
  if (!cloned.ocr) {
    cloned.ocr = { mode: "disabled", min_skip_confidence: 0.95 };
  }
  if (!cloned.egress_observation) {
    cloned.egress_observation = { enabled: false };
  }
  return cloned;
}
