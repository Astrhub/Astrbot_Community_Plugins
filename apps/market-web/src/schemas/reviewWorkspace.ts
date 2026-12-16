import { z } from "zod";
import { pluginArtifactSchema } from "./artifacts";

export const artifactGraphStatusSchema = z.enum([
  "not_analyzed",
  "complete",
  "incomplete",
  "not_applicable",
]);

export const artifactDiffChangeTypeSchema = z.enum([
  "added",
  "deleted",
  "modified",
  "unchanged",
  "renamed",
]);

export const artifactDiffLineKindSchema = z.enum(["context", "delete", "add"]);

export const artifactDiffLinePrefixSchema = z.enum([" ", "-", "+"]);

export const artifactDiffNewlineSchema = z.enum(["none", "lf", "crlf", "cr"]);

export const reviewCommentSideSchema = z.enum(["base", "current"]);

export const reviewCommentEventTypeSchema = z.enum([
  "create",
  "edit",
  "reply",
  "resolve",
  "reopen",
  "author_addressed",
]);

export const reviewCommentEventRoleSchema = z.enum(["author", "admin", "core_admin", "system"]);

export const reviewCommentRoleSchema = z.enum(["admin", "core_admin"]);

export const reviewHistoryEventTypeSchema = z.enum([
  "artifact_submitted",
  "comment_event",
  "decision",
  "finding",
  "finding_event",
  "policy_event",
  "publication_publish_failed",
  "publication_published",
  "publication_revoke_failed",
  "publication_revoked",
  "run",
]);

export const stableRiskEvidenceKindSchema = z.enum([
  "path_sha",
  "dependency",
  "fingerprint",
  "admin_confirmation",
]);

export type ArtifactGraphStatus = z.output<typeof artifactGraphStatusSchema>;
export type ArtifactDiffChangeType = z.output<typeof artifactDiffChangeTypeSchema>;
export type ArtifactDiffLineKind = z.output<typeof artifactDiffLineKindSchema>;
export type ArtifactDiffLinePrefix = z.output<typeof artifactDiffLinePrefixSchema>;
export type ArtifactDiffNewline = z.output<typeof artifactDiffNewlineSchema>;
export type ReviewCommentSide = z.output<typeof reviewCommentSideSchema>;
export type ReviewCommentEventType = z.output<typeof reviewCommentEventTypeSchema>;
export type ReviewCommentEventRole = z.output<typeof reviewCommentEventRoleSchema>;
export type ReviewCommentRole = z.output<typeof reviewCommentRoleSchema>;
export type ReviewHistoryEventType = z.output<typeof reviewHistoryEventTypeSchema>;
export type StableRiskEvidenceKind = z.output<typeof stableRiskEvidenceKindSchema>;

export const artifactFileSchema = z
  .object({
    id: z.string().min(1),
    artifact_id: z.string().min(1),
    path: z.string(),
    language: z.string(),
    mime_type: z.string(),
    sha256: z.string(),
    size_bytes: z.int().nonnegative(),
    line_count: z.int().nonnegative().nullable(),
    is_text: z.boolean(),
    is_entrypoint: z.boolean(),
    is_reachable: z.boolean(),
    graph_status: artifactGraphStatusSchema,
    content_available: z.boolean(),
  })
  .loose();

export type ArtifactFile = z.output<typeof artifactFileSchema>;

export const artifactFileListResponseSchema = z
  .object({
    artifact_id: z.string().min(1),
    tree_sha256: z.string(),
    items: z.array(artifactFileSchema),
    total: z.int().nonnegative(),
    limit: z.int().positive(),
    offset: z.int().nonnegative(),
  })
  .loose();

export type ArtifactFileListResponse = z.output<typeof artifactFileListResponseSchema>;

export const artifactTextLineSchema = z
  .object({ number: z.int().positive(), text: z.string() })
  .loose();

export type ArtifactTextLine = z.output<typeof artifactTextLineSchema>;

export const artifactFileContentResponseSchema = z
  .object({
    artifact_id: z.string().min(1),
    tree_sha256: z.string(),
    file: artifactFileSchema,
    encoding: z.literal("utf-8"),
    start_line: z.int().positive(),
    end_line: z.int().positive().nullable(),
    total_lines: z.int().nonnegative(),
    truncated: z.boolean(),
    lines: z.array(artifactTextLineSchema),
  })
  .loose();

export type ArtifactFileContentResponse = z.output<typeof artifactFileContentResponseSchema>;

