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
      runs: [],
      findings: [],
      decisions: [],
    };
    expect(parseArtifactDetail(detail)?.external_review?.queue_position).toBe(2);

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
});
