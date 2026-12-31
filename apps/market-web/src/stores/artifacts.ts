import { computed, shallowRef, watch } from "vue";
import { defineStore } from "pinia";
import type {
  ArtifactDetail,
  ArtifactGroup,
  ArtifactGroupBoundary,
  ArtifactQueuePage,
  ArtifactQueueStatus,
  ArtifactRiskLevel,
  AuthorRereviewMode,
  ReviewContextResponse,
  AuthorRereviewResult,
  PluginArtifact,
} from "@/types/artifacts";
import { withRetryAfter } from "@/utils/apiConfig";
import { usePluginStore } from "./plugins";
import { useAuthStore } from "./auth";
import {
  artifactEnvelopeSchema,
  parseArtifactDetail,
  parseArtifactEnvelope,
  parseArtifactGroupPage,
  parseArtifactListResponse,
  parseArtifactVersionPage,
  parseAuthorRereviewResult,
  parseRetryReviewPreview,
  parseReviewContextResponse,
  retryPublicationResponseSchema,
  zipDiagnosticsSchema,
  zipPrecheckReportSchema,
  zipSubmissionResultSchema,
  type ZipPrecheckIssue,
  type ZipPrecheckStructure,
} from "@/schemas/artifacts";
import { requireMarketResponse } from "@/schemas/plugin";

const PAGE_SIZE = 20;

type QueueFilters = {
  status: ArtifactQueueStatus;
  risk: ArtifactRiskLevel | "";
};

function errorText(value: unknown): string {
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return "";
}

function recordValue(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

export class ArtifactReceiptError extends Error {
  constructor() {
    super("构件操作结果待确认，请先核对版本列表和审查记录");
    this.name = "ArtifactReceiptError";
  }
}

export class ArtifactApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code: string = "",
    readonly issues: ZipPrecheckIssue[] = [],
    readonly structure?: ZipPrecheckStructure,
  ) {
    super(message);
    this.name = "ArtifactApiError";
  }
}

export function isArtifactAccessError(error: unknown): error is ArtifactApiError {
  return (
    error instanceof ArtifactApiError &&
    (error.status === 401 || error.status === 403 || error.status === 404)
  );
}

