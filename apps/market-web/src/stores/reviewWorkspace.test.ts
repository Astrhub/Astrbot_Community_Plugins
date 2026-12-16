// @vitest-environment jsdom

import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { useReviewWorkspaceStore, WorkspaceApiError } from "./reviewWorkspace";

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function fileList(artifactId: string, fileId: string, tree = "a".repeat(64)) {
  return {
    artifact_id: artifactId,
    tree_sha256: tree,
    items: [
      {
        id: fileId,
        artifact_id: artifactId,
        path: "main.py",
        language: "python",
        mime_type: "text/x-python",
        sha256: "b".repeat(64),
        size_bytes: 10,
        line_count: 1,
        is_text: true,
        is_entrypoint: true,
        is_reachable: true,
        graph_status: "complete",
        content_available: true,
      },
    ],
    total: 1,
    limit: 200,
    offset: 0,
  };
}

function fileContent(artifactId: string, fileId: string, text: string) {
  const list = fileList(artifactId, fileId);
  return {
    artifact_id: artifactId,
    tree_sha256: list.tree_sha256,
    file: list.items[0],
    encoding: "utf-8",
    start_line: 1,
    end_line: 1,
    total_lines: 1,
    truncated: false,
    lines: [{ number: 1, text }],
  };
}

function commentList() {
  return {
    artifact_id: "artifact-1",
    items: [
      {
        id: "comment-1",
        artifact_id: "artifact-1",
        source_thread_id: null,
        file_id: "file-1",
        file_path: "main.py",
        file_sha256: "b".repeat(64),
        side: "current",
        line_start: 1,
        line_end: 1,
        body: "评论",
        reviewer_nickname: "admin",
        reviewer_role: "admin",
        resolved: false,
        resolved_by_nickname: "",
        locked_at: null,
        version: 1,
        created_at: "",
        updated_at: "",
        resolved_at: null,
        event_count: 0,
        events_truncated: false,
        events: [],
      },
    ],
    total: 1,
    limit: 20,
    offset: 0,
  };
}

