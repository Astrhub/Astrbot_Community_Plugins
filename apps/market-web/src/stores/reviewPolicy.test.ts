// @vitest-environment jsdom

import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { createDefaultReviewPolicy } from "@/utils/reviewPolicy";
import { ReviewPolicyApiError, useReviewPolicyStore } from "./reviewPolicy";

const INVALID_RESPONSE_MESSAGE = "策略响应格式异常，请稍后重试";

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === "string") return input;
  return input instanceof URL ? input.href : input.url;
}

function policy(status: "draft" | "active" | "retired" = "active") {
  return {
    id: "policy-1",
    version: "policy-v1",
    schema_version: "1",
    status,
    is_default: true,
    policy: createDefaultReviewPolicy(),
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
    validated_at: "2026-07-17T00:00:00Z",
    activated_at: status === "active" ? "2026-07-17T00:00:00Z" : null,
    retired_at: status === "retired" ? "2026-07-17T00:00:00Z" : null,
    created_at: "2026-07-17T00:00:00Z",
    updated_at: "2026-07-17T00:00:00Z",
  };
}

function diff(afterSha256 = "a".repeat(64)) {
  return {
    redacted: true,
    before_sha256: "",
    after_sha256: afterSha256,
    added_paths: [],
    removed_paths: [],
    changed_paths: [],
    path_count: 0,
    truncated: false,
  };
}

function operations() {
  return {
    health: {
      review: {
        enabled: true,
        configured: true,
        ready: true,
        degraded: false,
        auto_approve_enabled: false,
        policy_auto_approve_enabled: false,
        auto_approve_effective: false,
        components: {},
      },
      workers: [],
      tools: [],
    },
    metrics: {
      available: false,
      window_started_at: "",
      collected_at: "",
      queue: [],
      stages: [],
      manual_wait: { waiting_count: 0, average_wait_seconds: 0, max_wait_seconds: 0 },
      routing: [],
      revoke: [],
    },
  };
}

