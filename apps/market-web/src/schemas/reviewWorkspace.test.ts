import { describe, expect, it } from "vite-plus/test";
import {
  artifactDiffLineSchema,
  parseArtifactFileContentResponse,
  parseReviewCommentEnvelope,
  parseReviewHistoryResponse,
  parseStableRiskResponse,
} from "./reviewWorkspace";

const artifact = {
  id: "artifact-1",
  plugin_id: "astrbot_plugin_demo",
  version: "v1.0.0",
  normalized_version: "1.0.0",
  source_type: "github",
  archive_sha256: "a".repeat(64),
  size_bytes: 128,
  review_status: "approved",
  publication_status: "published",
  risk_level: "none",
  created_at: "2026-07-10T00:00:00Z",
  updated_at: "2026-07-10T00:00:00Z",
};

const file = {
  id: "file-1",
  artifact_id: "artifact-1",
  path: "main.py",
  language: "python",
  mime_type: "text/x-python",
  sha256: "b".repeat(64),
  size_bytes: 10,
  line_count: null,
  is_text: true,
  is_entrypoint: true,
  is_reachable: true,
  graph_status: "complete",
  content_available: true,
};

describe("review workspace schemas", () => {
  it("accepts nullable line numbers and rejects malformed content", () => {
    const content = {
      artifact_id: "artifact-1",
      tree_sha256: "a".repeat(64),
      file,
      encoding: "utf-8",
      start_line: 1,
      end_line: null,
      total_lines: 0,
      truncated: false,
      lines: [],
    };
    expect(parseArtifactFileContentResponse(content)).toEqual(content);
    expect(parseArtifactFileContentResponse({ ...content, lines: "1" })).toBeNull();

    const addedLine = {
      kind: "add",
      prefix: "+",
      newline: "lf",
      text: "pass",
      old_line: null,
      new_line: 1,
    };
    expect(artifactDiffLineSchema.parse(addedLine)).toEqual(addedLine);
    expect(artifactDiffLineSchema.safeParse({ ...addedLine, new_line: 0 }).success).toBe(false);
  });

  it("requires the comment envelope and a boolean has_more with a nullable cursor", () => {
    expect(parseReviewCommentEnvelope({ comment: { id: "comment-1" } })).toBeNull();
    expect(
      parseReviewHistoryResponse({
        artifact_id: "artifact-1",
        items: [],
        has_more: false,
        next_cursor: null,
      }),
    ).toEqual({ artifact_id: "artifact-1", items: [], has_more: false, next_cursor: null });
    expect(
      parseReviewHistoryResponse({ artifact_id: "artifact-1", items: [], next_cursor: null }),
    ).toBeNull();
  });

  it("requires the stable artifact inside a stable-risk receipt", () => {
    const receipt = {
      candidate_artifact_id: "artifact-1",
      finding_id: "finding-1",
      affects_current_release: true,
      correlation: {
        kind: "admin_confirmation",
        deterministic: false,
        candidate_artifact_id: "artifact-1",
        stable_artifact_id: "artifact-stable",
        finding_id: "finding-1",
      },
      stable_artifact: artifact,
    };
    expect(parseStableRiskResponse(receipt)).toEqual(receipt);
    expect(parseStableRiskResponse({ ...receipt, stable_artifact: {} })).toBeNull();
    expect(parseStableRiskResponse({ ...receipt, affects_current_release: false })).toBeNull();
  });
});