describe("useReviewWorkspaceStore", () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("reuses a bounded current content page instead of refetching it", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(fileList("artifact-1", "file-1")))
      .mockResolvedValueOnce(jsonResponse(fileContent("artifact-1", "file-1", "value = 1")));
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewWorkspaceStore();

    await store.loadFiles("artifact-1");
    await store.loadFileContent("artifact-1", "file-1");
    await store.loadFileContent("artifact-1", "file-1");

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(store.fileContent?.lines[0]?.text).toBe("value = 1");
  });

  it("drops a late response after the selected artifact changes", async () => {
    let resolveFirst: ((response: Response) => void) | undefined;
    const first = new Promise<Response>((resolve) => {
      resolveFirst = resolve;
    });
    const fetchMock = vi
      .fn()
      .mockReturnValueOnce(first)
      .mockResolvedValueOnce(jsonResponse(fileContent("artifact-2", "file-2", "new")));
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewWorkspaceStore();

    const oldRequest = store.loadFileContent("artifact-1", "file-1");
    const newRequest = store.loadFileContent("artifact-2", "file-2");
    resolveFirst?.(jsonResponse(fileContent("artifact-1", "file-1", "old")));
    await Promise.all([oldRequest, newRequest]);

    expect(store.activeArtifactId).toBe("artifact-2");
    expect(store.fileContent?.file.id).toBe("file-2");
    expect(store.fileContent?.lines[0]?.text).toBe("new");
  });

  it("keeps structured optimistic concurrency errors for comment recovery", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        jsonResponse(
          { detail: { code: "comment_version_conflict", message: "评论版本已变化" } },
          409,
        ),
      ),
    );
    const store = useReviewWorkspaceStore();

    const request = store.replyComment("artifact-1", "thread-1", 2, "已修复");
    const error = await request.catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(WorkspaceApiError);
    expect(error).toMatchObject({
      status: 409,
      code: "comment_version_conflict",
      message: "评论版本已变化",
    });
    expect(store.mutating).toBe(false);
  });

  it("appends cursor history without duplicating replayed events", async () => {
    const firstEvent = {
      id: "event-1",
      type: "artifact_submitted",
      occurred_at: "2026-07-16T00:00:00Z",
      source: "user",
      actor_nickname: "alice",
      actor_role: "author",
      idempotency_key: "",
      policy_version_id: null,
      payload: {},
    };
    const secondEvent = { ...firstEvent, id: "event-2", type: "run" };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        jsonResponse({
          artifact_id: "artifact-1",
          items: [firstEvent],
          has_more: true,
          next_cursor: "cursor-1",
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          artifact_id: "artifact-1",
          items: [firstEvent, secondEvent],
          has_more: false,
          next_cursor: null,
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewWorkspaceStore();

    await store.loadHistory("artifact-1", { reset: true });
    await store.loadHistory("artifact-1");

    expect(store.historyItems.map((item) => item.id)).toEqual(["event-1", "event-2"]);
    expect(String(fetchMock.mock.calls[1]?.[0])).toContain("cursor=cursor-1");
    expect(store.historyHasMore).toBe(false);
  });

  it("does not apply a late comment mutation after the active artifact generation changes", async () => {
    let resolveMutation: ((response: Response) => void) | undefined;
    const mutation = new Promise<Response>((resolve) => {
      resolveMutation = resolve;
    });
    const fetchMock = vi
      .fn()
      .mockReturnValueOnce(mutation)
      .mockResolvedValueOnce(
        jsonResponse({
          artifact_id: "artifact-2",
          items: [],
          total: 0,
          limit: 20,
          offset: 0,
        }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewWorkspaceStore();

    const oldMutation = store.replyComment("artifact-1", "thread-1", 1, "旧回复");
    await store.loadComments("artifact-2");
    resolveMutation?.(
      jsonResponse({
        comment: {
          id: "thread-1",
          artifact_id: "artifact-1",
          source_thread_id: null,
          file_id: "file-1",
          file_path: "main.py",
          file_sha256: "a".repeat(64),
          side: "current",
          line_start: 1,
          line_end: 1,
          body: "旧线程",
          reviewer_nickname: "reviewer",
          reviewer_role: "admin",
          resolved: false,
          resolved_by_nickname: "",
          locked_at: null,
          version: 2,
          created_at: "2026-07-16T00:00:00Z",
          updated_at: "2026-07-16T00:01:00Z",
          resolved_at: null,
          event_count: 2,
          events_truncated: false,
          events: [],
        },
      }),
    );
    await oldMutation;

    expect(store.activeArtifactId).toBe("artifact-2");
    expect(store.comments?.artifact_id).toBe("artifact-2");
    expect(store.comments?.items).toEqual([]);
  });

  it("sends stable-risk finding version and explicit current-release confirmation", async () => {
    let capturedUrl = "";
    let capturedInit: RequestInit | undefined;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      capturedUrl =
        typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      capturedInit = init;
      return jsonResponse({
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
        stable_artifact: {
          id: "artifact-stable",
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
        },
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewWorkspaceStore();

    await store.requestStableRisk("artifact/1", "finding/1", 7, "已核对稳定版本证据", true);

    expect(capturedUrl).toContain("/artifacts/artifact%2F1/findings/finding%2F1/stable-risk");
    expect(typeof capturedInit?.body).toBe("string");
    expect(JSON.parse(capturedInit?.body as string)).toMatchObject({
      expected_version: 7,
      reason: "已核对稳定版本证据",
      confirm_affects_current_release: true,
    });
  });

  it("cancels an older comments page before applying a successful mutation", async () => {
    let resolveOlderPage: ((response: Response) => void) | undefined;
    const olderPage = new Promise<Response>((resolve) => {
      resolveOlderPage = resolve;
    });
    const updatedThread = {
      id: "thread-1",
      artifact_id: "artifact-1",
      source_thread_id: null,
      file_id: "file-1",
      file_path: "main.py",
      file_sha256: "a".repeat(64),
      side: "current",
      line_start: 1,
      line_end: 1,
      body: "线程",
      reviewer_nickname: "reviewer",
      reviewer_role: "admin",
      resolved: false,
      resolved_by_nickname: "",
      locked_at: null,
      version: 2,
      created_at: "2026-07-16T00:00:00Z",
      updated_at: "2026-07-16T00:01:00Z",
      resolved_at: null,
      event_count: 2,
      events_truncated: false,
      events: [],
    };
    const fetchMock = vi
      .fn()
      .mockReturnValueOnce(olderPage)
      .mockResolvedValueOnce(jsonResponse({ comment: updatedThread }));
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewWorkspaceStore();

    const pendingPage = store.loadComments("artifact-1");
    await store.replyComment("artifact-1", "thread-1", 1, "新回复");
    resolveOlderPage?.(
      jsonResponse({
        artifact_id: "artifact-1",
        items: [],
        total: 0,
        limit: 20,
        offset: 0,
      }),
    );
    await pendingPage;

    expect(store.comments?.items.map((item) => item.id)).toEqual(["thread-1"]);
    expect(store.comments?.items[0]?.version).toBe(2);
  });

  it("rejects damaged content, history and comment receipts without touching loaded state", async () => {
    const historyEvent = {
      id: "event-1",
      type: "run",
      occurred_at: "",
      source: "system",
      actor_nickname: "",
      actor_role: "system",
      idempotency_key: "",
      policy_version_id: null,
      payload: {},
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(fileList("artifact-1", "file-1")))
      .mockResolvedValueOnce(jsonResponse(fileContent("artifact-1", "file-1", "print(1)")))
      .mockResolvedValueOnce(
        jsonResponse({ ...fileContent("artifact-1", "file-1", ""), lines: "bad" }),
      )
      .mockResolvedValueOnce(jsonResponse(fileContent("artifact-1", "file-1", "print(2)")))
      .mockResolvedValueOnce(
        jsonResponse({
          artifact_id: "artifact-1",
          items: [historyEvent],
          has_more: true,
          next_cursor: "cursor-1",
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({ artifact_id: "artifact-1", items: "bad", has_more: false }),
      )
      .mockResolvedValueOnce(jsonResponse({ artifact_id: "artifact-1", items: [] }))
      .mockResolvedValueOnce(jsonResponse(commentList()))
      .mockResolvedValueOnce(jsonResponse({}));
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewWorkspaceStore();

    await store.loadFiles("artifact-1");
    const loadedContent = await store.loadFileContent("artifact-1", "file-1");
    await expect(
      store.loadFileContent("artifact-1", "file-1", { startLine: 2 }),
    ).rejects.toMatchObject({ code: "invalid_response" });
    expect(store.fileContent).toBe(loadedContent);
    expect(store.fileContentError).toBe("工作台响应格式异常，请稍后重试");
    expect(fetchMock).toHaveBeenCalledTimes(3);
    await expect(
      store.loadFileContent("artifact-1", "file-1", { startLine: 2 }),
    ).resolves.toMatchObject({
      lines: [{ number: 1, text: "print(2)" }],
    });
    expect(fetchMock).toHaveBeenCalledTimes(4);

    await store.loadHistory("artifact-1", { reset: true });
    await expect(store.loadHistory("artifact-1")).rejects.toMatchObject({
      code: "invalid_response",
    });
    expect(String(fetchMock.mock.calls[5]?.[0])).toContain("cursor=cursor-1");
    await expect(store.loadHistory("artifact-1", { reset: true })).rejects.toMatchObject({
      code: "invalid_response",
    });
    expect(store.historyItems.map((item) => item.id)).toEqual(["event-1"]);
    expect(store.historyCursor).toBe("cursor-1");
    expect(store.historyHasMore).toBe(true);
    expect(store.historyLoaded).toBe(true);
    expect(store.historyNeedsRefresh).toBe(true);

    await store.loadComments("artifact-1");
    await expect(
      store.createComment("artifact-1", {
        file_id: "file-1",
        side: "current",
        line_start: 1,
        line_end: 1,
        body: "评论",
      }),
    ).rejects.toMatchObject({ code: "invalid_response" });
    expect(store.comments?.items.map((item) => item.id)).toEqual(["comment-1"]);
  });

  it.each([200, 503])("does not double-count a replay (GET %i)", async (status) => {
    const comment = commentList().items[0]!;
    const page = {
      ...commentList(),
      items: [{ ...comment, id: "comment-on-page" }],
      limit: 1,
      offset: 1,
      total: 2,
    };
    const input = {
      file_id: comment.file_id,
      side: "current" as const,
      line_start: 1,
      line_end: 1,
      body: comment.body,
      diff_id: "diff-1",
      hunk_id: "hunk-1",
      source_thread_id: "source-1",
    };
    const write = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({}, 201))
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce(jsonResponse({ comment }))
      .mockResolvedValueOnce(jsonResponse({ detail: "不能评论" }, 403))
      .mockResolvedValueOnce(jsonResponse({ comment: { ...comment, id: "comment-2" } }));
    const read = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(page))
      .mockResolvedValueOnce(
        status === 200 ? jsonResponse(page) : jsonResponse({ detail: "评论页读取失败" }, status),
      );
    vi.stubGlobal("fetch", (url: string, init: RequestInit) =>
      init.method === "POST" ? write(init) : read(url),
    );
    const store = useReviewWorkspaceStore();
    const create = () => store.createComment("artifact-1", input);

    await expect(create()).rejects.toMatchObject({
      code: "invalid_response",
      status: 201,
      message: "工作台操作结果待确认，请先刷新核对",
    });
    expect(store.comments).toBeNull();
    const loadedPage = await store.loadComments("artifact-1", { limit: 1, offset: 1 });
    await expect(create()).rejects.toBeInstanceOf(TypeError);
    await expect(create()).resolves.toMatchObject({ id: "comment-1" });
    expect(store.comments).toEqual(page);
    expect(store.commentsError).toBe(status === 200 ? "" : "评论页读取失败");
    if (status !== 200) expect(store.comments).toBe(loadedPage);

    await expect(create()).rejects.toMatchObject({ status: 403 });
    await expect(create()).resolves.toMatchObject({ id: "comment-2" });
    expect(store.comments?.total).toBe(3);
    expect(store.comments?.items.map((item) => item.id)).toEqual(["comment-on-page", "comment-2"]);
    expect(read).toHaveBeenCalledTimes(2);
    expect(read.mock.calls[1]).toEqual(read.mock.calls[0]);
    expect(read.mock.calls[1]?.[0]).toContain("/v1/artifacts/artifact-1/comments?limit=1&offset=1");

    const keys = write.mock.calls.map(([init]) => JSON.parse(init.body).idempotency_key);
    expect(keys[0]).toEqual(expect.any(String));
    expect(keys.slice(0, 3)).toEqual([keys[0], keys[0], keys[0]]);
    expect(new Set(keys).size).toBe(3);
  });

  it("does not clear a newer comment create key when an older request settles", async () => {
    const late = Promise.withResolvers<Response>();
    const comment = commentList().items[0]!;
    const write = vi
      .fn()
      .mockReturnValueOnce(late.promise)
      .mockResolvedValueOnce(jsonResponse({ comment }))
      .mockResolvedValueOnce(jsonResponse({}, 201))
      .mockResolvedValueOnce(jsonResponse({ comment: { ...comment, id: "comment-2" } }));
    vi.stubGlobal("fetch", (_url: string, init: RequestInit) =>
      init.method === "POST" ? write(init) : Promise.resolve(jsonResponse(commentList())),
    );
    const store = useReviewWorkspaceStore();
    const create = () =>
      store.createComment("artifact-1", {
        file_id: comment.file_id,
        side: "current",
        line_start: 1,
        line_end: 1,
        body: comment.body,
      });

    const first = create();
    await create();
    await expect(create()).rejects.toMatchObject({ code: "invalid_response" });
    late.resolve(jsonResponse({ detail: "不能评论" }, 403));
    await expect(first).rejects.toMatchObject({ status: 403 });
    await expect(create()).resolves.toMatchObject({ id: "comment-2" });

    const keys = write.mock.calls.map(([init]) => JSON.parse(init.body).idempotency_key);
    expect(keys).toEqual([keys[0], keys[0], keys[2], keys[2]]);
    expect(keys[2]).not.toBe(keys[0]);
  });

  it("keeps the active diff and refetches an invalid hunk page", async () => {
    const diff = {
      id: "diff-1",
      artifact_id: "artifact-1",
      base_artifact_id: null,
      base_file_id: null,
      current_file_id: "file-1",
      path: "main.py",
      base_path: "",
      change_type: "added",
      base_sha256: null,
      current_sha256: "b".repeat(64),
      base_tree_sha256: null,
      current_tree_sha256: "a".repeat(64),
      stats: {
        base_size_bytes: null,
        current_size_bytes: 10,
        base_line_count: null,
        current_line_count: 1,
        forced_review: false,
        binary: false,
        added_lines: 1,
        deleted_lines: 0,
        hunk_count: 0,
        hunks_complete: true,
        hunks_omitted: 0,
        hunks_omitted_reason: "",
        hunks_truncated: false,
      },
      has_hunks: false,
      created_at: null,
    };
    const content = {
      artifact_id: "artifact-1",
      tree_sha256: diff.current_tree_sha256,
      diff,
      hunks_available: false,
      unavailable_reason: "",
      schema_version: "",
      tool_version: "",
      context_lines: 0,
      truncated: false,
      omitted_hunks: 0,
      hunks: [],
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(content))
      .mockResolvedValueOnce(jsonResponse({ ...content, hunks: [null] }))
      .mockResolvedValueOnce(jsonResponse(content));
    vi.stubGlobal("fetch", fetchMock);
    const store = useReviewWorkspaceStore();
    await store.loadDiffContent("artifact-1", "diff-1");
    const loaded = store.diffContent;

    const error = await store
      .loadDiffContent("artifact-1", "diff-1", "hunk-1")
      .catch((error: unknown) => error);
    expect(error).toBeInstanceOf(WorkspaceApiError);
    expect(error).toMatchObject({ status: 200, code: "invalid_response" });
    expect(store.diffContent).toBe(loaded);
    await expect(store.loadDiffContent("artifact-1", "diff-1", "hunk-1")).resolves.toEqual(content);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
});