export function generateIdempotencyUuid(): string {
  const nativeUuid = globalThis.crypto?.randomUUID?.();
  if (nativeUuid) return nativeUuid;
  const bytes = new Uint8Array(16);
  if (globalThis.crypto?.getRandomValues) {
    globalThis.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  bytes[6] = ((bytes[6] ?? 0) & 0x0f) | 0x40;
  bytes[8] = ((bytes[8] ?? 0) & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

const uploadIdentities = new WeakMap<File, Promise<string>>();

function uploadIdentity(file: File): Promise<string> {
  const cached = uploadIdentities.get(file);
  if (cached) return cached;
  const identity = globalThis.crypto?.subtle
    ? file.arrayBuffer().then(async (bytes) => {
        const digest = await crypto.subtle.digest("SHA-256", bytes);
        return Array.from(new Uint8Array(digest), (byte) =>
          byte.toString(16).padStart(2, "0"),
        ).join("");
      })
    : Promise.resolve(generateIdempotencyUuid());
  uploadIdentities.set(file, identity);
  return identity;
}

function parseOrThrow<T>(payload: unknown, parse: (raw: unknown) => T | null): T {
  const parsed = parse(payload);
  if (parsed === null) throw new Error("构件响应格式异常，请稍后重试");
  return parsed;
}

function parseReceipt<T>(payload: unknown, parse: (raw: unknown) => T | null): T {
  const parsed = parse(payload);
  if (parsed === null) throw new ArtifactReceiptError();
  return parsed;
}

export const useArtifactStore = defineStore("artifacts", () => {
  const items = shallowRef<PluginArtifact[]>([]);
  const groups = shallowRef<ArtifactQueuePage<ArtifactGroup> | null>(null);
  const groupError = shallowRef("");
  const groupVersions = shallowRef<ArtifactQueuePage<PluginArtifact> | null>(null);
  const loadingVersions = shallowRef(false);
  const versionError = shallowRef("");
  let groupQuery = "";
  let versionsRequest = 0;
  const detail = shallowRef<ArtifactDetail | null>(null);
  const reviewContext = shallowRef<ReviewContextResponse | null>(null);
  const contextError = shallowRef("");
  const loadingContext = shallowRef(false);
  let contextTargetId = "";
  let contextInFlight: { promise: Promise<void> } | null = null;
  const actionKeys = new Map<string, string>();
  const authStore = useAuthStore();
  const loadingList = shallowRef(false);
  const loadingDetail = shallowRef(false);
  const submitting = shallowRef(false);
  const deciding = shallowRef(false);
  const selectedArtifact = computed(
    () => reviewContext.value?.artifact ?? detail.value?.artifact ?? null,
  );
  let listRequest = 0;
  let detailTargetId = "";
  let requestSeq = 0;
  let viewDataAppliedSeq = 0;
  let stateEpoch = 0;
  let detailInFlight: { artifactId: string; promise: Promise<ArtifactDetail> } | null = null;

  function apiBaseUrl(): string {
    return usePluginStore().apiBaseUrl;
  }

  async function request(path: string, init: RequestInit = {}): Promise<unknown> {
    const response = await fetch(`${apiBaseUrl()}${path}`, {
      credentials: "include",
      cache: "no-store",
      ...init,
    });
    const payload: unknown = await response.json().catch(() => undefined);
    if (!response.ok) {
      const data = recordValue(payload);
      const detail = recordValue(data.detail);
      const message =
        errorText(detail.error) ||
        errorText(detail.message) ||
        errorText(data.error) ||
        errorText(data.message) ||
        errorText(data.detail);
      const code = errorText(detail.code) || errorText(data.code);
      const diagnostics = zipDiagnosticsSchema.safeParse(data.detail ?? data);
      throw new ArtifactApiError(
        withRetryAfter(response, message || `请求失败（HTTP ${response.status}）`),
        response.status,
        code,
        diagnostics.data?.issues,
        diagnostics.data?.structure,
      );
    }
    return payload;
  }

  async function loadMine(): Promise<PluginArtifact[]> {
    if (groupQuery) resetQueue();
    const requestId = ++listRequest;
    loadingList.value = true;
    try {
      const response = await request("/v1/me/artifacts");
      const result = parseOrThrow(response, parseArtifactListResponse).items;
      if (requestId === listRequest) items.value = result;
      return result;
    } catch (error) {
      if (requestId === listRequest && isArtifactAccessError(error)) items.value = [];
      throw error;
    } finally {
      if (requestId === listRequest) loadingList.value = false;
    }
  }

  function closeGroup(): void {
    versionsRequest++;
    groupVersions.value = null;
    versionError.value = "";
    loadingVersions.value = false;
  }

  function resetQueue(): void {
    items.value = [];
    listRequest++;
    groupQuery = "";
    groups.value = null;
    groupError.value = "";
    loadingList.value = false;
    closeGroup();
  }

  async function loadGroupVersions(
    pluginId: string,
    page = 1,
  ): Promise<ArtifactQueuePage<PluginArtifact> | null> {
    if (!groups.value?.items.some((group) => group.plugin_id === pluginId)) return null;
    const id = ++versionsRequest;
    groupVersions.value = null;
    versionError.value = "";
    loadingVersions.value = true;
    const query = new URLSearchParams(groupQuery);
    query.delete("after");
    query.delete("before");
    query.set("offset", String((page - 1) * PAGE_SIZE));
    try {
      const response = await request(
        `/v1/admin/artifact-groups/${encodeURIComponent(pluginId)}/versions?${query}`,
      );
      const result = parseOrThrow(response, parseArtifactVersionPage);
      if (id !== versionsRequest) return null;
      groupVersions.value = result;
      return result;
    } catch (error) {
      if (id === versionsRequest)
        versionError.value = error instanceof Error ? error.message : "版本列表加载失败";
      return null;
    } finally {
      if (id === versionsRequest) loadingVersions.value = false;
    }
  }

  function loadGroups(filters: QueueFilters, page: number, boundary: ArtifactGroupBoundary = {}) {
    const offset = (page - 1) * PAGE_SIZE;
    return readGroupPage(filters, { ...boundary, limit: PAGE_SIZE, offset }, true);
  }

  async function legacyGroupAnchor(filters: QueueFilters, page: number): Promise<string | null> {
    const offset = (page - 1) * PAGE_SIZE - 1;
    const previous = await readGroupPage(filters, { limit: 1, offset }, false);
    if (!previous) return null;
    return previous.items[0]?.first_artifact_id ?? "";
  }

  async function readGroupPage(
    filters: QueueFilters,
    { after, before, limit, offset }: ArtifactGroupBoundary & { limit: number; offset: number },
    display: boolean,
  ): Promise<ArtifactQueuePage<ArtifactGroup> | null> {
    const query = new URLSearchParams({
      status: filters.status,
      limit: String(limit),
    });
    if (filters.risk) query.set("risk_level", filters.risk);
    if (after) query.set("after", after);
    else if (before) query.set("before", before);
    else query.set("offset", String(offset));
    if (query.toString() !== groupQuery) resetQueue();
    groupQuery = query.toString();
    const id = ++listRequest;
    groupError.value = "";
    loadingList.value = true;
    try {
      const response = await request(`/v1/admin/artifact-groups?${query}`);
      const result = parseOrThrow(response, parseArtifactGroupPage);
      if (id !== listRequest) return null;
      if (display) groups.value = result;
      return result;
    } catch (error) {
      if (id === listRequest) {
        groupError.value = error instanceof Error ? error.message : "插件队列加载失败";
        groups.value = null;
        closeGroup();
      }
      return null;
    } finally {
      if (id === listRequest) loadingList.value = false;
    }
  }

  function applyArtifactToLists(artifact: PluginArtifact): void {
    if (items.value.some((item) => item.id === artifact.id)) {
      items.value = items.value.map((item) => (item.id === artifact.id ? artifact : item));
    }
    if (groupVersions.value?.items.some((item) => item.id === artifact.id)) {
      groupVersions.value = {
        ...groupVersions.value,
        items: groupVersions.value.items.map((item) => (item.id === artifact.id ? artifact : item)),
      };
    }
  }

  function applyDetailPayload(payload: ArtifactDetail, seq: number): void {
    const currentDetail = detail.value?.artifact.id === payload.artifact.id ? detail.value : null;
    if (seq < viewDataAppliedSeq && currentDetail) return;
    detail.value = payload;
    if (seq < viewDataAppliedSeq) return;
    reviewContext.value =
      reviewContext.value?.artifact.id === payload.artifact.id
        ? {
            ...reviewContext.value,
            artifact: payload.artifact,
            decisions: payload.decisions,
          }
        : { artifact: payload.artifact, decisions: payload.decisions };
    contextError.value = "";
    applyArtifactToLists(payload.artifact);
    viewDataAppliedSeq = seq;
  }

  function applyContextPayload(payload: ReviewContextResponse, seq: number): void {
    reviewContext.value = payload;
    if (detail.value?.artifact.id === payload.artifact.id) {
      detail.value = {
        ...detail.value,
        artifact: payload.artifact,
        decisions: payload.decisions,
      };
    }
    applyArtifactToLists(payload.artifact);
    viewDataAppliedSeq = seq;
  }

  function clearDetailContextState(): void {
    detailTargetId = "";
    detailInFlight = null;
    contextTargetId = "";
    contextInFlight = null;
    detail.value = null;
    reviewContext.value = null;
    contextError.value = "";
    loadingContext.value = false;
    loadingDetail.value = false;
  }

  function handleAccessError(artifactId: string): void {
    stateEpoch += 1;
    clearDetailContextState();
    items.value = items.value.filter((item) => item.id !== artifactId);
    if (groupVersions.value) {
      groupVersions.value = {
        ...groupVersions.value,
        items: groupVersions.value.items.filter((item) => item.id !== artifactId),
      };
    }
  }

  function loadDetail(
    artifactId: string,
    options: { silent?: boolean; fresh?: boolean } = {},
  ): Promise<ArtifactDetail> {
    const silent = options.silent === true;
    if (detailTargetId !== artifactId) {
      detailTargetId = artifactId;
      detailInFlight = null;
      if (detail.value?.artifact.id !== artifactId) detail.value = null;
      if (contextTargetId !== artifactId) {
        contextTargetId = "";
        contextInFlight = null;
        reviewContext.value = null;
        contextError.value = "";
        loadingContext.value = false;
      }
    } else if (options.fresh) {
      detailInFlight = null;
    }
    if (detailInFlight?.artifactId === artifactId) {
      if (!silent) loadingDetail.value = true;
      return detailInFlight.promise;
    }
    loadingDetail.value = !silent;
    const seq = ++requestSeq;

    let entry!: { artifactId: string; promise: Promise<ArtifactDetail> };
    const promise = (async () => {
      try {
        const response = await request("/v1/artifacts/" + encodeURIComponent(artifactId));
        const payload = parseOrThrow(response, parseArtifactDetail);
        if (detailInFlight === entry && detailTargetId === artifactId) {
          applyDetailPayload(payload, seq);
        }
        return payload;
      } catch (error) {
        if (
          detailInFlight === entry &&
          detailTargetId === artifactId &&
          isArtifactAccessError(error)
        ) {
          handleAccessError(artifactId);
        }
        throw error;
      } finally {
        if (detailInFlight === entry) {
          detailInFlight = null;
          if (detailTargetId === artifactId) loadingDetail.value = false;
        }
      }
    })();
    entry = { artifactId, promise };
    detailInFlight = entry;
    return promise;
  }

  function loadContext(artifactId: string, options: { fresh?: boolean } = {}): Promise<void> {
    if (!options.fresh && contextInFlight && contextTargetId === artifactId) {
      return contextInFlight.promise;
    }
    contextTargetId = artifactId;
    const seq = ++requestSeq;
    if (reviewContext.value?.artifact.id !== artifactId) reviewContext.value = null;
    contextError.value = "";
    loadingContext.value = true;

    let entry!: { promise: Promise<void> };
    const promise = (async () => {
      try {
        const response = await request(
          `/v1/artifacts/${encodeURIComponent(artifactId)}/review-context`,
        );
        const payload = parseOrThrow(response, parseReviewContextResponse);
        if (
          contextInFlight === entry &&
          contextTargetId === artifactId &&
          seq >= viewDataAppliedSeq
        ) {
          applyContextPayload(payload, seq);
        }
      } catch (error) {
        if (contextInFlight === entry && contextTargetId === artifactId) {
          if (isArtifactAccessError(error)) handleAccessError(artifactId);
          else contextError.value = error instanceof Error ? error.message : "版本信息加载失败";
        }
        throw error;
      } finally {
        if (contextInFlight === entry) {
          contextInFlight = null;
          loadingContext.value = false;
        }
      }
    })();
    entry = { promise };
    contextInFlight = entry;
    return promise;
  }

  async function authorRereview(
    artifactId: string,
    options: {
      mode?: Extract<AuthorRereviewMode, "git_refresh" | "reuse_existing">;
      idempotencyKey?: string;
    } = {},
  ): Promise<AuthorRereviewResult> {
    const mode = options.mode;
    const key = `author-rereview:${artifactId}:${mode || "default"}`;
    const idempotencyKey =
      options.idempotencyKey || actionKeys.get(key) || generateIdempotencyUuid();
    if (!options.idempotencyKey) actionKeys.set(key, idempotencyKey);
    const body: { idempotency_key: string; mode?: "git_refresh" | "reuse_existing" } = {
      idempotency_key: idempotencyKey,
    };
    if (mode) body.mode = mode;
    try {
      const response = await request(
        `/v1/artifacts/${encodeURIComponent(artifactId)}/author-rereview`,
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(body),
        },
      );
      const result = parseReceipt(response, parseAuthorRereviewResult);
      if (!options.idempotencyKey && actionKeys.get(key) === idempotencyKey) {
        actionKeys.delete(key);
      }
      return result;
    } catch (error) {
      if (
        !options.idempotencyKey &&
        !(error instanceof TypeError || error instanceof ArtifactReceiptError) &&
        actionKeys.get(key) === idempotencyKey
      ) {
        actionKeys.delete(key);
      }
      throw error;
    }
  }

  async function authorUploadRereview(
    pluginId: string,
    targetArtifactId: string,
    file: File,
    idempotencyKey?: string,
  ): Promise<AuthorRereviewResult> {
    const key = `author-upload-rereview:${pluginId}:${targetArtifactId}:${await uploadIdentity(file)}`;
    const resolvedKey = idempotencyKey || actionKeys.get(key) || generateIdempotencyUuid();
    if (!idempotencyKey) actionKeys.set(key, resolvedKey);
    try {
      const body = new FormData();
      body.set("file", file);
      body.set("mode", "upload_new");
      body.set("target_artifact_id", targetArtifactId);
      body.set("idempotency_key", resolvedKey);
      const response = await request(
        `/v1/plugins/${encodeURIComponent(pluginId)}/artifacts/upload`,
        { method: "POST", body },
      );
      const result = parseReceipt(response, parseAuthorRereviewResult);
      if (!idempotencyKey && actionKeys.get(key) === resolvedKey) actionKeys.delete(key);
      return result;
    } catch (error) {
      if (
        !idempotencyKey &&
        !(error instanceof TypeError || error instanceof ArtifactReceiptError) &&
        actionKeys.get(key) === resolvedKey
      ) {
        actionKeys.delete(key);
      }
      throw error;
    }
  }

  async function migrateArtifactPolicy(
    artifactId: string,
    payload: { targetPolicyId: string; reason: string; idempotencyKey?: string },
  ): Promise<PluginArtifact> {
    const key = `migrate-policy:${artifactId}:${payload.targetPolicyId}:${payload.reason}`;
    const idempotencyKey =
      payload.idempotencyKey ||
      actionKeys.get(key) ||
      `policy-migrate-${generateIdempotencyUuid()}`;
    if (!payload.idempotencyKey) actionKeys.set(key, idempotencyKey);
    deciding.value = true;
    try {
      const response = await request(
        `/v1/core-admin/artifacts/${encodeURIComponent(artifactId)}/migrate-policy`,
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            target_policy_id: payload.targetPolicyId,
            reason: payload.reason,
            idempotency_key: idempotencyKey,
          }),
        },
      );
      const updated = parseReceipt(response, parseArtifactEnvelope);
      if (!payload.idempotencyKey && actionKeys.get(key) === idempotencyKey) {
        actionKeys.delete(key);
      }
      return updated;
    } catch (error) {
      if (
        !payload.idempotencyKey &&
        !(error instanceof TypeError || error instanceof ArtifactReceiptError) &&
        actionKeys.get(key) === idempotencyKey
      ) {
        actionKeys.delete(key);
      }
      throw error;
    } finally {
      deciding.value = false;
    }
  }

  async function reviewAction(
    artifact: PluginArtifact,
    action: "comment" | "manual_approve" | "retry_review",
    reason: string,
  ): Promise<PluginArtifact> {
    const key = JSON.stringify([artifact.id, artifact.archive_sha256, action, reason]);
    if (!actionKeys.has(key)) actionKeys.set(key, generateIdempotencyUuid());
    deciding.value = true;
    try {
      if (action === "retry_review") {
        const previewResponse = await request(
          `/v1/admin/artifacts/${encodeURIComponent(artifact.id)}/retry-review-preview`,
        );
        const preview = parseOrThrow(previewResponse, parseRetryReviewPreview);
        if (preview.running) throw new Error("仍有任务运行，请等待结束后重跑；人工放行不受此限制");
        if (preview.archive_sha256 !== artifact.archive_sha256)
          throw new Error("提交包已变化，请刷新");
      }
      const response = await request(
        `/v1/admin/artifacts/${encodeURIComponent(artifact.id)}/review-action`,
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            action,
            reason,
            confirmed: action !== "comment",
            archive_sha256: artifact.archive_sha256,
            idempotency_key: actionKeys.get(key),
          }),
        },
      );
      return parseReceipt(response, parseArtifactEnvelope);
    } finally {
      deciding.value = false;
    }
  }

  async function precheckZipPackage(file: File, pluginId?: string) {
    const body = new FormData();
    body.set("file", file);
    if (pluginId) body.set("plugin_id", pluginId);
    const result = await request("/v1/plugins/zip/precheck", { method: "POST", body });
    return requireMarketResponse(zipPrecheckReportSchema, result, "ZIP 预检响应异常");
  }

  async function submitZipPlugin(options: {
    file: File;
    category?: string;
    idempotencyKey: string;
  }) {
    if (
      !options.idempotencyKey ||
      options.idempotencyKey.length > 128 ||
      Array.from(options.idempotencyKey).some((character) => {
        const code = character.charCodeAt(0);
        return code < 32 || code === 127;
      })
    ) {
      throw new Error("idempotency_key 必须不超过 128 个字符且不能包含控制字符");
    }
    const body = new FormData();
    body.set("file", options.file);
    if (options.category) body.set("category", options.category);
    body.set("idempotency_key", options.idempotencyKey);
    submitting.value = true;
    try {
      const result = await request("/v1/plugins/zip/submissions", { method: "POST", body });
      return requireMarketResponse(zipSubmissionResultSchema, result, new ArtifactReceiptError());
    } finally {
      submitting.value = false;
    }
  }

  async function submitUpload(
    pluginId: string,
    file: File,
    supersedesArtifactId = "",
  ): Promise<PluginArtifact> {
    submitting.value = true;
    try {
      const body = new FormData();
      body.set("file", file);
      if (supersedesArtifactId) body.set("supersedes_artifact_id", supersedesArtifactId);
      const response = await request(
        `/v1/plugins/${encodeURIComponent(pluginId)}/artifacts/upload`,
        { method: "POST", body },
      );
      return parseReceipt(response, parseArtifactEnvelope);
    } finally {
      submitting.value = false;
    }
  }

  async function submitGithub(
    pluginId: string,
    sourceRef = "",
    supersedesArtifactId = "",
  ): Promise<PluginArtifact> {
    submitting.value = true;
    try {
      const response = await request(
        `/v1/plugins/${encodeURIComponent(pluginId)}/artifacts/github`,
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            source_ref: sourceRef,
            ...(supersedesArtifactId ? { supersedes_artifact_id: supersedesArtifactId } : {}),
          }),
        },
      );
      return parseReceipt(response, parseArtifactEnvelope);
    } finally {
      submitting.value = false;
    }
  }

  async function approve(artifactId: string, reason: string): Promise<PluginArtifact> {
    return decide(artifactId, "approve", reason);
  }

  async function reject(artifactId: string, reason: string): Promise<PluginArtifact> {
    return decide(artifactId, "reject", reason);
  }

  async function requestChanges(artifactId: string, reason: string): Promise<PluginArtifact> {
    return decide(artifactId, "request-changes", reason);
  }

  async function decide(
    artifactId: string,
    action: "approve" | "reject" | "request-changes",
    reason: string,
  ): Promise<PluginArtifact> {
    deciding.value = true;
    const stateAtStart = stateEpoch;
    try {
      const response = await request(
        `/v1/admin/artifacts/${encodeURIComponent(artifactId)}/${action}`,
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ reason }),
        },
      );
      const result = parseReceipt(response, parseArtifactEnvelope);
      if (stateAtStart === stateEpoch && (!detailTargetId || detailTargetId === artifactId)) {
        await loadDetail(artifactId, { fresh: true });
      }
      return result;
    } finally {
      deciding.value = false;
    }
  }

  async function retryPublish(artifactId: string): Promise<void> {
    deciding.value = true;
    const stateAtStart = stateEpoch;
    try {
      const path = `/v1/admin/artifacts/${encodeURIComponent(artifactId)}/retry-publish`;
      const response = await request(path, { method: "POST" });
      requireMarketResponse(
        retryPublicationResponseSchema.refine(({ artifact }) => artifact.id === artifactId, {
          path: ["artifact", "id"],
        }),
        response,
        new ArtifactReceiptError(),
      );
      if (stateAtStart === stateEpoch && (!detailTargetId || detailTargetId === artifactId)) {
        await loadDetail(artifactId, { fresh: true });
      }
    } finally {
      deciding.value = false;
    }
  }

  async function revokeRelease(
    artifactId: string,
    target: "current" | "historical",
    reason: string,
  ): Promise<void> {
    deciding.value = true;
    try {
      const path = `/v1/admin/artifacts/${encodeURIComponent(artifactId)}/revoke`;
      const response = await request(path, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ reason, target }),
      });
      requireMarketResponse(
        artifactEnvelopeSchema.refine(({ artifact }) => artifact.id === artifactId, {
          path: ["artifact", "id"],
        }),
        response,
        new ArtifactReceiptError(),
      );
    } finally {
      deciding.value = false;
    }
  }

  function clearDetail(): void {
    stateEpoch += 1;
    clearDetailContextState();
  }

  watch(
    [() => authStore.currentUser?.id, () => authStore.authEpoch],
    () => {
      actionKeys.clear();
      resetQueue();
      clearDetail();
    },
    { flush: "sync" },
  );

  return {
    items,
    detail,
    reviewContext,
    contextError,
    loadingContext,
    loadContext,
    reviewAction,
    authorRereview,
    authorUploadRereview,
    migrateArtifactPolicy,
    loadingList,
    loadingDetail,
    submitting,
    deciding,
    selectedArtifact,
    loadMine,
    groups,
    groupError,
    groupVersions,
    loadingVersions,
    versionError,
    loadGroups,
    legacyGroupAnchor,
    loadGroupVersions,
    closeGroup,
    resetQueue,
    loadDetail,
    precheckZipPackage,
    submitZipPlugin,
    submitUpload,
    submitGithub,
    approve,
    reject,
    requestChanges,
    retryPublish,
    revokeRelease,
    clearDetail,
  };
});
