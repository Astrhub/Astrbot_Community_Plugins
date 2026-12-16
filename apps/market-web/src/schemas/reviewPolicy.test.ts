import { describe, expect, it } from "vite-plus/test";
import { createDefaultReviewPolicy } from "@/utils/reviewPolicy";
import {
  parseActiveReviewPolicyResponse,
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
});
