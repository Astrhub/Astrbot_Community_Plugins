import { describe, expect, it } from "vite-plus/test";
import { createDefaultReviewPolicy } from "@/utils/reviewPolicy";
import {
  parseActiveReviewPolicyResponse,
  parseReviewOperationsResponse,
  parseReviewPolicyListResponse,
  parseReviewPolicyEnvelope,
  reviewPolicyRecordSchema,
} from "./reviewPolicy";

const record = {
  id: "policy-1",
  version: "policy-v1",
  schema_version: "1",
  status: "active",
  is_default: true,
  policy: { ...createDefaultReviewPolicy(), future_option: true },
  policy_sha256: "a".repeat(64),
  base_policy_id: null,
  created_by_nickname: "core",
  validation_summary: {
    valid: true,
    schema_version: "1",
    policy_sha256: "a".repeat(64),
    readiness_checked: true,
    issues: [],
  },
  validated_at: "",
  activated_at: null,
  retired_at: null,
  created_at: "",
  updated_at: "",
};

describe("reviewPolicy schemas", () => {
  it("accepts a full record and keeps unknown document keys", () => {
    const parsed = reviewPolicyRecordSchema.parse(record);

    expect(parsed.policy.future_option).toBe(true);
    expect(parsed.policy.malware.yara_ruleset).toBeNull();
    expect(parsed.base_policy_id).toBeNull();
    expect(parsed.validated_at).toBe("");
  });

  it("rejects any policy schema version other than 1", () => {
    const upgraded = { ...record, policy: { ...record.policy, schema_version: "2" } };

    expect(reviewPolicyRecordSchema.safeParse(upgraded).success).toBe(false);
    expect(parseReviewPolicyListResponse({ items: [upgraded], limit: 100, offset: 0 })).toBeNull();
  });

  it("requires the policy key even when no policy is active", () => {
    expect(parseActiveReviewPolicyResponse({ policy: null })).toEqual({ policy: null });
    expect(parseActiveReviewPolicyResponse({})).toBeNull();
  });

  it("requires both policy and diff in a mutation receipt", () => {
    expect(parseReviewPolicyEnvelope({ policy: record })).toBeNull();
  });

  it("accepts the external reviewer kind, queue length and remote tool names", () => {
    const worker = {
      kind: "external_reviewer",
      status: "ready",
      ready: true,
      degraded: false,
      live_instances: 1,
      stale_instances: 0,
      capacity: 1,
      active_count: 1,
      queue_length: 3,
      last_observed_at: "2026-12-19T03:05:40Z",
      reasons: [],
    };
    const tool = {
      name: "archive_verify",
      enabled: false,
      configured: false,
      ready: false,
      degraded: false,
      status: "disabled",
      reasons: [],
      version: "",
      data_updated_at: null,
      freshness: "not_applicable",
      observed_at: null,
    };
    const response = {
      health: {
        review: {
          enabled: true,
          configured: false,
          ready: false,
          degraded: true,
          auto_approve_enabled: false,
          policy_auto_approve_enabled: false,
          auto_approve_effective: false,
          components: {},
        },
        workers: [worker],
        tools: [tool],
      },
      metrics: {
        available: false,
        window_started_at: "",
        collected_at: "",
        queue: [{ job_type: "external_review_reconcile", status: "queued", count: 1 }],
        stages: [],
        manual_wait: { waiting_count: 0, average_wait_seconds: 0, max_wait_seconds: 0 },
        routing: [],
        revoke: [],
      },
    };

    expect(parseReviewOperationsResponse(response)).toEqual(response);
    expect(
      parseReviewOperationsResponse({
        ...response,
        health: { ...response.health, workers: [{ ...worker, kind: "unknown_worker" }] },
      }),
    ).toBeNull();
    expect(
      parseReviewOperationsResponse({
        ...response,
        health: { ...response.health, workers: [{ ...worker, queue_length: undefined }] },
      }),
    ).toBeNull();
  });

  it("supports new external stages, ocr, egress_observation, and legacy read-only policies", () => {
    const legacy = {
      ...record,
      policy: {
        ...createDefaultReviewPolicy(),
        required_stages: ["static", "clamav", "llm_package"],
        malware: { ...createDefaultReviewPolicy().malware, clamav: true },
      },
    };
    expect(reviewPolicyRecordSchema.safeParse(legacy).success).toBe(true);

    const external = {
      ...record,
      policy: {
        ...createDefaultReviewPolicy(),
        required_stages: [
          "archive_verify",
          "static",
          "diff",
          "import_graph",
          "egress_observation",
          "triage_small_llm",
          "ocr_deep_review",
        ],
        ocr: { mode: "optional", min_skip_confidence: 0.9 },
        egress_observation: { enabled: true },
      },
    };
    const parsed = reviewPolicyRecordSchema.parse(external);
    expect(parsed.policy.ocr?.mode).toBe("optional");
    expect(parsed.policy.egress_observation?.enabled).toBe(true);
  });
});