describe("useReviewPolicyStore", () => {
  beforeEach(() => setActivePinia(createPinia()));
  afterEach(() => vi.unstubAllGlobals());

  it("loads only the active snapshot for a normal administrator", async () => {
    let requestedUrl = "";
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      requestedUrl = requestUrl(input);
      return jsonResponse({ policy: policy() });
    });
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewPolicyStore();

    await store.load(false);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(requestedUrl).toContain("/v1/admin/review-policies/active");
    expect(store.policies).toHaveLength(1);
    expect(store.operations).toBeNull();
  });

  it("treats a missing active policy as an empty list", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => jsonResponse({ policy: null })),
    );
    const store = useReviewPolicyStore();

    await store.load(false);

    expect(store.policies).toEqual([]);
    expect(store.activePolicy).toBeNull();
    expect(store.error).toBe("");
  });

  it("loads core policy versions and operations in parallel", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = requestUrl(input);
      if (url.includes("review-tools/health")) {
        return jsonResponse(operations());
      }
      return jsonResponse({ items: [policy()], limit: 100, offset: 0 });
    });
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewPolicyStore();

    await store.load(true);

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(store.activePolicy?.id).toBe("policy-1");
    expect(store.operations).not.toBeNull();
    expect(store.error).toBe("");
  });

  it("rejects an invalid policy list and keeps the previously loaded policies", async () => {
    let listResponse: unknown = { items: [policy()], limit: 100, offset: 0 };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        if (requestUrl(input).includes("review-tools/health")) return jsonResponse(operations());
        return jsonResponse(listResponse);
      }),
    );
    const store = useReviewPolicyStore();
    await store.load(true);

    listResponse = { items: [{ version: "policy-v2" }], limit: 100, offset: 0 };
    const caught = await store.load(true).catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ReviewPolicyApiError);
    expect(caught).toMatchObject({ status: 200, code: "invalid_response" });
    expect(store.policies.map((item) => item.id)).toEqual(["policy-1"]);
    expect(store.error).toBe(INVALID_RESPONSE_MESSAGE);
  });

  it("reports an invalid health response without dropping policies or earlier operations", async () => {
    let healthResponse: unknown = operations();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        if (requestUrl(input).includes("review-tools/health")) return jsonResponse(healthResponse);
        return jsonResponse({ items: [policy()], limit: 100, offset: 0 });
      }),
    );
    const store = useReviewPolicyStore();
    await store.load(true);
    const earlierOperations = store.operations;

    healthResponse = { health: { workers: [], tools: [] }, metrics: {} };
    await store.load(true);

    expect(store.error).toBe(INVALID_RESPONSE_MESSAGE);
    expect(store.operations).toBe(earlierOperations);
    expect(store.policies.map((item) => item.id)).toEqual(["policy-1"]);
  });

  it("rejects a mutation receipt without diff and keeps lastDiff and policies", async () => {
    let receipt: unknown = { policy: policy("draft"), diff: diff() };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => jsonResponse(receipt)),
    );
    const store = useReviewPolicyStore();
    await store.validatePolicy("policy-1", "first check");

    receipt = { policy: { ...policy("draft"), id: "policy-2" } };
    const caught = await store
      .validatePolicy("policy-1", "second check")
      .catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ReviewPolicyApiError);
    expect(caught).toMatchObject({ code: "invalid_response" });
    expect(store.lastDiff).toEqual(diff());
    expect(store.policies.map((item) => item.id)).toEqual(["policy-1"]);
  });

  it("rejects an invalid draft version before sending the request", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewPolicyStore();

    const caught = await store
      .createDraft({
        version: "policy v2!",
        policy: createDefaultReviewPolicy(),
        reason: "New policy",
      })
      .catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ReviewPolicyApiError);
    expect(caught).toMatchObject({ status: 400, code: "invalid_payload" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("keeps structured policy conflicts for UI recovery", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        jsonResponse(
          {
            detail: {
              code: "review_policy_activation_conflict",
              message: "Active policy changed",
            },
          },
          409,
        ),
      ),
    );
    const store = useReviewPolicyStore();

    const caught = await store
      .transitionPolicy("policy-1", "activate", "Activate")
      .catch((error: unknown) => error);

    expect(caught).toBeInstanceOf(ReviewPolicyApiError);
    expect(caught).toMatchObject({ status: 409, code: "review_policy_activation_conflict" });
    expect(store.mutating).toBe(false);
  });

  it("sends no secret values while preserving server config references", async () => {
    let body = "";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
        body = typeof init?.body === "string" ? init.body : "";
        return jsonResponse({
          policy: policy("draft"),
          diff: diff(),
        });
      }),
    );
    const store = useReviewPolicyStore();

    await store.createDraft({
      version: "policy-v2",
      policy: createDefaultReviewPolicy(),
      reason: "New policy",
    });

    expect(body).toContain("config:llm-default");
    expect(body).not.toContain("api_key");
    expect(body).not.toContain("endpoint_url");
    expect(store.lastDiff?.redacted).toBe(true);
  });

  it("creates new drafts with ClamAV disabled, no legacy stages, and external ocr/egress settings", async () => {
    let body = "";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
        body = typeof init?.body === "string" ? init.body : "";
        return jsonResponse({
          policy: policy("draft"),
          diff: diff(),
        });
      }),
    );
    const store = useReviewPolicyStore();
    const draft = createDefaultReviewPolicy();
    draft.ocr = { mode: "optional", min_skip_confidence: 0.92 };
    draft.egress_observation = { enabled: true };

    await store.createDraft({
      version: "policy-external-v1",
      policy: draft,
      reason: "启用外部审查阶段",
    });

    const parsedBody = JSON.parse(body);
    expect(parsedBody.policy.malware.clamav).toBe(false);
    expect(parsedBody.policy.required_stages).not.toContain("clamav");
    expect(parsedBody.policy.required_stages).toContain("archive_verify");
    expect(parsedBody.policy.ocr).toEqual({ mode: "optional", min_skip_confidence: 0.92 });
    expect(parsedBody.policy.egress_observation).toEqual({ enabled: true });
  });

  it("loads pyright tool health and independent component data timestamps through the store", async () => {
    const base = operations();
    const payload = {
      ...base,
      health: {
        ...base.health,
        review: {
          ...base.health.review,
          components: {
            yara_offline: { ready: true, data_updated_at: "2026-12-25T01:00:00Z" },
            osv_dependency: { ready: true, data_updated_at: "2026-12-20T02:00:00Z" },
          },
        },
        tools: [
          {
            name: "pyright_typecheck",
            enabled: true,
            configured: true,
            ready: true,
            degraded: false,
            status: "ready",
            reasons: [],
            version: "1.1.405",
            data_updated_at: "2026-12-25T03:00:00Z",
            freshness: "not_applicable",
            observed_at: "2026-12-25T04:00:00Z",
          },
        ],
      },
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) =>
        requestUrl(input).includes("review-tools/health")
          ? jsonResponse(payload)
          : jsonResponse({ items: [policy()], limit: 100, offset: 0 }),
      ),
    );
    const store = useReviewPolicyStore();

    await store.load(true);

    expect(store.error).toBe("");
    expect(store.operations?.health.tools[0]).toMatchObject({
      name: "pyright_typecheck",
      data_updated_at: "2026-12-25T03:00:00Z",
    });
    const components = store.operations?.health.review.components as Record<
      string,
      { data_updated_at: string }
    >;
    expect(components.yara_offline.data_updated_at).toBe("2026-12-25T01:00:00Z");
    expect(components.osv_dependency.data_updated_at).toBe("2026-12-20T02:00:00Z");
  });
});
