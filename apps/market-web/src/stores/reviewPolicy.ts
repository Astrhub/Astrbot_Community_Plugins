import { computed, shallowRef } from "vue";
import { defineStore } from "pinia";
import type {
  ReviewOperationsResponse,
  ReviewPolicyDiff,
  ReviewPolicyDocument,
  ReviewPolicyRecord,
} from "@/types/artifacts";
import {
  parseActiveReviewPolicyResponse,
  parseReviewPolicyEnvelope,
  parseReviewPolicyListResponse,
  parseReviewOperationsResponse,
  reviewPolicyDraftPayloadSchema,
} from "@/schemas/reviewPolicy";
import { usePluginStore } from "./plugins";

export class ReviewPolicyApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code: string,
  ) {
    super(message);
    this.name = "ReviewPolicyApiError";
  }
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

const INVALID_RESPONSE_MESSAGE = "策略响应格式异常，请稍后重试";

interface ApiResponse {
  status: number;
  payload: unknown;
}

function invalidResponse(status: number): ReviewPolicyApiError {
  return new ReviewPolicyApiError(INVALID_RESPONSE_MESSAGE, status, "invalid_response");
}

// 响应体经 schema 校验后才交给调用方，校验失败按 invalid_response 报错。
function parseOrThrow<T>(response: ApiResponse, parse: (raw: unknown) => T | null): T {
  const parsed = parse(response.payload);
  if (parsed === null) throw invalidResponse(response.status);
  return parsed;
}

export const useReviewPolicyStore = defineStore("reviewPolicy", () => {
  const policies = shallowRef<ReviewPolicyRecord[]>([]);
  const operations = shallowRef<ReviewOperationsResponse | null>(null);
  const lastDiff = shallowRef<ReviewPolicyDiff | null>(null);
  const loading = shallowRef(false);
  const mutating = shallowRef(false);
  const error = shallowRef("");
  const activePolicy = computed(
    () => policies.value.find((item) => item.status === "active") ?? null,
  );
  let generation = 0;

  function apiBaseUrl(): string {
    return usePluginStore().apiBaseUrl;
  }

  async function request(path: string, init: RequestInit = {}): Promise<ApiResponse> {
    const response = await fetch(`${apiBaseUrl()}${path}`, {
      credentials: "include",
      cache: "no-store",
      ...init,
    });
    const payload: unknown = await response.json().catch(() => ({}));
    if (!response.ok) {
      const body = (payload ?? {}) as Record<string, unknown>;
      const detail = body.detail;
      const detailRecord =
        detail && typeof detail === "object" ? (detail as Record<string, unknown>) : null;
      throw new ReviewPolicyApiError(
        text(detailRecord?.message) || text(body.message) || `请求失败（HTTP ${response.status}）`,
        response.status,
        text(detailRecord?.code) || text(body.code) || "request_failed",
      );
    }
    return { status: response.status, payload };
  }

  async function load(isCoreAdmin: boolean): Promise<void> {
    const requestId = ++generation;
    loading.value = true;
    error.value = "";
    try {
      if (isCoreAdmin) {
        const [policyResult, healthResult] = await Promise.allSettled([
          request("/v1/core-admin/review-policies?limit=100"),
          request("/v1/core-admin/review-tools/health"),
        ]);
        if (policyResult.status === "rejected") throw policyResult.reason;
        if (requestId === generation) {
          policies.value = parseOrThrow(policyResult.value, parseReviewPolicyListResponse).items;
          if (healthResult.status === "rejected") {
            operations.value = null;
            error.value = errorMessage(healthResult.reason);
          } else {
            // 健康响应非法时保留上一次的健康数据，只提示错误。
            const health = parseReviewOperationsResponse(healthResult.value.payload);
            if (health) operations.value = health;
            else error.value = INVALID_RESPONSE_MESSAGE;
          }
        }
      } else {
        const response = await request("/v1/admin/review-policies/active");
        const payload = parseOrThrow(response, parseActiveReviewPolicyResponse);
        if (requestId === generation) {
          policies.value = payload.policy ? [payload.policy] : [];
          operations.value = null;
        }
      }
    } catch (caught) {
      if (requestId === generation) error.value = errorMessage(caught);
      throw caught;
    } finally {
      if (requestId === generation) loading.value = false;
    }
  }

  async function createDraft(input: {
    version: string;
    policy: ReviewPolicyDocument;
    reason: string;
    basePolicyId?: string;
  }): Promise<ReviewPolicyRecord> {
    const body = {
      version: input.version,
      policy: input.policy,
      reason: input.reason,
      base_policy_id: input.basePolicyId || undefined,
      idempotency_key: idempotencyKey("create"),
    };
    // 草稿内容先在前端校验，版本号或策略结构不合法时不发请求。
    if (!reviewPolicyDraftPayloadSchema.safeParse(body).success) {
      const invalid = new ReviewPolicyApiError(
        "策略草稿无效，请检查版本号与策略内容",
        400,
        "invalid_payload",
      );
      error.value = invalid.message;
      throw invalid;
    }
    return mutate("/v1/core-admin/review-policies", body);
  }

  async function validatePolicy(policyId: string, reason: string): Promise<ReviewPolicyRecord> {
    return mutate(`/v1/core-admin/review-policies/${encodeURIComponent(policyId)}/validate`, {
      reason,
      idempotency_key: idempotencyKey("validate"),
    });
  }

  async function transitionPolicy(
    policyId: string,
    action: "activate" | "retire" | "rollback",
    reason: string,
  ): Promise<ReviewPolicyRecord> {
    return mutate(`/v1/core-admin/review-policies/${encodeURIComponent(policyId)}/${action}`, {
      reason,
      idempotency_key: idempotencyKey(action),
    });
  }

  async function mutate(path: string, body: Record<string, unknown>): Promise<ReviewPolicyRecord> {
    mutating.value = true;
    error.value = "";
    try {
      const response = await request(path, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body),
      });
      const payload = parseOrThrow(response, parseReviewPolicyEnvelope);
      lastDiff.value = payload.diff;
      upsert(payload.policy);
      return payload.policy;
    } catch (caught) {
      error.value = errorMessage(caught);
      throw caught;
    } finally {
      mutating.value = false;
    }
  }

  function upsert(policy: ReviewPolicyRecord): void {
    const next = policies.value
      .filter((item) => item.id !== policy.id)
      .map((item) => {
        if (policy.status === "active" && item.status === "active") {
          return { ...item, status: "retired" as const };
        }
        return item;
      });
    policies.value = [policy, ...next].sort((left, right) =>
      right.created_at.localeCompare(left.created_at),
    );
  }

  return {
    policies,
    operations,
    lastDiff,
    loading,
    mutating,
    error,
    activePolicy,
    load,
    createDraft,
    validatePolicy,
    transitionPolicy,
  };
});

function idempotencyKey(action: string): string {
  const id =
    globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `policy-${action}-${id}`;
}

function errorMessage(error: unknown): string {
  return error instanceof Error && error.message ? error.message : "策略请求失败";
}
