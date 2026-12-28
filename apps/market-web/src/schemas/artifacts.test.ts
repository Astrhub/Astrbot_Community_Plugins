import { describe, expect, it } from "vite-plus/test";
import {
  artifactReviewRunTypeSchema,
  parseArtifactDetail,
  parseArtifactGroupPage,
  parseAuthorRereviewResult,
  parseRetryReviewPreview,
  parseReviewContextResponse,
  pluginArtifactSchema,
  retryReviewPreviewSchema,
} from "./artifacts";

function artifact(overrides: Record<string, unknown> = {}) {
  return {
    id: "artifact-1",
    plugin_id: "astrbot_plugin_demo",
    version: "v1.0.0",
    normalized_version: "1.0.0",
    source_type: "github",
    archive_sha256: "a".repeat(64),
    size_bytes: 128,
    review_status: "pending_review",
    publication_status: "unpublished",
    risk_level: "medium",
    created_at: "2026-07-10T00:00:00Z",
    updated_at: "2026-07-10T00:00:00Z",
    ...overrides,
  };
}

describe("artifact schemas", () => {
  it("accepts nullable fields and keeps unknown keys on a valid artifact", () => {
    const parsed = pluginArtifactSchema.parse(
      artifact({ base_artifact_id: null, download_url: null, reviewed_at: "", future_flag: true }),
    );
    expect(parsed.base_artifact_id).toBeNull();
    expect(parsed.reviewed_at).toBe("");
    expect(parsed.future_flag).toBe(true);
    expect(pluginArtifactSchema.safeParse(artifact({ review_status: "unknown" })).success).toBe(
      false,
    );
    expect(pluginArtifactSchema.safeParse({ id: "artifact-1" }).success).toBe(false);
  });

  it("requires the preview flags that guard a retry", () => {
    expect(parseRetryReviewPreview({ running: false, archive_sha256: "a".repeat(64) })).toEqual({
      running: false,
      archive_sha256: "a".repeat(64),
    });
    expect(retryReviewPreviewSchema.safeParse({ running: "no", archive_sha256: "a" }).success).toBe(
      false,
    );
    expect(retryReviewPreviewSchema.safeParse({ running: false, archive_sha256: "" }).success).toBe(
      false,
    );
  });

  it("accepts legacy and external review run types, external review status, and rereview modes", () => {
    for (const runType of [
      "clamav",
      "category",
      "llm_package",
      "llm_file",
      "llm_summary",
      "archive_verify",
      "egress_observation",
      "triage_small_llm",
      "ocr_deep_review",
    ]) {
      expect(artifactReviewRunTypeSchema.safeParse(runType).success).toBe(true);
    }

    const detail = {
      artifact: artifact(),
      external_review: {
        request_id: "req-1",
        attempt: 1,
        reviewer_id: "reviewer-main",
        policy_version_id: "policy-v2",
        phase: "queued",
        request_state: "active",
        queue_position: 2,
        queued_at: "2026-07-10T00:01:00Z",
        started_at: null,
        last_heartbeat_at: null,
        deadline_at: "2026-07-10T00:36:00Z",
        degradation_reasons: [],
        policy_compatible: true,
        incompatible_stages: [],
      },
      runs: [
        {
          id: "run-decision",
          artifact_id: "artifact-1",
          type: "decision_model",
          status: "failed",
          attempt: 1,
          advisory: true,
          label: "自动审查建议",
          coverage: { outcome: "degraded" },
          diagnostics: { error_type: "invalid_response" },
          created_at: "2026-07-10T00:01:00Z",
        },
      ],
      findings: [],
      decisions: [],
    };
    expect(parseArtifactDetail(detail)?.external_review?.queue_position).toBe(2);
    expect(parseArtifactDetail(detail)?.runs[0]?.diagnostics?.error_type).toBe("invalid_response");

    const rereview = parseAuthorRereviewResult({
      outcome: "new_candidate",
      mode: "upload_new",
      artifact_id: "artifact-2",
      previous_artifact_id: "artifact-1",
      previous_normalized_version: "1.0.0",
      normalized_version: "1.0.1",
      source_commit_sha: "",
      artifact: artifact({ id: "artifact-2", source_type: "upload" }),
    });
    expect(rereview?.mode).toBe("upload_new");
    expect(rereview?.artifact?.id).toBe("artifact-2");
  });

  it("validates detail, context and group pages against the backend shape", () => {
    const detail = { artifact: artifact(), runs: [], findings: [], decisions: [] };
    expect(parseArtifactDetail(detail)).toEqual(detail);
    expect(parseArtifactDetail({ artifact: artifact(), runs: "none" })).toBeNull();
    expect(parseReviewContextResponse({ artifact: artifact(), decisions: [] })).toEqual({
      artifact: artifact(),
      decisions: [],
    });
    expect(parseReviewContextResponse({ artifact: artifact() })).toBeNull();
    const group = {
      plugin_id: "astrbot_plugin_demo",
      plugin_name: "Demo",
      plugin_repo: "owner/repo",
      version_count: 2,
      first_artifact_id: "artifact-1",
    };
    expect(
      parseArtifactGroupPage({ items: [group], limit: 20, offset: 0, has_more: false }),
    ).toEqual({ items: [group], limit: 20, offset: 0, has_more: false });
    expect(parseArtifactGroupPage({ items: [{ plugin_id: "astrbot_plugin_demo" }] })).toBeNull();
  });

  it("accepts pyright side-check runs, labels, coverage and origin metadata", () => {
    expect(artifactReviewRunTypeSchema.safeParse("pyright_typecheck").success).toBe(true);

    const detail = {
      artifact: artifact(),
      runs: [
        {
          id: "run-pyright",
          artifact_id: "artifact-1",
          type: "pyright_typecheck",
          status: "succeeded",
          attempt: 1,
          advisory: true,
          label: "静态类型侧照（不参与审核）",
          tool_name: "pyright",
          tool_version: "1.1.405",
          coverage: {
            stage_name: "pyright_typecheck",
            outcome: "completed",
            complete: true,
            mode: "basic",
            config_source: "repo_sanitized",
            venv_mode: "no_venv_fallback",
            checked_file_count: 12,
            error_count: 1,
            warning_count: 2,
            information_count: 3,
            truncated: false,
            config_warnings: ["已移除仓库配置中的危险插件加载项"],
            error_code: null,
          },
          created_at: "2026-07-10T00:00:00Z",
        },
        {
          id: "run-dep",
          artifact_id: "artifact-1",
          type: "dependency",
          status: "succeeded",
          attempt: 1,
          advisory: false,
          label: "确定性检查",
          coverage: {
            stage_name: "osv_dependency",
            framework_package_count: 40,
            plugin_package_count: 9,
            framework_vulnerability_count: 3,
            plugin_vulnerability_count: 1,
          },
          created_at: "2026-07-10T00:00:00Z",
        },
      ],
      findings: [
        {
          id: "finding-pyright",
          artifact_id: "artifact-1",
          run_id: "run-pyright",
          fingerprint: "fp-pyright",
          rule_id: "reportPrivateImportUsage",
          severity: "info",
          message: "类型注解不完整",
          status: "open",
          source: "static",
          deterministic: true,
          advisory: false,
          label: "确定性检查",
          metadata: { check_id: "pyright_typecheck", advisory_side_check: true },
          version: 1,
          created_at: "2026-07-10T00:00:00Z",
        },
        {
          id: "finding-framework",
          artifact_id: "artifact-1",
          run_id: "run-dep",
          fingerprint: "fp-framework",
          severity: "medium",
          message: "框架基线 pillow 漏洞",
          status: "open",
          source: "dependency",
          deterministic: true,
          advisory: false,
          label: "确定性检查",
          metadata: { origin: "framework", framework_baseline: true },
          version: 1,
          created_at: "2026-07-10T00:00:00Z",
        },
      ],
      decisions: [],
    };

    const parsed = parseArtifactDetail(detail);
    expect(parsed).not.toBeNull();
    expect(parsed?.runs[0]?.label).toBe("静态类型侧照（不参与审核）");
    expect(parsed?.runs[1]?.coverage.framework_vulnerability_count).toBe(3);
    expect(parsed?.findings[0]?.metadata?.check_id).toBe("pyright_typecheck");
    expect(parsed?.findings[1]?.metadata?.origin).toBe("framework");
  });
});
