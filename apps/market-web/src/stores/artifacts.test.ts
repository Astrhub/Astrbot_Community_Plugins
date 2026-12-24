// @vitest-environment jsdom

import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { ArtifactReceiptError, useArtifactStore } from "./artifacts";
import { useAuthStore } from "./auth";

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

function detail(overrides: Record<string, unknown> = {}) {
  return { artifact: artifact(overrides), runs: [], findings: [], decisions: [] };
}
function queuePage(items: unknown[], offset = 0) {
  return Response.json({ items, limit: 20, offset, has_more: false });
}

describe("useArtifactStore", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("clears the previous artifact while loading a different selection, including on failure", async () => {
    let rejectLoad: (error: Error) => void = () => {};
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json(detail({ id: "artifact-a" })))
      .mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            rejectLoad = reject;
          }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();
    await store.loadDetail("artifact-a");
    const next = store.loadDetail("artifact-b");
    expect(store.loadingDetail).toBe(true);
    expect(store.detail).toBeNull();
    rejectLoad(new Error("network failed"));
    await expect(next).rejects.toThrow("network failed");
    expect(store.detail).toBeNull();
    expect(store.loadingDetail).toBe(false);
  });

  it("checks publish and revoke receipts before reporting success", async () => {
    const retry = { artifact: artifact({ publication_status: "publishing" }), job_id: "job-1" };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json(retry))
      .mockResolvedValueOnce(Response.json(detail()))
      .mockResolvedValueOnce(Response.json({ artifact: retry.artifact }))
      .mockResolvedValueOnce(Response.json({ artifact: artifact({ id: "artifact-2" }) }))
      .mockResolvedValueOnce(
        Response.json({ artifact: artifact({ publication_status: "revoking" }) }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    await expect(store.retryPublish("artifact-1")).resolves.toBeUndefined();
    expect(store.detail?.artifact.id).toBe("artifact-1");
    await expect(store.retryPublish("artifact-1")).rejects.toBeInstanceOf(ArtifactReceiptError);
    await expect(store.revokeRelease("artifact-1", "historical", "reason")).rejects.toBeInstanceOf(
      ArtifactReceiptError,
    );
    await expect(store.revokeRelease("artifact-1", "current", "reason")).resolves.toBeUndefined();
    expect(fetchMock).toHaveBeenCalledTimes(5);
  });

  it("loads the current author's artifact list and clears loading state", async () => {
    const fetchMock = vi.fn(
      async (_input: RequestInfo | URL, _init?: RequestInit) =>
        new Response(
          JSON.stringify({
            items: [
              {
                id: "artifact-1",
                plugin_id: "astrbot_plugin_demo",
                version: "v1.0.0",
                normalized_version: "1.0.0",
                source_type: "github",
                archive_sha256: "a".repeat(64),
                size_bytes: 128,
                review_status: "pending_review",
                publication_status: "unpublished",
                risk_level: "none",
                created_at: "2026-07-10T00:00:00Z",
                updated_at: "2026-07-10T00:00:00Z",
              },
            ],
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
    );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    const items = await store.loadMine();

    expect(items).toHaveLength(1);
    expect(store.items[0]?.review_status).toBe("pending_review");
    expect(store.loadingList).toBe(false);
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/v1/me/artifacts"),
      expect.objectContaining({ credentials: "include" }),
    );
  });

  it("builds isolated ZIP and GitHub submission requests", async () => {
    const artifact = {
      id: "artifact-2",
      plugin_id: "plugin/id",
      version: "v1.0.0",
      normalized_version: "1.0.0",
      source_type: "upload",
      archive_sha256: "b".repeat(64),
      size_bytes: 128,
      review_status: "quarantined",
      publication_status: "unpublished",
      risk_level: "none",
      created_at: "2026-07-10T00:00:00Z",
      updated_at: "2026-07-10T00:00:00Z",
    };
    const fetchMock = vi.fn(
      async (_input: RequestInfo | URL, _init?: RequestInit) =>
        new Response(JSON.stringify({ artifact }), {
          status: 202,
          headers: { "content-type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();
    const archive = new File(["zip"], "plugin.zip", { type: "application/zip" });

    await store.submitUpload("plugin/id", archive, "artifact-old");
    await store.submitGithub("plugin/id", "release-v1", "artifact-old");

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      expect.stringContaining("/v1/plugins/plugin%2Fid/artifacts/upload"),
      expect.objectContaining({ method: "POST" }),
    );
    const uploadInit = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect(uploadInit.method).toBe("POST");
    expect(uploadInit.body).toBeInstanceOf(FormData);
    expect((uploadInit.body as FormData).get("file")).toBe(archive);
    expect((uploadInit.body as FormData).get("supersedes_artifact_id")).toBe("artifact-old");
    const githubInit = fetchMock.mock.calls[1]?.[1] as RequestInit;
    expect(githubInit.body).toBe(
      JSON.stringify({ source_ref: "release-v1", supersedes_artifact_id: "artifact-old" }),
    );
    expect(store.submitting).toBe(false);
  });

  it("surfaces structured API errors and clears loading state", async () => {
    const fetchMock = vi.fn(
      async (_input: RequestInfo | URL, _init?: RequestInit) =>
        new Response(JSON.stringify({ detail: { error: "仓库版本已变化" } }), {
          status: 409,
          headers: { "content-type": "application/json" },
        }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    await expect(store.loadMine()).rejects.toThrow("仓库版本已变化");

    expect(store.loadingList).toBe(false);
  });

  it("sends the request-changes command and refreshes typed detail", async () => {
    const artifact = {
      id: "artifact-changes",
      plugin_id: "astrbot_plugin_demo",
      version: "v1.0.0",
      normalized_version: "1.0.0",
      source_type: "upload",
      archive_sha256: "c".repeat(64),
      size_bytes: 128,
      review_status: "changes_requested",
      publication_status: "unpublished",
      risk_level: "medium",
      created_at: "2026-07-10T00:00:00Z",
      updated_at: "2026-07-10T00:00:00Z",
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ artifact }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ artifact, runs: [], findings: [], decisions: [] }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    await store.requestChanges("artifact-changes", "请固定依赖版本");

    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      expect.stringContaining("/v1/admin/artifacts/artifact-changes/request-changes"),
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ reason: "请固定依赖版本" }),
      }),
    );
    expect(store.detail?.artifact.review_status).toBe("changes_requested");
    expect(store.deciding).toBe(false);
  });

  it("does not let a completed decision refresh overwrite a newly selected artifact", async () => {
    const artifactA = {
      id: "artifact/A",
      plugin_id: "astrbot_plugin_demo",
      version: "v1.0.0",
      normalized_version: "1.0.0",
      source_type: "upload",
      archive_sha256: "a".repeat(64),
      size_bytes: 128,
      review_status: "pending_review",
      publication_status: "unpublished",
      risk_level: "high",
      created_at: "2026-07-10T00:00:00Z",
      updated_at: "2026-07-10T00:00:00Z",
    };
    const artifactB = {
      ...artifactA,
      id: "artifact/B",
      version: "v2.0.0",
      normalized_version: "2.0.0",
      risk_level: "low",
    };
    let resolveDecision: ((response: Response) => void) | undefined;
    const decision = new Promise<Response>((resolve) => {
      resolveDecision = resolve;
    });
    const requestedUrls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      requestedUrls.push(url);
      if (init?.method === "POST") return decision;
      const artifact = url.endsWith("artifact%2FB") ? artifactB : artifactA;
      return new Response(JSON.stringify({ artifact, runs: [], findings: [], decisions: [] }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    await store.loadDetail("artifact/A");
    const pendingDecision = store.reject("artifact/A", "存在严重风险");
    await store.loadDetail("artifact/B");
    resolveDecision?.(
      new Response(JSON.stringify({ artifact: { ...artifactA, review_status: "rejected" } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      }),
    );
    await pendingDecision;

    expect(store.detail?.artifact.id).toBe("artifact/B");
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(requestedUrls[0]).toContain("artifact%2FA");
    expect(requestedUrls[1]).toContain("artifact%2FA/reject");
  });

  it("keeps the latest group page and sends explicit status and risk filters", async () => {
    const older = Promise.withResolvers<Response>();
    const latest = {
      plugin_id: "astrbot_plugin_current",
      plugin_name: "",
      plugin_repo: "",
      version_count: 1,
      first_artifact_id: "current-v1",
    };
    const fetchMock = vi
      .fn()
      .mockReturnValueOnce(older.promise)
      .mockResolvedValueOnce(
        Response.json({ items: [latest], limit: 20, offset: 20, has_more: true }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();
    const stale = store.loadGroups({ status: "pending_review", risk: "" }, 1);
    await store.loadGroups({ status: "exceptions", risk: "high" }, 2);
    older.resolve(Response.json({ items: [], limit: 20, offset: 0, has_more: false }));
    expect(await stale).toBeNull();
    expect(store.groups?.items).toEqual([latest]);
    expect(store.groups?.has_more).toBe(true);
    const url = new URL(fetchMock.mock.calls[1]![0], "https://market.example");
    expect(url.pathname).toBe("/v1/admin/artifact-groups");
    expect(Object.fromEntries(url.searchParams)).toEqual({
      status: "exceptions",
      risk_level: "high",
      limit: "20",
      offset: "20",
    });
    expect(store.loadingList).toBe(false);
  });

  it("loads one group's versions on demand and ignores responses after switching or collapsing", async () => {
    const group = (pluginId: string, repo: string) => ({
      plugin_id: pluginId,
      plugin_name: "同名插件",
      plugin_repo: repo,
      version_count: 21,
      first_artifact_id: `${repo}-v1`,
    });
    const firstGroup = group("astrbot_plugin_one", "one/plugin");
    const secondGroup = group("astrbot_plugin_two", "two/plugin");
    const staleGroup = Promise.withResolvers<Response>();
    const stalePage = Promise.withResolvers<Response>();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(queuePage([firstGroup, secondGroup]))
      .mockReturnValueOnce(staleGroup.promise)
      .mockResolvedValueOnce(queuePage([artifact({ id: "new" })], 20))
      .mockReturnValueOnce(stalePage.promise);
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();
    await store.loadGroups({ status: "all", risk: "high" }, 1);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const first = store.loadGroupVersions(firstGroup.plugin_id);
    await store.loadGroupVersions(secondGroup.plugin_id, 2);
    staleGroup.resolve(queuePage([artifact({ id: "old" })]));
    await first;
    expect(store.groupVersions?.offset).toBe(20);
    expect(store.groupVersions?.items).toEqual([artifact({ id: "new" })]);
    const url = new URL(fetchMock.mock.calls[2]![0], "https://market.example");
    expect(url.pathname).toBe("/v1/admin/artifact-groups/astrbot_plugin_two/versions");
    expect(Object.fromEntries(url.searchParams)).toEqual({
      status: "all",
      risk_level: "high",
      limit: "20",
      offset: "20",
    });
    const late = store.loadGroupVersions(secondGroup.plugin_id);
    store.closeGroup();
    stalePage.reject(new Error("late error"));
    await late;
    expect(store.groupVersions).toBeNull();
    expect(store.versionError).toBe("");
    expect(store.loadingVersions).toBe(false);
  });

  it("encodes an invalid raw plugin ID containing a slash as one path segment", async () => {
    const rawPluginId = "two/plugin";
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        queuePage([
          {
            plugin_id: rawPluginId,
            plugin_name: "",
            plugin_repo: "",
            version_count: 1,
            first_artifact_id: "v1",
          },
        ]),
      )
      .mockResolvedValueOnce(queuePage([]));
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();
    await store.loadGroups({ status: "all", risk: "" }, 1);
    await store.loadGroupVersions(rawPluginId);

    const url = new URL(fetchMock.mock.calls[1]![0], "https://market.example");
    expect(url.pathname).toBe("/v1/admin/artifact-groups/two%2Fplugin/versions");
  });

  it("reuses the author rereview key after damaged receipts and network errors only", async () => {
    const result = {
      outcome: "rescanned",
      artifact_id: "artifact-1",
      previous_artifact_id: "artifact-1",
      previous_normalized_version: "1.0.0",
      normalized_version: "1.0.0",
      source_commit_sha: "a".repeat(40),
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json({}, { status: 202 }))
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(Response.json(result))
      .mockResolvedValueOnce(Response.json({ detail: "不能重审" }, { status: 409 }))
      .mockResolvedValueOnce(Response.json(result));
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();
    const rereview = () => store.authorRereview("artifact-1");

    await expect(rereview()).rejects.toBeInstanceOf(ArtifactReceiptError);
    await expect(rereview()).rejects.toBeInstanceOf(TypeError);
    await expect(rereview()).resolves.toEqual(result);
    await expect(rereview()).rejects.toThrow("不能重审");
    await expect(rereview()).resolves.toEqual(result);

    const keys = fetchMock.mock.calls.map(([, init]) => JSON.parse(init.body).idempotency_key);
    expect(keys[0]).toEqual(expect.any(String));
    expect(keys.slice(0, 3)).toEqual([keys[0], keys[0], keys[0]]);
    expect(new Set(keys).size).toBe(3);
  });

  it("rejects a damaged retry preview before retrying and keeps loaded state on damaged responses", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json({ items: [artifact()] }))
      .mockResolvedValueOnce(Response.json({ archive_sha256: "a".repeat(64) }))
      .mockResolvedValueOnce(Response.json({ items: [{ id: "broken" }] }))
      .mockResolvedValueOnce(Response.json(detail()))
      .mockResolvedValueOnce(Response.json({ artifact: { id: "artifact-1" }, runs: [] }))
      .mockResolvedValueOnce(Response.json({ artifact: artifact(), decisions: [] }))
      .mockResolvedValueOnce(Response.json({ artifact: artifact(), decisions: "none" }))
      .mockResolvedValueOnce(Response.json({ artifact: { id: "artifact-1" } }));
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    await store.loadMine();
    await expect(store.reviewAction(store.items[0]!, "retry_review", "重跑原因")).rejects.toThrow(
      "构件响应格式异常",
    );
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await expect(store.loadMine()).rejects.toThrow("构件响应格式异常");
    expect(store.items.map((item) => item.id)).toEqual(["artifact-1"]);

    const loadedDetail = await store.loadDetail("artifact-1");
    await expect(store.loadDetail("artifact-1")).rejects.toThrow("构件响应格式异常");
    expect(store.detail).toBe(loadedDetail);

    await store.loadContext("artifact-1");
    const context = store.reviewContext;
    await expect(store.loadContext("artifact-1")).rejects.toThrow("构件响应格式异常");
    expect(store.reviewContext).toBe(context);
    expect(store.contextError).toBe("构件响应格式异常，请稍后重试");

    await expect(store.reviewAction(store.items[0]!, "comment", "审查备注")).rejects.toBeInstanceOf(
      ArtifactReceiptError,
    );
    expect(store.reviewContext).toBe(context);
    expect(fetchMock).toHaveBeenCalledTimes(8);
  });

  it("retries the same ZIP but never shares a key with changed equal-sized content", async () => {
    const store = useArtifactStore();
    const keys: FormDataEntryValue[] = [];
    vi.stubGlobal("fetch", async (_url: string, init: RequestInit) => {
      keys.push((init.body as FormData).get("idempotency_key")!);
      throw new TypeError("offline");
    });
    const original = new File(["abc"], "a.zip", { lastModified: 1 });
    const changed = new File(["def"], "a.zip", { lastModified: 1 });
    for (const file of [original, original, changed]) {
      await expect(store.authorUploadRereview("p", "a", file)).rejects.toThrow("offline");
    }
    expect(keys[0]).toBe(keys[1]);
    expect(keys[2]).not.toBe(keys[1]);
  });

  it("supports explicit git_refresh, reuse_existing, upload_new rereview modes, and policy migration", async () => {
    const rereviewResult = (
      mode: "git_refresh" | "reuse_existing" | "upload_new",
      id = "artifact-2",
    ) => ({
      outcome: "new_candidate",
      mode,
      artifact_id: id,
      previous_artifact_id: "artifact-1",
      previous_normalized_version: "1.0.0",
      normalized_version: "1.0.1",
      source_commit_sha: "",
      artifact: artifact({ id, source_type: "upload" }),
    });
    const migratedArtifact = artifact({ id: "artifact-1", policy_version_id: "policy-active-2" });
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json(rereviewResult("reuse_existing"), { status: 202 }))
      .mockResolvedValueOnce(
        Response.json(rereviewResult("upload_new", "artifact-3"), { status: 202 }),
      )
      .mockResolvedValueOnce(Response.json({ artifact: migratedArtifact }))
      .mockResolvedValueOnce(
        Response.json(detail({ id: "artifact-1", policy_version_id: "policy-active-2" })),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    const reused = await store.authorRereview("artifact-1", { mode: "reuse_existing" });
    expect(reused.mode).toBe("reuse_existing");
    const reuseBody = JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body));
    expect(reuseBody.mode).toBe("reuse_existing");
    expect(reuseBody.idempotency_key).toEqual(expect.any(String));

    const zipFile = new File(["zip"], "next.zip", { type: "application/zip" });
    const uploaded = await store.authorUploadRereview("astrbot_plugin_demo", "artifact-1", zipFile);
    expect(uploaded.artifact_id).toBe("artifact-3");
    expect(fetchMock.mock.calls[1]?.[0]).toContain(
      "/v1/plugins/astrbot_plugin_demo/artifacts/upload",
    );
    const uploadForm = fetchMock.mock.calls[1]?.[1]?.body as FormData;
    expect(uploadForm.get("file")).toBe(zipFile);
    expect(uploadForm.get("mode")).toBe("upload_new");
    expect(uploadForm.get("target_artifact_id")).toBe("artifact-1");
    expect(uploadForm.get("idempotency_key")).toEqual(expect.any(String));

    const migrated = await store.migrateArtifactPolicy("artifact-1", {
      targetPolicyId: "policy-active-2",
      reason: "迁移至现行外部审查策略",
    });
    expect(migrated.policy_version_id).toBe("policy-active-2");
    expect(fetchMock.mock.calls[2]?.[0]).toContain(
      "/v1/core-admin/artifacts/artifact-1/migrate-policy",
    );
    const migrateBody = JSON.parse(String(fetchMock.mock.calls[2]?.[1]?.body));
    expect(migrateBody.target_policy_id).toBe("policy-active-2");
    expect(migrateBody.reason).toBe("迁移至现行外部审查策略");
    expect(migrateBody.idempotency_key).toEqual(expect.any(String));
  });

  it("silently refreshes detail and syncs reviewContext, selectedArtifact and list items without overlap", async () => {
    const initialArtifact = artifact({ id: "artifact-a", review_status: "scanning" });
    const updatedArtifact = artifact({
      id: "artifact-a",
      version: "v1.0.1",
      review_status: "pending_review",
    });
    const decision = {
      id: "decision-1",
      artifact_id: "artifact-a",
      action: "comment",
      from_status: "scanning",
      to_status: "scanning",
      reason: "继续观察",
      source: "admin",
      input_run_ids: [],
      input_fingerprints: [],
      metadata: {},
      created_at: "2026-07-10T00:01:00Z",
    };
    const externalReview = {
      request_id: "req-1",
      attempt: 2,
      reviewer_id: "reviewer-ext",
      policy_version_id: "policy-1",
      phase: "completed",
      request_state: "terminal",
    };
    const initialFetch = vi
      .fn()
      .mockResolvedValueOnce(Response.json({ items: [initialArtifact] }))
      .mockResolvedValueOnce(Response.json({ artifact: initialArtifact, decisions: [] }));
    vi.stubGlobal("fetch", initialFetch);
    const store = useArtifactStore();
    await store.loadMine();
    await store.loadContext("artifact-a");
    expect(store.selectedArtifact?.review_status).toBe("scanning");

    const silentFetch = vi.fn().mockResolvedValue(
      Response.json({
        artifact: updatedArtifact,
        external_review: externalReview,
        runs: [],
        findings: [],
        decisions: [decision],
      }),
    );
    vi.stubGlobal("fetch", silentFetch);
    const first = store.loadDetail("artifact-a", { silent: true });
    const second = store.loadDetail("artifact-a", { silent: true });
    expect(silentFetch).toHaveBeenCalledTimes(1);
    expect(store.loadingDetail).toBe(false);
    expect(store.selectedArtifact?.id).toBe("artifact-a");

    await Promise.all([first, second]);
    expect(store.loadingDetail).toBe(false);
    expect(store.detail?.artifact.version).toBe("v1.0.1");
    expect(store.reviewContext?.artifact.id).toBe("artifact-a");
    expect(store.reviewContext?.artifact.review_status).toBe("pending_review");
    expect(store.reviewContext?.decisions.map((item) => item.id)).toEqual(["decision-1"]);
    expect(store.selectedArtifact?.review_status).toBe("pending_review");
    expect(store.items[0]?.review_status).toBe("pending_review");

    const pending = Promise.withResolvers<Response>();
    const sharedFetch = vi.fn().mockReturnValue(pending.promise);
    vi.stubGlobal("fetch", sharedFetch);
    const silent = store.loadDetail("artifact-a", { silent: true });
    expect(store.loadingDetail).toBe(false);
    expect(store.detail?.artifact.id).toBe("artifact-a");
    const visible = store.loadDetail("artifact-a");
    expect(store.loadingDetail).toBe(true);
    expect(sharedFetch).toHaveBeenCalledTimes(1);

    pending.resolve(
      Response.json({
        artifact: updatedArtifact,
        runs: [],
        findings: [],
        decisions: [decision],
      }),
    );
    await Promise.all([silent, visible]);
    expect(store.loadingDetail).toBe(false);
    expect(store.detail?.artifact.id).toBe("artifact-a");
  });

  it("keeps data on network errors but clears detail, reviewContext and stale context on 403", async () => {
    const item = artifact({ id: "artifact-a", review_status: "scanning" });
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json(detail({ id: "artifact-a", review_status: "scanning" })))
      .mockResolvedValueOnce(Response.json({ artifact: item, decisions: [] }))
      .mockRejectedValueOnce(new TypeError("network offline"))
      .mockResolvedValueOnce(
        Response.json(
          { detail: { code: "artifact_forbidden", message: "无权查看该 Artifact" } },
          { status: 403 },
        ),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();
    await store.loadDetail("artifact-a");
    await store.loadContext("artifact-a");

    await expect(store.loadDetail("artifact-a", { silent: true })).rejects.toThrow(
      "network offline",
    );
    expect(store.detail?.artifact.id).toBe("artifact-a");
    expect(store.reviewContext?.artifact.id).toBe("artifact-a");

    await expect(store.loadDetail("artifact-a", { silent: true })).rejects.toMatchObject({
      status: 403,
      code: "artifact_forbidden",
    });
    expect(store.detail).toBeNull();
    expect(store.reviewContext).toBeNull();
    expect(store.selectedArtifact).toBeNull();

    const slowContext = Promise.withResolvers<Response>();
    vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(slowContext.promise));
    const contextPromise = store.loadContext("artifact-a");
    store.clearDetail();
    slowContext.resolve(Response.json({ artifact: item, decisions: [] }));
    await contextPromise;
    expect(store.reviewContext).toBeNull();
  });

  it("reuses only the current A in-flight request across A→B→A and ignores late responses", async () => {
    const firstA = Promise.withResolvers<Response>();
    const b = Promise.withResolvers<Response>();
    const secondA = Promise.withResolvers<Response>();
    const fetchMock = vi
      .fn()
      .mockReturnValueOnce(firstA.promise)
      .mockReturnValueOnce(b.promise)
      .mockReturnValueOnce(secondA.promise);
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    const oldA = store.loadDetail("artifact-a");
    const loadB = store.loadDetail("artifact-b");
    const currentA = store.loadDetail("artifact-a");
    const concurrentA = store.loadDetail("artifact-a", { silent: true });

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(store.loadingDetail).toBe(true);

    secondA.resolve(
      Response.json(detail({ id: "artifact-a", version: "3.0.0", review_status: "approved" })),
    );
    await Promise.all([currentA, concurrentA]);
    expect(store.detail?.artifact.version).toBe("3.0.0");
    expect(store.loadingDetail).toBe(false);

    b.resolve(Response.json(detail({ id: "artifact-b", version: "2.0.0" })));
    firstA.resolve(Response.json(detail({ id: "artifact-a", version: "1.0.0" })));
    await Promise.all([loadB, oldA]);

    expect(store.detail?.artifact.id).toBe("artifact-a");
    expect(store.detail?.artifact.version).toBe("3.0.0");
    expect(store.selectedArtifact?.version).toBe("3.0.0");
    expect(store.loadingDetail).toBe(false);
  });

  it("clears detail, context and lists immediately on account switch and on 403", async () => {
    const auth = useAuthStore();
    auth.currentUser = { id: "admin-1", role: "admin" };
    const slowAdminDetail = Promise.withResolvers<Response>();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json({ items: [artifact({ id: "artifact-a" })] }))
      .mockResolvedValueOnce(
        Response.json({ artifact: artifact({ id: "artifact-a" }), decisions: [] }),
      )
      .mockReturnValueOnce(slowAdminDetail.promise)
      .mockResolvedValueOnce(Response.json({ items: [artifact({ id: "artifact-a" })] }))
      .mockResolvedValueOnce(Response.json({ detail: { error: "无权查看" } }, { status: 403 }));
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    await store.loadMine();
    await store.loadContext("artifact-a");
    const stale = store.loadDetail("artifact-a", { silent: true });
    expect(fetchMock).toHaveBeenCalledTimes(3);

    auth.currentUser = { id: "user-2", role: "user" };

    expect(store.detail).toBeNull();
    expect(store.reviewContext).toBeNull();
    expect(store.selectedArtifact).toBeNull();
    expect(store.items).toEqual([]);
    expect(store.loadingDetail).toBe(false);

    slowAdminDetail.resolve(Response.json(detail({ id: "artifact-a", version: "9.9.9" })));
    await stale;
    expect(store.detail).toBeNull();
    expect(store.reviewContext).toBeNull();

    await store.loadMine();
    expect(store.items).toHaveLength(1);
    await expect(store.loadDetail("artifact-a")).rejects.toMatchObject({ status: 403 });
    expect(store.items).toEqual([]);
    expect(store.detail).toBeNull();
  });

  it("does not reuse a slow pre-decision poll for the post-decision detail refresh", async () => {
    const slowPoll = Promise.withResolvers<Response>();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(Response.json(detail({ id: "artifact-a", review_status: "scanning" })))
      .mockReturnValueOnce(slowPoll.promise)
      .mockResolvedValueOnce(
        Response.json({ artifact: artifact({ id: "artifact-a", review_status: "rejected" }) }),
      )
      .mockResolvedValueOnce(
        Response.json(detail({ id: "artifact-a", review_status: "rejected" })),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = useArtifactStore();

    await store.loadDetail("artifact-a");
    const poll = store.loadDetail("artifact-a", { silent: true });
    await store.reject("artifact-a", "存在风险");

    expect(fetchMock).toHaveBeenCalledTimes(4);
    expect(store.detail?.artifact.review_status).toBe("rejected");

    slowPoll.resolve(Response.json(detail({ id: "artifact-a", review_status: "scanning" })));
    await poll;
    expect(store.detail?.artifact.review_status).toBe("rejected");
  });

  describe("detail and context request ordering", () => {
    const artifactId = "artifact-a";
    const pendingDecision = {
      id: "decision-pending",
      artifact_id: artifactId,
      action: "comment",
      from_status: "scanning",
      to_status: "pending_review",
      reason: "请继续处理",
      source: "admin",
      input_run_ids: [],
      input_fingerprints: [],
      metadata: {},
      created_at: "2026-07-10T00:02:00Z",
    };

    it("refreshes context with fresh after a decision and ignores a slow pre-decision context", async () => {
      const scanningItem = artifact({ id: artifactId, review_status: "scanning" });
      const approvedItem = artifact({ id: artifactId, review_status: "approved" });
      const approveDecision = { ...pendingDecision, id: "decision-approve", action: "approve" };
      const slowContext = Promise.withResolvers<Response>();
      const fetchMock = vi
        .fn()
        .mockResolvedValueOnce(Response.json(detail({ id: artifactId, review_status: "scanning" })))
        .mockResolvedValueOnce(Response.json({ artifact: scanningItem, decisions: [] }))
        .mockReturnValueOnce(slowContext.promise)
        .mockResolvedValueOnce(Response.json({ artifact: approvedItem }))
        .mockResolvedValueOnce(
          Response.json({
            artifact: approvedItem,
            runs: [],
            findings: [],
            decisions: [approveDecision],
          }),
        )
        .mockResolvedValueOnce(
          Response.json({ artifact: approvedItem, decisions: [approveDecision] }),
        );
      vi.stubGlobal("fetch", fetchMock);
      const store = useArtifactStore();
      await store.loadDetail(artifactId);
      await store.loadContext(artifactId);

      const staleContext = store.loadContext(artifactId);
      expect(fetchMock).toHaveBeenCalledTimes(3);

      await store.approve(artifactId, "核对通过");
      await store.loadContext(artifactId, { fresh: true });

      expect(fetchMock).toHaveBeenCalledTimes(6);
      expect(store.reviewContext?.artifact.review_status).toBe("approved");
      expect(store.reviewContext?.decisions.map((item) => item.id)).toEqual(["decision-approve"]);

      slowContext.resolve(Response.json({ artifact: scanningItem, decisions: [] }));
      await staleContext;

      expect(store.reviewContext?.artifact.review_status).toBe("approved");
      expect(store.reviewContext?.decisions.map((item) => item.id)).toEqual(["decision-approve"]);
      expect(store.detail?.artifact.review_status).toBe("approved");
      expect(store.detail?.decisions.map((item) => item.id)).toEqual(["decision-approve"]);
      expect(store.selectedArtifact?.review_status).toBe("approved");
    });

    it.each(["poll-first", "context-first"] as const)(
      "keeps newer context state over an older silent poll (%s)",
      async (order) => {
        const scanningItem = artifact({ id: artifactId, review_status: "scanning" });
        const pendingItem = artifact({ id: artifactId, review_status: "pending_review" });
        const oldPoll = Promise.withResolvers<Response>();
        const freshContext = Promise.withResolvers<Response>();
        const fetchMock = vi
          .fn()
          .mockResolvedValueOnce(Response.json({ items: [scanningItem] }))
          .mockResolvedValueOnce(
            Response.json(detail({ id: artifactId, review_status: "scanning" })),
          )
          .mockReturnValueOnce(oldPoll.promise)
          .mockReturnValueOnce(freshContext.promise);
        vi.stubGlobal("fetch", fetchMock);
        const store = useArtifactStore();
        await store.loadMine();
        await store.loadDetail(artifactId);

        const pollPromise = store.loadDetail(artifactId, { silent: true });
        const contextPromise = store.loadContext(artifactId, { fresh: true });

        if (order === "poll-first") {
          oldPoll.resolve(Response.json(detail({ id: artifactId, review_status: "scanning" })));
          await pollPromise;
          freshContext.resolve(
            Response.json({ artifact: pendingItem, decisions: [pendingDecision] }),
          );
          await contextPromise;
        } else {
          freshContext.resolve(
            Response.json({ artifact: pendingItem, decisions: [pendingDecision] }),
          );
          await contextPromise;
          oldPoll.resolve(Response.json(detail({ id: artifactId, review_status: "scanning" })));
          await pollPromise;
        }

        expect(fetchMock).toHaveBeenCalledTimes(4);
        expect(store.reviewContext?.artifact.review_status).toBe("pending_review");
        expect(store.reviewContext?.decisions.map((item) => item.id)).toEqual(["decision-pending"]);
        expect(store.selectedArtifact?.review_status).toBe("pending_review");
        expect(store.detail?.artifact.review_status).toBe("pending_review");
        expect(store.detail?.decisions.map((item) => item.id)).toEqual(["decision-pending"]);
        expect(store.items[0]?.review_status).toBe("pending_review");
      },
    );

    it("syncs reviewContext and group versions when a silent poll joins a non-silent loadDetail", async () => {
      const scanningItem = artifact({ id: artifactId, review_status: "scanning" });
      const pendingItem = artifact({ id: artifactId, review_status: "pending_review" });
      const group = {
        plugin_id: "astrbot_plugin_demo",
        plugin_name: "demo",
        plugin_repo: "",
        version_count: 1,
        first_artifact_id: artifactId,
      };
      const sharedDetail = Promise.withResolvers<Response>();
      const fetchMock = vi
        .fn()
        .mockResolvedValueOnce(queuePage([group]))
        .mockResolvedValueOnce(queuePage([scanningItem]))
        .mockResolvedValueOnce(Response.json({ artifact: scanningItem, decisions: [] }))
        .mockReturnValueOnce(sharedDetail.promise);
      vi.stubGlobal("fetch", fetchMock);
      const store = useArtifactStore();
      await store.loadGroups({ status: "pending_review", risk: "" }, 1);
      await store.loadGroupVersions("astrbot_plugin_demo");
      await store.loadContext(artifactId);

      const visible = store.loadDetail(artifactId);
      const silent = store.loadDetail(artifactId, { silent: true });
      expect(fetchMock).toHaveBeenCalledTimes(4);

      sharedDetail.resolve(
        Response.json({
          artifact: pendingItem,
          runs: [],
          findings: [],
          decisions: [pendingDecision],
        }),
      );
      await Promise.all([visible, silent]);

      expect(store.detail?.artifact.review_status).toBe("pending_review");
      expect(store.reviewContext?.artifact.review_status).toBe("pending_review");
      expect(store.reviewContext?.decisions.map((item) => item.id)).toEqual(["decision-pending"]);
      expect(store.groupVersions?.items[0]?.review_status).toBe("pending_review");
    });

    it("keeps detail, lists and context when currentUser is replaced with the same id and epoch", async () => {
      const auth = useAuthStore();
      auth.currentUser = { id: "admin-1", role: "admin" };
      const item = artifact({ id: "artifact-a", review_status: "scanning" });
      const fetchMock = vi
        .fn()
        .mockResolvedValueOnce(Response.json({ items: [item] }))
        .mockResolvedValueOnce(Response.json({ artifact: item, decisions: [] }))
        .mockResolvedValueOnce(
          Response.json(detail({ id: "artifact-a", review_status: "scanning" })),
        );
      vi.stubGlobal("fetch", fetchMock);
      const store = useArtifactStore();
      await store.loadMine();
      await store.loadContext(artifactId);
      await store.loadDetail(artifactId);

      const detailBefore = store.detail;
      const contextBefore = store.reviewContext;
      const itemsBefore = store.items;
      const epochBefore = auth.authEpoch;

      auth.currentUser = { id: "admin-1", role: "admin" };

      expect(auth.authEpoch).toBe(epochBefore);
      expect(store.detail).toBe(detailBefore);
      expect(store.reviewContext).toBe(contextBefore);
      expect(store.items).toBe(itemsBefore);
      expect(fetchMock).toHaveBeenCalledTimes(3);

      auth.currentUser = { id: "user-2", role: "user" };
      expect(store.detail).toBeNull();
      expect(store.reviewContext).toBeNull();
      expect(store.items).toEqual([]);
    });
  });
});
