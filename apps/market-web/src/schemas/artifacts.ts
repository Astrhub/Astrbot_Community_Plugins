import { z } from "zod";

export const artifactSourceTypeSchema = z.enum(["upload", "github", "git"]);

export const artifactReviewStatusSchema = z.enum([
  "quarantined",
  "prechecking",
  "scanning",
  "pending_review",
  "changes_requested",
  "approved",
  "rejected",
  "withdrawn",
  "processing_failed",
]);

export const artifactPublicationStatusSchema = z.enum([
  "unpublished",
  "publishing",
  "published",
  "publish_failed",
  "revoking",
  "revoked",
  "revoke_failed",
]);

export const artifactRiskLevelSchema = z.enum(["none", "low", "medium", "high", "critical"]);

export const artifactReviewRunTypeSchema = z.enum([
  "precheck",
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
  "routing",
  "decision_model",
  "archive_verify",
  "egress_observation",
  "triage_small_llm",
  "ocr_deep_review",
  "pyright_typecheck",
]);

export const externalReviewPhaseSchema = z.enum([
  "pending_dispatch",
  "queued",
  "running",
  "completed",
  "degraded",
  "failed",
  "queue_timeout",
  "execution_timeout",
  "external_review_timeout",
  "cancelled",
]);

export const externalReviewRequestStateSchema = z.enum([
  "active",
  "terminal",
  "superseded",
  "cancelled",
]);

export const authorRereviewModeSchema = z.enum(["git_refresh", "reuse_existing", "upload_new"]);

export const artifactReviewRunStatusSchema = z.enum([
  "queued",
  "running",
  "succeeded",
  "failed",
  "timed_out",
  "cancelled",
]);

export const artifactReviewLabelSchema = z.enum([
  "自动审查建议",
  "确定性检查",
  "影子检查（不参与审核）",
  "静态类型侧照（不参与审核）",
]);

export const reviewSeveritySchema = z.enum(["info", "low", "medium", "high", "critical"]);

export const reviewFindingStatusSchema = z.enum(["open", "accepted", "resolved", "false_positive"]);

export const reviewDecisionSourceSchema = z.enum(["admin", "system", "policy"]);

export type ArtifactSourceType = z.output<typeof artifactSourceTypeSchema>;
export type ArtifactReviewStatus = z.output<typeof artifactReviewStatusSchema>;
export type ArtifactPublicationStatus = z.output<typeof artifactPublicationStatusSchema>;
export type ArtifactRiskLevel = z.output<typeof artifactRiskLevelSchema>;
export type ArtifactReviewRunType = z.output<typeof artifactReviewRunTypeSchema>;
export type ArtifactReviewRunStatus = z.output<typeof artifactReviewRunStatusSchema>;
export type ArtifactReviewLabel = z.output<typeof artifactReviewLabelSchema>;
export type ReviewSeverity = z.output<typeof reviewSeveritySchema>;
export type ReviewFindingStatus = z.output<typeof reviewFindingStatusSchema>;
export type ReviewDecisionSource = z.output<typeof reviewDecisionSourceSchema>;
export type ExternalReviewPhase = z.output<typeof externalReviewPhaseSchema>;
export type ExternalReviewRequestState = z.output<typeof externalReviewRequestStateSchema>;
export type AuthorRereviewMode = z.output<typeof authorRereviewModeSchema>;

