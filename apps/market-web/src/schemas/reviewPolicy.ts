import { z } from "zod";

export const reviewPolicyStageSchema = z.enum([
  "static",
  "diff",
  "import_graph",
  "runtime",
  "category",
  "clamav",
  "yara",
  "dependency",
  "llm_package",
  "llm_file",
  "llm_summary",
  "archive_verify",
  "egress_observation",
  "triage_small_llm",
  "ocr_deep_review",
]);

export const reviewOcrModeSchema = z.enum(["disabled", "optional", "required"]);

export const reviewPolicySeveritySchema = z.enum(["info", "low", "medium", "high", "critical"]);

export const reviewToolFailureActionSchema = z.enum(["manual_review", "fail_closed"]);

export const reviewPluginCategorySchema = z.enum([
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
]);

export type ReviewPolicyStage = z.output<typeof reviewPolicyStageSchema>;
export type ReviewOcrMode = z.output<typeof reviewOcrModeSchema>;
export type ReviewPolicySeverity = z.output<typeof reviewPolicySeveritySchema>;
export type ReviewToolFailureAction = z.output<typeof reviewToolFailureActionSchema>;
export type ReviewPluginCategory = z.output<typeof reviewPluginCategorySchema>;

/** 审查策略文档 v1；所有对象放行未知键，编辑器回存时不会丢字段。 */
export const reviewPolicyDocumentSchema = z
  .object({
    schema_version: z.literal("1"),
    required_stages: z.array(reviewPolicyStageSchema).min(1),
    runtime_targets: z.array(z.object({ astrbot: z.string(), python: z.string() }).loose()),
    metadata_runtime: z
      .object({
        mode: z.enum(["shadow", "minimum"]),
        astrbot: z.string(),
        python: z.string(),
      })
      .loose()
      .optional(),
    ocr: z
      .object({
        mode: reviewOcrModeSchema,
        min_skip_confidence: z.number().min(0).max(1),
      })
      .loose()
      .optional(),
    egress_observation: z
      .object({
        enabled: z.boolean(),
      })
      .loose()
      .optional(),
    limits: z
      .object({
        cpu: z.number(),
        memory_mb: z.number(),
        pids: z.number(),
        timeout_seconds: z.number(),
        disk_mb: z.number(),
        tmpfs_mb: z.number(),
        max_log_bytes: z.number(),
      })
      .loose(),
    network_profiles: z
      .object({
        install: z.string(),
        smoke: z.string(),
        on_unverified: reviewToolFailureActionSchema,
      })
      .loose(),
    llm: z
      .object({
        enabled: z.boolean(),
        provider_config_ref: z.string(),
        model: z.string(),
        prompt_version: z.string(),
        max_tokens: z.number(),
        max_cost_microusd: z.number(),
        input_cost_microusd_per_million_tokens: z.number(),
        output_cost_microusd_per_million_tokens: z.number(),
        max_files: z.number(),
        max_file_bytes: z.number(),
        required_files: z.array(z.string()),
        timeout_seconds: z.number(),
        max_retries: z.number(),
      })
      .loose(),
    malware: z
      .object({
        clamav: z.boolean(),
        clamav_config_ref: z.string(),
        yara_ruleset: z.string().nullable(),
        max_database_age_hours: z.number(),
        on_unknown: reviewToolFailureActionSchema,
        max_files: z.number(),
        max_file_bytes: z.number(),
        max_total_bytes: z.number(),
        timeout_seconds: z.number(),
        per_file_timeout_seconds: z.number(),
        max_matches: z.number(),
        max_offsets_per_match: z.number(),
        max_output_bytes: z.number(),
        subprocess_memory_mb: z.number(),
      })
      .loose(),
    dependency: z
      .object({
        enabled: z.boolean(),
        advisory_config_ref: z.string(),
        max_severity: reviewPolicySeveritySchema,
        max_data_age_hours: z.number(),
        on_unavailable: reviewToolFailureActionSchema,
        allow_direct_urls: z.boolean(),
        allow_vcs: z.boolean(),
        denied_licenses: z.array(z.string()),
        private_package_prefixes: z.array(z.string()),
      })
      .loose(),
    category: z
      .object({
        enabled: z.boolean(),
        provider_config_ref: z.string(),
        model: z.string(),
        minimum_confidence: z.number(),
        allowed_categories: z.array(reviewPluginCategorySchema),
        default_category: reviewPluginCategorySchema,
        max_input_chars: z.number(),
        max_output_tokens: z.number(),
        prompt_version: z.string(),
      })
      .loose(),
    routing: z
      .object({
        auto_approve: z.boolean(),
        manual_review_at: reviewPolicySeveritySchema,
        deterministic_reject_at: reviewPolicySeveritySchema,
        degraded_action: reviewToolFailureActionSchema,
        require_complete_coverage: z.boolean(),
      })
      .loose(),
  })
  .loose();