export const artifactDiffStatsSchema = z
  .object({
    base_size_bytes: z.int().nonnegative().nullable(),
    current_size_bytes: z.int().nonnegative().nullable(),
    base_line_count: z.int().nonnegative().nullable(),
    current_line_count: z.int().nonnegative().nullable(),
    forced_review: z.boolean(),
    binary: z.boolean(),
    added_lines: z.int().nonnegative(),
    deleted_lines: z.int().nonnegative(),
    hunk_count: z.int().nonnegative(),
    hunks_complete: z.boolean(),
    hunks_omitted: z.int().nonnegative(),
    hunks_omitted_reason: z.string(),
    hunks_truncated: z.boolean(),
  })
  .loose();

export type ArtifactDiffStats = z.output<typeof artifactDiffStatsSchema>;

export const artifactDiffSchema = z
  .object({
    id: z.string().min(1),
    artifact_id: z.string().min(1),
    base_artifact_id: z.string().nullable(),
    base_file_id: z.string().nullable(),
    current_file_id: z.string().nullable(),
    path: z.string(),
    base_path: z.string(),
    change_type: artifactDiffChangeTypeSchema,
    base_sha256: z.string().nullable(),
    current_sha256: z.string().nullable(),
    base_tree_sha256: z.string().nullable(),
    current_tree_sha256: z.string(),
    stats: artifactDiffStatsSchema,
    has_hunks: z.boolean(),
    created_at: z.string().nullable(),
  })
  .loose();

export type ArtifactDiff = z.output<typeof artifactDiffSchema>;

export const artifactDiffListResponseSchema = z
  .object({
    artifact_id: z.string().min(1),
    tree_sha256: z.string(),
    items: z.array(artifactDiffSchema),
    total: z.int().nonnegative(),
    limit: z.int().positive(),
    offset: z.int().nonnegative(),
  })
  .loose();

export type ArtifactDiffListResponse = z.output<typeof artifactDiffListResponseSchema>;

export const artifactDiffLineSchema = z
  .object({
    kind: artifactDiffLineKindSchema,
    prefix: artifactDiffLinePrefixSchema,
    text: z.string(),
    newline: artifactDiffNewlineSchema,
    old_line: z.int().positive().nullable(),
    new_line: z.int().positive().nullable(),
  })
  .loose();

export type ArtifactDiffLine = z.output<typeof artifactDiffLineSchema>;

export const artifactDiffHunkSchema = z
  .object({
    id: z.string().min(1),
    header: z.string(),
    old_start: z.int().nonnegative(),
    old_lines: z.int().nonnegative(),
    new_start: z.int().nonnegative(),
    new_lines: z.int().nonnegative(),
    lines: z.array(artifactDiffLineSchema),
  })
  .loose();

export type ArtifactDiffHunk = z.output<typeof artifactDiffHunkSchema>;

export const artifactDiffContentResponseSchema = z
  .object({
    artifact_id: z.string().min(1),
    tree_sha256: z.string(),
    diff: artifactDiffSchema,
    hunks_available: z.boolean(),
    unavailable_reason: z.string(),
    schema_version: z.string(),
    tool_version: z.string(),
    context_lines: z.int().min(0).max(20),
    truncated: z.boolean(),
    omitted_hunks: z.int().nonnegative(),
    hunks: z.array(artifactDiffHunkSchema),
  })
  .loose();

export type ArtifactDiffContentResponse = z.output<typeof artifactDiffContentResponseSchema>;

export const reviewCommentEventSchema = z
  .object({
    id: z.string().min(1),
    thread_id: z.string().min(1),
    type: reviewCommentEventTypeSchema,
    body: z.string(),
    actor_nickname: z.string(),
    actor_role: reviewCommentEventRoleSchema,
    expected_version: z.int().nonnegative(),
    resulting_version: z.int().positive(),
    created_at: z.string(),
  })
  .loose();

export type ReviewCommentEvent = z.output<typeof reviewCommentEventSchema>;

export const reviewCommentSchema = z
  .object({
    id: z.string().min(1),
    artifact_id: z.string().min(1),
    source_thread_id: z.string().nullable(),
    file_id: z.string().nullable(),
    file_path: z.string(),
    file_sha256: z.string(),
    side: reviewCommentSideSchema,
    line_start: z.int().positive(),
    line_end: z.int().positive(),
    body: z.string(),
    reviewer_nickname: z.string(),
    reviewer_role: reviewCommentRoleSchema,
    resolved: z.boolean(),
    resolved_by_nickname: z.string(),
    locked_at: z.string().nullable(),
    version: z.int().positive(),
    created_at: z.string(),
    updated_at: z.string(),
    resolved_at: z.string().nullable(),
    event_count: z.int().nonnegative(),
    events_truncated: z.boolean(),
    events: z.array(reviewCommentEventSchema),
  })
  .loose();