/** 插件构件；后端带默认值的字段保持可选，时间戳只按字符串校验。 */
export const pluginArtifactSchema = z
  .object({
    id: z.string().min(1),
    plugin_id: z.string().min(1),
    plugin_name: z.string().optional(),
    plugin_repo: z.string().optional(),
    version: z.string(),
    normalized_version: z.string(),
    repo_version: z.string().optional(),
    published_version: z.string().optional(),
    current_artifact_id: z.string().nullable().optional(),
    matches_repo_version: z.boolean().nullable().optional(),
    can_retry_publish: z.boolean().optional(),
    source_type: artifactSourceTypeSchema,
    source_repo: z.string().optional(),
    source_ref: z.string().optional(),
    source_commit_sha: z.string().optional(),
    archive_sha256: z.string(),
    tree_sha256: z.string().optional(),
    size_bytes: z.int().nonnegative(),
    review_status: artifactReviewStatusSchema,
    publication_status: artifactPublicationStatusSchema,
    risk_level: artifactRiskLevelSchema,
    rejection_code: z.string().optional(),
    download_url: z.string().nullable().optional(),
    submitted_by: z.string().nullable().optional(),
    owner_user_id: z.string().nullable().optional(),
    suggested_category: z.string().optional(),
    category_confidence: z.number().nullable().optional(),
    category_reason: z.string().optional(),
    policy_version_id: z.string().nullable().optional(),
    base_artifact_id: z.string().nullable().optional(),
    supersedes_artifact_id: z.string().nullable().optional(),
    review_coverage: z.record(z.string(), z.unknown()).optional(),
    automated_review_completed_at: z.string().nullable().optional(),
    reviewed_at: z.string().nullable().optional(),
    published_at: z.string().nullable().optional(),
    revoked_at: z.string().nullable().optional(),
    created_at: z.string(),
    updated_at: z.string(),
  })
  .loose();

export const zipPrecheckIssueSchema = z.object({
  code: z.string(),
  severity: z.enum(["error", "warning"]),
  category: z.enum(["archive", "structure", "metadata"]),
  message: z.string(),
  path: z.string(),
  field: z.string(),
  hint: z.string(),
});
export const zipPrecheckStructureSchema = z.object({
  has_root_main_py: z.boolean(),
  metadata_file: z.enum(["metadata.yaml", "metadata.yml"]).nullable(),
  detected_wrapper_dir: z.string().nullable(),
  file_count: z.int().nonnegative(),
  unpacked_bytes: z.int().nonnegative(),
  redundant_entries: z.array(z.string()),
});
export const zipDiagnosticsSchema = z.object({
  issues: z.array(zipPrecheckIssueSchema),
  structure: zipPrecheckStructureSchema,
});
export const zipPrecheckReportSchema = zipDiagnosticsSchema.extend({
  valid: z.boolean(),
  metadata: z.record(z.string(), z.unknown()).nullable(),
  metadata_raw_text: z.string().nullable(),
});
export const zipSubmissionResultSchema = z
  .object({
    plugin: z.looseObject({
      id: z.union([z.string().min(1), z.int().positive()]),
      name: z.string().min(1),
      hosting_mode: z.literal("zip"),
    }),
    artifact: pluginArtifactSchema,
    precheck: zipPrecheckReportSchema,
  })
  .refine(({ plugin, artifact }) => String(plugin.id) === artifact.plugin_id);

export type ZipPrecheckIssue = z.output<typeof zipPrecheckIssueSchema>;
export type ZipPrecheckStructure = z.output<typeof zipPrecheckStructureSchema>;
export type ZipPrecheckReport = z.output<typeof zipPrecheckReportSchema>;
export type ZipSubmissionResult = z.output<typeof zipSubmissionResultSchema>;

export type PluginArtifact = z.output<typeof pluginArtifactSchema>;

/** 按插件聚合的队列条目。 */
export const artifactGroupSchema = z
  .object({
    plugin_id: z.string().min(1),
    plugin_name: z.string(),
    plugin_repo: z.string(),
    version_count: z.int().positive(),
    first_artifact_id: z.string().min(1),
  })
  .loose();

export type ArtifactGroup = z.output<typeof artifactGroupSchema>;

function queuePageSchema<T extends z.ZodType>(item: T) {
  return z
    .object({
      items: z.array(item),
      limit: z.int(),
      offset: z.int(),
      has_more: z.boolean(),
    })
    .loose();
}

export const artifactGroupPageSchema = queuePageSchema(artifactGroupSchema);

export const artifactVersionPageSchema = queuePageSchema(pluginArtifactSchema);

export type ArtifactQueuePage<T> = z.output<ReturnType<typeof queuePageSchema<z.ZodType<T>>>>;