export type ReviewPolicyDocument = z.output<typeof reviewPolicyDocumentSchema>;

export const reviewPolicyValidationIssueSchema = z
  .object({
    path: z.string(),
    code: z.string(),
    message: z.string(),
  })
  .loose();

export type ReviewPolicyValidationIssue = z.output<typeof reviewPolicyValidationIssueSchema>;

export const reviewPolicyValidationSummarySchema = z
  .object({
    valid: z.boolean(),
    schema_version: z.string(),
    policy_sha256: z.string(),
    readiness_checked: z.boolean(),
    issues: z.array(reviewPolicyValidationIssueSchema),
  })
  .loose();

export type ReviewPolicyValidationSummary = z.output<typeof reviewPolicyValidationSummarySchema>;

/** 审查策略版本记录；时间戳只按字符串校验，后端可能返回空字符串。 */
export const reviewPolicyRecordSchema = z
  .object({
    id: z.string().min(1),
    version: z.string().min(1),
    schema_version: z.literal("1"),
    status: z.enum(["draft", "active", "retired"]),
    is_default: z.boolean(),
    policy: reviewPolicyDocumentSchema,
    policy_sha256: z.string(),
    base_policy_id: z.string().nullable(),
    created_by_nickname: z.string(),
    validation_summary: reviewPolicyValidationSummarySchema,
    validated_at: z.string().nullable(),
    activated_at: z.string().nullable(),
    retired_at: z.string().nullable(),
    created_at: z.string(),
    updated_at: z.string(),
  })
  .loose();

export type ReviewPolicyRecord = z.output<typeof reviewPolicyRecordSchema>;

export const reviewPolicyDiffSchema = z
  .object({
    redacted: z.literal(true),
    before_sha256: z.string(),
    after_sha256: z.string(),
    added_paths: z.array(z.string()),
    removed_paths: z.array(z.string()),
    changed_paths: z.array(z.string()),
    path_count: z.number(),
    truncated: z.boolean(),
  })
  .loose();

export type ReviewPolicyDiff = z.output<typeof reviewPolicyDiffSchema>;

export const reviewWorkerHealthSchema = z
  .object({
    kind: z.enum(["artifact_worker", "external_reviewer", "runtime_runner"]),
    status: z.enum(["ready", "degraded"]),
    ready: z.boolean(),
    degraded: z.boolean(),
    live_instances: z.number(),
    stale_instances: z.number(),
    capacity: z.number(),
    active_count: z.number(),
    queue_length: z.number(),
    last_observed_at: z.string().nullable(),
    reasons: z.array(z.string()),
  })
  .loose();

export type ReviewWorkerHealth = z.output<typeof reviewWorkerHealthSchema>;

export const reviewToolHealthSchema = z
  .object({
    name: z.enum([
      "policy",
      "runtime",
      "llm",
      "clamav",
      "yara",
      "dependency",
      "archive_verify",
      "static_ast_graph",
      "yara_offline",
      "osv_dependency",
      "egress_observation",
      "triage_small_llm",
      "ocr_deep_review",
      "pyright_typecheck",
    ]),
    enabled: z.boolean(),
    configured: z.boolean(),
    ready: z.boolean(),
    degraded: z.boolean(),
    status: z.enum(["disabled", "ready", "degraded"]),
    reasons: z.array(z.string()),
    version: z.string(),
    data_updated_at: z.string().nullable(),
    freshness: z.enum(["current", "stale", "unknown", "not_applicable"]),
    observed_at: z.string().nullable(),
  })
  .loose();