export type ReviewComment = z.output<typeof reviewCommentSchema>;

export const reviewCommentListResponseSchema = z
  .object({
    artifact_id: z.string().min(1),
    items: z.array(reviewCommentSchema),
    total: z.int().nonnegative(),
    limit: z.int().positive(),
    offset: z.int().nonnegative(),
  })
  .loose();

export type ReviewCommentListResponse = z.output<typeof reviewCommentListResponseSchema>;

export const reviewCommentEnvelopeSchema = z.object({ comment: reviewCommentSchema }).loose();

export const reviewHistoryEventSchema = z
  .object({
    id: z.string().min(1),
    type: reviewHistoryEventTypeSchema,
    occurred_at: z.string(),
    source: z.string(),
    actor_nickname: z.string(),
    actor_role: z.string(),
    idempotency_key: z.string(),
    policy_version_id: z.string().nullable(),
    payload: z.record(z.string(), z.unknown()),
  })
  .loose();

export type ReviewHistoryEvent = z.output<typeof reviewHistoryEventSchema>;

export const reviewHistoryResponseSchema = z
  .object({
    artifact_id: z.string().min(1),
    items: z.array(reviewHistoryEventSchema),
    has_more: z.boolean(),
    next_cursor: z.string().nullable(),
  })
  .loose();

export type ReviewHistoryResponse = z.output<typeof reviewHistoryResponseSchema>;

export const stableRiskEvidenceSchema = z
  .object({
    kind: stableRiskEvidenceKindSchema,
    deterministic: z.boolean(),
    candidate_artifact_id: z.string().min(1),
    stable_artifact_id: z.string().min(1),
    finding_id: z.string().min(1),
    fingerprint: z.string().optional(),
    path: z.string().optional(),
    file_sha256: z.string().optional(),
    package_name: z.string().optional(),
    package_version: z.string().optional(),
    advisory_id: z.string().optional(),
    tool_name: z.string().optional(),
    tool_version: z.string().optional(),
    ruleset_version: z.string().optional(),
    confirmed_by_nickname: z.string().optional(),
    reason: z.string().optional(),
  })
  .loose();

export type StableRiskEvidence = z.output<typeof stableRiskEvidenceSchema>;

export const stableRiskResponseSchema = z
  .object({
    candidate_artifact_id: z.string().min(1),
    finding_id: z.string().min(1),
    affects_current_release: z.literal(true),
    correlation: stableRiskEvidenceSchema,
    stable_artifact: pluginArtifactSchema,
  })
  .loose();

export type StableRiskResponse = z.output<typeof stableRiskResponseSchema>;

// 解析失败时返回 null，开发环境下把被拒绝的字段路径打到控制台。
function parseOrReject<T>(label: string, schema: z.ZodType<T>, raw: unknown): T | null {
  const parsed = schema.safeParse(raw);
  if (parsed.success) return parsed.data;
  if (import.meta.env.DEV) {
    console.warn(
      `[reviewWorkspace] ${label}响应格式异常`,
      parsed.error.issues.map((issue) => issue.path.join(".")),
    );
  }
  return null;
}

export function parseArtifactFileListResponse(raw: unknown): ArtifactFileListResponse | null {
  return parseOrReject("文件列表", artifactFileListResponseSchema, raw);
}

export function parseArtifactFileContentResponse(raw: unknown): ArtifactFileContentResponse | null {
  return parseOrReject("文件内容", artifactFileContentResponseSchema, raw);
}

export function parseArtifactDiffListResponse(raw: unknown): ArtifactDiffListResponse | null {
  return parseOrReject("Diff 列表", artifactDiffListResponseSchema, raw);
}

export function parseArtifactDiffContentResponse(raw: unknown): ArtifactDiffContentResponse | null {
  return parseOrReject("Diff 内容", artifactDiffContentResponseSchema, raw);
}

export function parseReviewCommentListResponse(raw: unknown): ReviewCommentListResponse | null {
  return parseOrReject("评论列表", reviewCommentListResponseSchema, raw);
}

export function parseReviewCommentEnvelope(raw: unknown): ReviewComment | null {
  return parseOrReject("评论回执", reviewCommentEnvelopeSchema, raw)?.comment ?? null;
}

export function parseReviewHistoryResponse(raw: unknown): ReviewHistoryResponse | null {
  return parseOrReject("审查历史", reviewHistoryResponseSchema, raw);
}

export function parseStableRiskResponse(raw: unknown): StableRiskResponse | null {
  return parseOrReject("稳定风险回执", stableRiskResponseSchema, raw);
}