export const authorRereviewResultSchema = z
  .object({
    outcome: z.enum(["new_candidate", "rescanned", "merged"]),
    mode: authorRereviewModeSchema.optional(),
    artifact_id: z.string().min(1),
    previous_artifact_id: z.string(),
    previous_normalized_version: z.string(),
    normalized_version: z.string(),
    source_commit_sha: z.string(),
    artifact: pluginArtifactSchema.nullable().optional(),
  })
  .loose();

export type AuthorRereviewResult = z.output<typeof authorRereviewResultSchema>;

export const artifactReviewRunSchema = z
  .object({
    id: z.string().min(1),
    artifact_id: z.string().min(1),
    type: artifactReviewRunTypeSchema,
    status: artifactReviewRunStatusSchema,
    attempt: z.int().positive(),
    advisory: z.boolean(),
    label: artifactReviewLabelSchema,
    summary: z.string().optional(),
    error_code: z.string().optional(),
    model: z.string().optional(),
    ruleset_version: z.string().optional(),
    tool_name: z.string().optional(),
    tool_version: z.string().optional(),
    policy_version_id: z.string().nullable().optional(),
    input_sha256: z.string().optional(),
    output_sha256: z.string().optional(),
    coverage: z.record(z.string(), z.unknown()),
    diagnostics: z.record(z.string(), z.unknown()).optional(),
    prompt_version: z.string().optional(),
    result_schema_version: z.string().optional(),
    astrbot_version: z.string().optional(),
    python_version: z.string().optional(),
    platform: z.string().optional(),
    dependency_snapshot_sha256: z.string().optional(),
    queued_at: z.string().nullable().optional(),
    started_at: z.string().nullable().optional(),
    completed_at: z.string().nullable().optional(),
    created_at: z.string(),
  })
  .loose();

export type ArtifactReviewRun = z.output<typeof artifactReviewRunSchema>;

export const artifactFindingSchema = z
  .object({
    id: z.string().min(1),
    artifact_id: z.string().min(1),
    run_id: z.string().min(1),
    fingerprint: z.string(),
    rule_id: z.string().optional(),
    file_path: z.string().optional(),
    line_start: z.int().nullable().optional(),
    line_end: z.int().nullable().optional(),
    severity: reviewSeveritySchema,
    category: z.string().optional(),
    message: z.string(),
    suggestion: z.string().optional(),
    evidence_excerpt: z.string().optional(),
    confidence: z.number().nullable().optional(),
    status: reviewFindingStatusSchema,
    source: z.string().optional(),
    deterministic: z.boolean(),
    advisory: z.boolean(),
    label: z.enum(["自动审查建议", "确定性检查"]),
    affects_current_release: z.boolean().optional(),
    version: z.int().positive(),
    created_at: z.string(),
    status_updated_at: z.string().nullable().optional(),
    metadata: z.record(z.string(), z.unknown()).optional(),
  })
  .loose();

export type ArtifactFinding = z.output<typeof artifactFindingSchema>;

export const artifactDecisionSchema = z
  .object({
    id: z.string().min(1),
    artifact_id: z.string().min(1),
    action: z.string(),
    from_status: z.string(),
    to_status: z.string(),
    reason: z.string().optional(),
    reviewer_nickname: z.string().optional(),
    policy_version: z.string().optional(),
    policy_version_id: z.string().nullable().optional(),
    source: reviewDecisionSourceSchema,
    input_run_ids: z.array(z.string()),
    input_fingerprints: z.array(z.string()),
    coverage_sha256: z.string().optional(),
    metadata: z.record(z.string(), z.unknown()),
    created_at: z.string(),
  })
  .loose();

export type ArtifactDecision = z.output<typeof artifactDecisionSchema>;

export const reviewPluginMetadataSchema = z
  .object({
    source: z.enum(["precheck", "market"]),
    desc: z.string(),
    author: z.string(),
    repo: z.string(),
  })
  .loose();

export type ReviewPluginMetadata = z.output<typeof reviewPluginMetadataSchema>;