export type ReviewToolHealth = z.output<typeof reviewToolHealthSchema>;

/** 审查工具健康与指标；指标里的枚举字段保持字符串，后端新增取值时不让整个面板失效。 */
export const reviewOperationsResponseSchema = z
  .object({
    health: z
      .object({
        review: z
          .object({
            mode: z.enum(["off", "manual", "external"]).optional(),
            enabled: z.boolean(),
            configured: z.boolean(),
            ready: z.boolean(),
            degraded: z.boolean(),
            auto_approve_enabled: z.boolean(),
            policy_auto_approve_enabled: z.boolean(),
            auto_approve_effective: z.boolean(),
            components: z.record(z.string(), z.unknown()),
          })
          .loose(),
        workers: z.array(reviewWorkerHealthSchema),
        tools: z.array(reviewToolHealthSchema),
      })
      .loose(),
    metrics: z
      .object({
        available: z.boolean(),
        window_started_at: z.string(),
        collected_at: z.string(),
        queue: z.array(
          z.object({ job_type: z.string(), status: z.string(), count: z.number() }).loose(),
        ),
        stages: z.array(
          z
            .object({
              run_type: z.string(),
              sample_count: z.number(),
              failure_count: z.number(),
              timeout_count: z.number(),
              average_duration_ms: z.number(),
              p95_duration_ms: z.number(),
            })
            .loose(),
        ),
        manual_wait: z
          .object({
            waiting_count: z.number(),
            average_wait_seconds: z.number(),
            max_wait_seconds: z.number(),
          })
          .loose(),
        routing: z.array(
          z.object({ action: z.string(), source: z.string(), count: z.number() }).loose(),
        ),
        revoke: z.array(z.object({ status: z.string(), count: z.number() }).loose()),
      })
      .loose(),
  })
  .loose();

export type ReviewOperationsResponse = z.output<typeof reviewOperationsResponseSchema>;

export const reviewPolicyListResponseSchema = z
  .object({
    items: z.array(reviewPolicyRecordSchema),
    limit: z.number().int(),
    offset: z.number().int(),
  })
  .loose();

export const activeReviewPolicyResponseSchema = z
  .object({
    policy: reviewPolicyRecordSchema.nullable(),
  })
  .loose();

export const reviewPolicyEnvelopeSchema = z
  .object({
    policy: reviewPolicyRecordSchema,
    diff: reviewPolicyDiffSchema,
  })
  .loose();

export const reviewPolicyDraftPayloadSchema = z.object({
  version: z.string().regex(/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/),
  policy: reviewPolicyDocumentSchema,
  reason: z.string().max(2000),
  base_policy_id: z.string().nullable().optional(),
  idempotency_key: z.string().optional(),
});

// 解析失败时返回 null，开发环境下把被拒绝的字段路径打到控制台。
function parseOrReject<T>(label: string, schema: z.ZodType<T>, raw: unknown): T | null {
  const parsed = schema.safeParse(raw);
  if (parsed.success) return parsed.data;
  if (import.meta.env.DEV) {
    console.warn(
      `[reviewPolicy] ${label}响应格式异常`,
      parsed.error.issues.map((issue) => issue.path.join(".")),
    );
  }
  return null;
}

export function parseReviewPolicyListResponse(
  raw: unknown,
): z.output<typeof reviewPolicyListResponseSchema> | null {
  return parseOrReject("策略列表", reviewPolicyListResponseSchema, raw);
}

export function parseActiveReviewPolicyResponse(
  raw: unknown,
): z.output<typeof activeReviewPolicyResponseSchema> | null {
  return parseOrReject("当前策略", activeReviewPolicyResponseSchema, raw);
}

export function parseReviewOperationsResponse(raw: unknown): ReviewOperationsResponse | null {
  return parseOrReject("审查健康", reviewOperationsResponseSchema, raw);
}

export function parseReviewPolicyEnvelope(
  raw: unknown,
): z.output<typeof reviewPolicyEnvelopeSchema> | null {
  return parseOrReject("策略回执", reviewPolicyEnvelopeSchema, raw);
}