export const externalReviewStatusSchema = z
  .object({
    request_id: z.string().min(1),
    attempt: z.int().positive(),
    reviewer_id: z.string(),
    policy_version_id: z.string(),
    phase: externalReviewPhaseSchema,
    request_state: externalReviewRequestStateSchema,
    queue_position: z.int().nonnegative().nullable().optional(),
    queued_at: z.string().nullable().optional(),
    started_at: z.string().nullable().optional(),
    last_heartbeat_at: z.string().nullable().optional(),
    queue_deadline_at: z.string().nullable().optional(),
    execution_deadline_at: z.string().nullable().optional(),
    deadline_at: z.string().nullable().optional(),
    finished_at: z.string().nullable().optional(),
    terminal_status: z.string().optional(),
    terminal_reason: z.string().optional(),
    degradation_reasons: z.array(z.string()).optional(),
    policy_compatible: z.boolean().optional(),
    incompatible_stages: z.array(z.string()).optional(),
  })
  .loose();

export type ExternalReviewStatus = z.output<typeof externalReviewStatusSchema>;

export const artifactDetailSchema = z
  .object({
    artifact: pluginArtifactSchema,
    plugin_metadata: reviewPluginMetadataSchema.nullable().optional(),
    external_review: externalReviewStatusSchema.nullable().optional(),
    policy_compatible: z.boolean().optional(),
    incompatible_stages: z.array(z.string()).optional(),
    runs: z.array(artifactReviewRunSchema),
    findings: z.array(artifactFindingSchema),
    decisions: z.array(artifactDecisionSchema),
  })
  .loose();

export type ArtifactDetail = z.output<typeof artifactDetailSchema>;

export const artifactListResponseSchema = z
  .object({ items: z.array(pluginArtifactSchema) })
  .loose();

export const artifactEnvelopeSchema = z.object({ artifact: pluginArtifactSchema }).loose();

export const retryPublicationResponseSchema = artifactEnvelopeSchema.extend({
  job_id: z.string().regex(/\S/),
});

export const reviewContextResponseSchema = z
  .object({ artifact: pluginArtifactSchema, decisions: z.array(artifactDecisionSchema) })
  .loose();

export type ReviewContextResponse = z.output<typeof reviewContextResponseSchema>;

// 重跑预检决定能否继续重跑，running 必须是布尔值，archive_sha256 不能为空。
export const retryReviewPreviewSchema = z
  .object({ running: z.boolean(), archive_sha256: z.string().regex(/\S/) })
  .loose();

export type RetryReviewPreview = z.output<typeof retryReviewPreviewSchema>;

// 解析失败时返回 null，开发环境下把被拒绝的字段路径打到控制台。
function parseOrReject<T>(label: string, schema: z.ZodType<T>, raw: unknown): T | null {
  const parsed = schema.safeParse(raw);
  if (parsed.success) return parsed.data;
  if (import.meta.env.DEV) {
    console.warn(
      `[artifacts] ${label}响应格式异常`,
      parsed.error.issues.map((issue) => issue.path.join(".")),
    );
  }
  return null;
}

export function parseArtifactListResponse(raw: unknown): { items: PluginArtifact[] } | null {
  return parseOrReject("构件列表", artifactListResponseSchema, raw);
}

export function parseArtifactGroupPage(raw: unknown): ArtifactQueuePage<ArtifactGroup> | null {
  return parseOrReject("插件队列", artifactGroupPageSchema, raw);
}

export function parseArtifactVersionPage(raw: unknown): ArtifactQueuePage<PluginArtifact> | null {
  return parseOrReject("版本列表", artifactVersionPageSchema, raw);
}

export function parseArtifactDetail(raw: unknown): ArtifactDetail | null {
  return parseOrReject("构件详情", artifactDetailSchema, raw);
}

export function parseReviewContextResponse(raw: unknown): ReviewContextResponse | null {
  return parseOrReject("审查上下文", reviewContextResponseSchema, raw);
}

export function parseAuthorRereviewResult(raw: unknown): AuthorRereviewResult | null {
  return parseOrReject("重新审查回执", authorRereviewResultSchema, raw);
}

export function parseRetryReviewPreview(raw: unknown): RetryReviewPreview | null {
  return parseOrReject("重跑预检", retryReviewPreviewSchema, raw);
}

export function parseArtifactEnvelope(raw: unknown): PluginArtifact | null {
  return parseOrReject("构件回执", artifactEnvelopeSchema, raw)?.artifact ?? null;
}
