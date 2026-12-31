// @vitest-environment jsdom

import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, type Pinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import { createMemoryHistory, createRouter, RouterView } from "vue-router";
import { watch } from "vue";
import ArtifactSubmissionPanel from "@/components/workbench/ArtifactSubmissionPanel.vue";
import { useSiteStore } from "@/stores/site";
import { chooseZip, clickUpload, diagnostics } from "@/components/zip/zipUploadFixtures";
import ZipPackageUploadCard from "@/components/zip/ZipPackageUploadCard.vue";
import AuthorRereviewPanel from "@/components/workbench/AuthorRereviewPanel.vue";
import { NSelect } from "naive-ui";
import ReviewCommentThread from "@/components/workbench/ReviewCommentThread.vue";
import ReviewManualPanel from "@/components/workbench/ReviewManualPanel.vue";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import { useArtifactStore } from "@/stores/artifacts";
import { useReviewWorkspaceStore } from "@/stores/reviewWorkspace";
import PluginWorkbench from "./PluginWorkbenchPage.vue";

async function openWorkbench(pinia: Pinia, path: string, { renderEvidence = false } = {}) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/", name: "Home", component: { template: "<main>市场</main>" } },
      { path: "/plugin-workbench", name: "PluginWorkbench", component: PluginWorkbench },
    ],
  });
  await router.push(path);
  const wrapper = mount(
    {
      components: { NMessageProvider, RouterView },
      template: "<NMessageProvider><RouterView /></NMessageProvider>",
    },
    {
      global: {
        plugins: [pinia, router],
        stubs: {
          PluginReviewWorkspace: renderEvidence
            ? false
            : {
                template:
                  '<div><slot name="header" /><slot name="sidebar" /><slot name="submission" /></div>',
              },
          ThemeModeButton: true,
        },
      },
    },
  );
  await flushPromises();
  return { router, wrapper };
}

const groupsPath = "/v1/admin/artifact-groups";

function queueGroup(n: number, count = 1) {
  const plugin = `astrbot_plugin_queue_${n}`;
  return {
    plugin_id: plugin,
    plugin_name: plugin,
    plugin_repo: "",
    first_artifact_id: `v${n}`,
    version_count: count,
  };
}

function queuePage(items: unknown[], offset = 0, hasMore = false) {
  return Response.json({ items, offset, limit: 20, has_more: hasMore });
}

function artifact(id: string, pluginId = "astrbot_plugin_queue_1") {
  return {
    id,
    plugin_id: pluginId,
    version: "1.0.0",
    normalized_version: "1.0.0",
    source_type: "upload",
    archive_sha256: "a".repeat(64),
    size_bytes: 128,
    review_status: "pending_review",
    publication_status: "unpublished",
    risk_level: "none",
    created_at: "2026-07-10T00:00:00Z",
    updated_at: "2026-07-10T00:00:00Z",
  };
}

const treeSha = "b".repeat(64);

function file(artifactId: string, id: string) {
  return {
    id,
    artifact_id: artifactId,
    path: "main.py",
    language: "python",
    mime_type: "text/x-python",
    sha256: "c".repeat(64),
    size_bytes: 10,
    line_count: 1,
    is_text: true,
    is_entrypoint: true,
    is_reachable: true,
    graph_status: "complete",
    content_available: true,
  };
}

function diff(artifactId: string, id: string) {
  return {
    id,
    artifact_id: artifactId,
    base_artifact_id: null,
    base_file_id: null,
    current_file_id: "file",
    path: "main.py",
    base_path: "",
    change_type: "added",
    base_sha256: null,
    current_sha256: "c".repeat(64),
    base_tree_sha256: null,
    current_tree_sha256: treeSha,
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
}

function evidencePage(artifactId: string, items: unknown[] = []) {
  return Response.json({
    artifact_id: artifactId,
    tree_sha256: treeSha,
    items,
    total: items.length,
    limit: 20,
    offset: 0,
  });
}

function adminPinia() {
  const pinia = createPinia();
  const auth = useAuthStore(pinia);
  auth.currentUser = { id: "reviewer", role: "admin" };
  vi.spyOn(auth, "loadCurrentUser").mockResolvedValue();
  return pinia;
}

function serveQueue(
  handle: (url: URL) => Response | Promise<Response>,
  evidence?: (url: URL) => Promise<Response> | undefined,
) {
  const requests: URL[] = [];
  vi.stubGlobal("fetch", async (input: string) => {
    const url = new URL(input, "https://market.example");
    requests.push(url);
    if (url.pathname.startsWith(groupsPath)) return handle(url);
    const pending = evidence?.(url);
    if (pending) return pending;
    return artifactResponse(url.pathname);
  });
  return requests;
}

function artifactResponse(pathname: string): Response {
  const match = pathname.match(/^\/v1\/artifacts\/([^/]+)(?:\/(.+))?$/);
  if (!match) return queuePage([]);
  const [, id = "", resource = ""] = match;
  if (resource === "files" || resource === "diff") return evidencePage(id);
  if (resource === "comments") {
    return Response.json({ artifact_id: id, items: [], total: 0, limit: 20, offset: 0 });
  }
  if (resource.startsWith("files/")) {
    const fileId = resource.split("/")[1]!;
    return Response.json({
      artifact_id: id,
      tree_sha256: treeSha,
      file: file(id, fileId),
      encoding: "utf-8",
      start_line: 1,
      end_line: 1,
      total_lines: 1,
      truncated: false,
      lines: [{ number: 1, text: "pass" }],
    });
  }
  if (resource.startsWith("diff/")) {
    return Response.json({
      artifact_id: id,
      tree_sha256: treeSha,
      diff: diff(id, resource.slice("diff/".length)),
      hunks_available: false,
      unavailable_reason: "",
      schema_version: "",
      tool_version: "",
      context_lines: 0,
      truncated: false,
      omitted_hunks: 0,
      hunks: [],
    });
  }
  return Response.json({ artifact: artifact(id), runs: [], findings: [], decisions: [] });
}

afterEach(() => vi.unstubAllGlobals());

describe("workbench navigation", () => {
  it("loads an admin's own ZIP target by ID and sends upload errors back to the real card", async () => {
    const pinia = adminPinia();
    useSiteStore(pinia).siteConfig.market.max_plugin_tags = 3;
    const name = "astrbot_plugin_demo";
    const row = { ...artifact("v1", name), owner_user_id: "reviewer", source_repo: "" };
    const requests = serveQueue(
      () => queuePage([queueGroup(1)]),
      ({ pathname }) => {
        if (pathname === "/v1/me/plugins")
          return Promise.resolve(
            Response.json({
              items: [
                { id: "other", name, hosting_mode: "git" },
                { id: name, name, author: "Alice", hosting_mode: "zip" },
              ],
              delegated_items: [],
            }),
          );
        if (pathname === "/v1/artifacts/v1" || pathname === "/v1/artifacts/v1/review-context")
          return Promise.resolve(
            Response.json({ artifact: row, runs: [], findings: [], decisions: [] }),
          );
        if (pathname.endsWith("/artifacts/upload"))
          return Promise.resolve(
            Response.json({ detail: { message: "上传失败", ...diagnostics } }, { status: 400 }),
          );
      },
    );
    const { wrapper, router } = await openWorkbench(pinia, "/plugin-workbench?artifact=v1", {
      renderEvidence: true,
    });
    try {
      const rereview = wrapper.getComponent(AuthorRereviewPanel);
      expect(rereview.props("plugin")).toMatchObject({ id: name });
      expect(rereview.getComponent(ZipPackageUploadCard).props()).toMatchObject({
        hostingMode: "zip",
        maxPluginTags: 3,
        disabled: false,
      });
      const panel = wrapper.getComponent(ArtifactSubmissionPanel);
      panel.getComponent(NSelect).vm.$emit("update:value", name);
      await flushPromises();
      expect(panel.getComponent(ZipPackageUploadCard).props("maxPluginTags")).toBe(3);
      await chooseZip(panel);
      await clickUpload(panel);
      expect(
        requests.some((url) => url.pathname === "/v1/plugins/astrbot_plugin_demo/artifacts/upload"),
      ).toBe(true);
      expect(panel.get(".zip-upload-card__issues").text()).toContain("请核对登记作者");
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });
  it.each(["identity", "author plugins"])("stops after leaving during %s", async (phase) => {
    const pinia = createPinia();
    const plugins = usePluginStore(pinia);
    const auth = useAuthStore(pinia);
    const artifacts = useArtifactStore(pinia);
    const pending = Promise.withResolvers<void>();
    vi.spyOn(auth, "loadCurrentUser").mockImplementation(async () => {
      if (phase === "identity") await pending.promise;
      auth.currentUser = { id: "owner" };
    });
    const myPlugins = vi.spyOn(plugins, "loadMyPlugins").mockImplementation(async () => {
      if (phase === "author plugins") await pending.promise;
      return [];
    });
    const mine = vi.spyOn(artifacts, "loadMine").mockResolvedValue([]);
    const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench");
    try {
      expect(myPlugins).toHaveBeenCalledTimes(phase === "identity" ? 0 : 1);
      await wrapper.get('button[aria-label="返回"]').trigger("click");
      await flushPromises();
      expect(router.currentRoute.value.fullPath).toBe("/");
      const replace = vi.spyOn(router, "replace");
      pending.resolve();
      await flushPromises();
      expect(myPlugins).toHaveBeenCalledTimes(phase === "identity" ? 0 : 1);
      expect(mine).not.toHaveBeenCalled();
      expect(replace).not.toHaveBeenCalled();
      expect(router.currentRoute.value.fullPath).toBe("/");
    } finally {
      pending.resolve();
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it.each(["upload", "github"] as const)(
    "checks the list without resubmitting or selecting after a damaged %s receipt",
    async (source) => {
      const pinia = createPinia();
      const auth = useAuthStore(pinia);
      auth.currentUser = { id: "owner" };
      vi.spyOn(auth, "loadCurrentUser").mockResolvedValue();
      vi.spyOn(usePluginStore(pinia), "loadMyPlugins").mockResolvedValue([]);
      const list =
        source === "upload"
          ? Response.json({ items: [artifact("submitted")] })
          : Response.json({ detail: "暂时无法读取版本列表" }, { status: 503 });
      const fetchMock = vi
        .fn()
        .mockResolvedValueOnce(Response.json({ items: [] }))
        .mockResolvedValueOnce(Response.json({}, { status: 201 }))
        .mockResolvedValueOnce(list);
      vi.stubGlobal("fetch", fetchMock);
      const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench");
      try {
        const panel = wrapper.getComponent(ArtifactSubmissionPanel);
        const input = { pluginId: "astrbot_plugin_queue_1", supersedesArtifactId: "" };
        if (source === "upload") {
          panel.vm.$emit("upload", { ...input, file: new File(["zip"], "plugin.zip") });
        } else {
          panel.vm.$emit("github", { ...input, sourceRef: "main" });
        }
        await flushPromises();

        expect(
          fetchMock.mock.calls.map(([url, init]) => [
            new URL(url, "https://market.example").pathname,
            init.method ?? "GET",
          ]),
        ).toEqual([
          ["/v1/me/artifacts", "GET"],
          [`/v1/plugins/astrbot_plugin_queue_1/artifacts/${source}`, "POST"],
          ["/v1/me/artifacts", "GET"],
        ]);
        if (source === "upload") {
          expect(useArtifactStore(pinia).items.map((item) => item.id)).toEqual(["submitted"]);
        } else {
          expect(document.body.textContent).toContain("暂时无法读取版本列表");
        }
        expect(router.currentRoute.value.query.artifact).toBeUndefined();
        expect(document.body.textContent).toContain("构件操作结果待确认");
        expect(document.body.textContent).not.toContain("已进入隔离队列");
      } finally {
        wrapper.unmount();
        router.options.history.destroy();
      }
    },
  );

  it("reloads the current comment page and offers a history retry after a damaged receipt", async () => {
    const pinia = adminPinia();
    const store = useReviewWorkspaceStore(pinia);
    const commentsPath = "/v1/artifacts/v1/comments";
    const historyPath = "/v1/artifacts/v1/history";
    const resolvePath = "/v1/admin/artifacts/v1/comments/thread/resolve";
    const historyPage = () =>
      Response.json({ artifact_id: "v1", items: [], has_more: false, next_cursor: null });
    const history = vi
      .fn()
      .mockImplementationOnce(historyPage)
      .mockResolvedValueOnce(Response.json({}))
      .mockImplementationOnce(historyPage);
    const requests = serveQueue(
      () => queuePage([queueGroup(1)]),
      (url) => {
        if (url.pathname === historyPath) return history(url);
        if (url.pathname === resolvePath) return Promise.resolve(Response.json({}));
        if (url.pathname === commentsPath) {
          return Promise.resolve(
            Response.json({
              artifact_id: "v1",
              items: [],
              total: 15,
              limit: Number(url.searchParams.get("limit")),
              offset: Number(url.searchParams.get("offset")),
            }),
          );
        }
      },
    );
    const { router, wrapper } = await openWorkbench(
      pinia,
      "/plugin-workbench?artifact=v1&view=history",
      {
        renderEvidence: true,
      },
    );
    try {
      await store.loadComments("v1", { limit: 10, offset: 10 });
      const beforeMutation = requests.length;
      wrapper
        .getComponent(ReviewCommentThread)
        .vm.$emit("resolve", { threadId: "thread", version: 1 });
      await flushPromises();

      expect(requests.slice(beforeMutation).map((url) => url.pathname + url.search)).toEqual([
        resolvePath,
        `${commentsPath}?limit=10&offset=10`,
        `${historyPath}?limit=30`,
      ]);
      await wrapper.get("button.history-panel__retry").trigger("click");
      await flushPromises();
      expect(requests.slice(beforeMutation + 3).map((url) => url.pathname + url.search)).toEqual([
        `${historyPath}?limit=30`,
      ]);
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it("retries a failed history reset on tab return without dropping the loaded page", async () => {
    const pinia = adminPinia();
    const store = useReviewWorkspaceStore(pinia);
    const page = (id: string, cursor: string | null = null) =>
      Response.json({
        artifact_id: "v1",
        items: [
          {
            id,
            type: "run",
            occurred_at: "",
            source: "system",
            actor_nickname: "",
            actor_role: "system",
            idempotency_key: "",
            policy_version_id: null,
            payload: {},
          },
        ],
        has_more: cursor !== null,
        next_cursor: cursor,
      });
    const retry = Promise.withResolvers<Response>();
    const history = vi
      .fn()
      .mockResolvedValueOnce(page("first", "next"))
      .mockResolvedValueOnce(Response.json({}))
      .mockResolvedValueOnce(page("more"))
      .mockReturnValueOnce(retry.promise);
    serveQueue(
      () => queuePage([queueGroup(1)]),
      (url) => (url.pathname === "/v1/artifacts/v1/history" ? history(url) : undefined),
    );
    const { router, wrapper } = await openWorkbench(
      pinia,
      "/plugin-workbench?artifact=v1&view=history",
    );
    const summary = "/plugin-workbench?artifact=v1";
    const historyTab = summary + "&view=history";
    try {
      expect(store.historyLoaded).toBe(true);
      await router.replace(summary);
      await expect(store.loadHistory("v1", { reset: true })).rejects.toMatchObject({
        code: "invalid_response",
      });
      expect(store.historyItems.map((item) => item.id)).toEqual(["first"]);
      expect(store.historyCursor).toBe("next");
      expect(store.historyHasMore).toBe(true);
      expect(store.historyLoaded).toBe(true);

      await store.loadHistory("v1");
      expect(history.mock.calls[2]![0].searchParams.get("cursor")).toBe("next");
      expect(store.historyNeedsRefresh).toBe(true);
      await router.replace(historyTab);
      await flushPromises();
      expect(history).toHaveBeenCalledTimes(4);
      expect(history.mock.calls[3]![0].searchParams.has("cursor")).toBe(false);
      await router.replace(summary);
      await router.replace(historyTab);
      await flushPromises();
      expect(history).toHaveBeenCalledTimes(4);

      retry.resolve(page("refreshed"));
      await flushPromises();
      expect(store.historyItems.map((item) => item.id)).toEqual(["refreshed"]);
      expect(store.historyNeedsRefresh).toBe(false);
      await router.replace(summary);
      await router.replace(historyTab);
      await flushPromises();
      expect(history).toHaveBeenCalledTimes(4);
    } finally {
      retry.resolve(page("refreshed"));
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it.each(["files", "diff"])("keeps a pending %s selection across queue changes", async (view) => {
    const pinia = createPinia();
    const auth = useAuthStore(pinia);
    auth.currentUser = { id: "reviewer", role: "admin" };
    vi.spyOn(auth, "loadCurrentUser").mockResolvedValue();
    const pending = Promise.withResolvers<Response>();
    let reads = 0;
    vi.stubGlobal("fetch", async (input: string) => {
      const { pathname, searchParams } = new URL(input, "https://market.example");
      if (pathname === groupsPath && searchParams.get("offset") === "19") {
        return queuePage([queueGroup(20)], 19);
      }
      if (pathname === groupsPath && searchParams.get("after") === "v20") {
        return queuePage([queueGroup(21)], 20);
      }
      if (pathname === `/v1/artifacts/v/${view}`) {
        if (++reads === 1) return Response.json({ message: "索引暂不可用" }, { status: 503 });
        return pending.promise;
      }
      return artifactResponse(pathname);
    });
    const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench?artifact=v");
    try {
      await router.replace({ query: { artifact: "v", view } });
      await flushPromises();
      expect(reads).toBe(2);
      await router.replace({ query: { artifact: "v", view, status: "all", page: "2" } });
      await flushPromises();
      pending.resolve(
        evidencePage("v", [view === "files" ? file("v", "target") : diff("v", "target")]),
      );
      await flushPromises();
      expect(reads).toBe(2);
      expect(router.currentRoute.value.query).toMatchObject({
        artifact: "v",
        view,
        status: "all",
        page: "2",
        after: "v20",
        [view === "files" ? "file" : "diff"]: "target",
      });
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it("restores the expanded version page and queue boundary in a fresh workbench", async () => {
    const first = Array.from({ length: 20 }, (_, i) => queueGroup(i + 1));
    const tail = queueGroup(21, 21);
    const requests = serveQueue(({ pathname, searchParams }) => {
      if (pathname === groupsPath) {
        if (searchParams.get("after") === "v20") return queuePage([tail], 19);
        if (searchParams.get("before") === "v21") return queuePage(first.slice(1), 0, true);
        return queuePage(first, 0, true);
      }
      expect(searchParams.has("after") || searchParams.has("before")).toBe(false);
      const offset = Number(searchParams.get("offset"));
      return queuePage(
        [artifact(offset === 20 ? "last" : "v21", tail.plugin_id)],
        offset,
        offset === 0,
      );
    });
    const evidence = { artifact: "history", view: "diff", file: "f", diff: "d" };
    const { wrapper, router } = await openWorkbench(
      adminPinia(),
      `/plugin-workbench?${new URLSearchParams(evidence)}`,
    );
    let href: string;
    try {
      await wrapper.get('[aria-label="下一页插件"]').trigger("click");
      await flushPromises();
      await wrapper.get(".plugin-group__toggle").trigger("click");
      await flushPromises();
      await wrapper.get('[aria-label="下一页版本"]').trigger("click");
      await flushPromises();
      expect(router.currentRoute.value.query).toEqual({
        ...evidence,
        page: "2",
        after: "v20",
        group: tail.plugin_id,
        version_page: "2",
      });
      href = wrapper.get("a.artifact-row[href]").attributes("href")!;
      expect(router.resolve(href).query).toMatchObject({
        artifact: "last",
        after: "v20",
        group: tail.plugin_id,
        version_page: "2",
      });
      await wrapper.get('[aria-label="上一页插件"]').trigger("click");
      await flushPromises();
      expect(wrapper.findAll(".plugin-group__toggle")).toHaveLength(19);
      expect(router.currentRoute.value.query).toEqual({ ...evidence, before: "v21" });
      expect(requests.filter((url) => url.pathname === "/v1/artifacts/history")).toHaveLength(1);
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }

    const copy = await openWorkbench(adminPinia(), href);
    try {
      expect(copy.wrapper.get(".plugin-group__toggle").attributes("aria-expanded")).toBe("true");
      expect(copy.wrapper.get("a[aria-current=true]").attributes("href")).toBe(href);
      await copy.router.replace({
        query: { ...copy.router.currentRoute.value.query, version_page: "9000000" },
      });
      await flushPromises();
      expect(copy.router.currentRoute.value.fullPath).toBe(href);
      tail.version_count = 1;
      const refresh = copy.wrapper.findAll("button").find((button) => button.text() === "刷新")!;
      await refresh.trigger("click");
      await flushPromises();
      expect(copy.router.currentRoute.value.query).not.toHaveProperty("version_page");
      expect(copy.router.currentRoute.value.query).toMatchObject({
        artifact: "last",
        after: "v20",
        group: tail.plugin_id,
      });
      expect(copy.wrapper.get("a.artifact-row").attributes("href")).toContain("artifact=v21");
      await copy.wrapper.get(".plugin-group__toggle").trigger("click");
      await flushPromises();
      expect(copy.router.currentRoute.value.query).not.toHaveProperty("group");
      expect(requests.filter((url) => url.pathname === "/v1/artifacts/last")).toHaveLength(2);
    } finally {
      copy.wrapper.unmount();
      copy.router.options.history.destroy();
    }
  });

  it.each(["page=3&after=reviewed", "page=999999999"])(
    "recovers an empty queue page (%s) in one jump",
    async (position) => {
      const requests = serveQueue(({ searchParams }) =>
        searchParams.get("offset") === "0" ? queuePage([queueGroup(1)]) : queuePage([]),
      );
      const evidence = { artifact: "history", view: "files", file: "f", diff: "d" };
      const { router, wrapper } = await openWorkbench(
        adminPinia(),
        `/plugin-workbench?${new URLSearchParams(evidence)}&group=astrbot_plugin_gone&version_page=8&${position}`,
      );
      try {
        expect(wrapper.get(".plugin-group__toggle").text()).toContain("astrbot_plugin_queue_1");
        expect(router.currentRoute.value.query).toEqual(evidence);
        expect(requests.filter((url) => url.pathname === groupsPath)).toHaveLength(2);
        expect(requests.filter((url) => url.pathname === "/v1/artifacts/history")).toHaveLength(1);
      } finally {
        wrapper.unmount();
        router.options.history.destroy();
      }
    },
  );

  it("rechecks the group count if the last version page disappears between reads", async () => {
    const group = queueGroup(1, 41);
    const requests = serveQueue(({ pathname, searchParams }) => {
      if (pathname === groupsPath) return queuePage([group]);
      const offset = Number(searchParams.get("offset"));
      if (offset === 40) {
        group.version_count = 21;
        return queuePage([], offset);
      }
      return queuePage([artifact("last", group.plugin_id)], offset);
    });
    const { router, wrapper } = await openWorkbench(
      adminPinia(),
      `/plugin-workbench?artifact=h&group=${group.plugin_id}&version_page=3`,
    );
    try {
      expect(router.currentRoute.value.query).toEqual({
        artifact: "h",
        group: group.plugin_id,
        version_page: "2",
      });
      expect(wrapper.get("a.artifact-row").attributes("href")).toContain("artifact=last");
      expect(requests.filter((url) => url.pathname === groupsPath)).toHaveLength(2);
      expect(requests.filter((url) => url.pathname === "/v1/artifacts/h")).toHaveLength(1);
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it("keeps a file selection made while an empty-page correction is navigating", async () => {
    const tail = Promise.withResolvers<Response>();
    const files = Promise.withResolvers<Response>();
    const correction = Promise.withResolvers<void>();
    serveQueue(
      ({ searchParams }) => (searchParams.has("after") ? tail.promise : queuePage([queueGroup(1)])),
      ({ pathname }) => (pathname.endsWith("/files") ? files.promise : undefined),
    );
    const { router, wrapper } = await openWorkbench(
      adminPinia(),
      "/plugin-workbench?artifact=h&view=files&after=end&page=2",
    );
    let correcting = false;
    router.beforeEach(async (to) => {
      if (!to.query.after && !to.query.file) {
        correcting = true;
        await correction.promise;
      }
    });
    try {
      tail.resolve(queuePage([]));
      await flushPromises();
      expect(correcting).toBe(true);
      files.resolve(evidencePage("h", [file("h", "first-file")]));
      await flushPromises();
      correction.resolve();
      await flushPromises();
      expect(router.currentRoute.value.query).toEqual({
        artifact: "h",
        view: "files",
        file: "first-file",
        side: "current",
      });
    } finally {
      correction.resolve();
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it("ignores a stale queue correction and a version response after leaving", async () => {
    const old = Promise.withResolvers<Response>();
    const versions = Promise.withResolvers<Response>();
    const group = queueGroup(1, 21);
    const requests = serveQueue(({ pathname, searchParams }) => {
      if (pathname !== groupsPath) return versions.promise;
      return searchParams.has("after") ? old.promise : queuePage([group]);
    });
    const { router, wrapper } = await openWorkbench(
      adminPinia(),
      "/plugin-workbench?after=stale&page=2&artifact=h",
    );
    try {
      const query = { status: "all", group: group.plugin_id, version_page: "2", artifact: "h" };
      await router.replace({ query });
      await flushPromises();
      old.resolve(queuePage([]));
      await flushPromises();
      expect(router.currentRoute.value.query).toEqual(query);
      expect(requests.some((url) => url.pathname.endsWith("/versions"))).toBe(true);
      await router.push("/");
      const replace = vi.spyOn(router, "replace");
      versions.resolve(queuePage([], 20));
      await flushPromises();
      expect(replace).not.toHaveBeenCalled();
      expect(router.currentRoute.value.fullPath).toBe("/");
      expect(requests.filter((url) => url.pathname === groupsPath)).toHaveLength(2);
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });
});

describe("plugin report workbench", () => {
  const path = "/plugin-workbench?view=reports";
  const endpoint = "/v1/admin/plugin-reports";
  const record = {
    id: "report-a",
    plugin_id: "p42",
    plugin_name: "astrbot_plugin_demo",
    category: "privacy",
    reason: "<b>举报原文</b>",
    created_at: "2026-12-05T08:00:00Z",
    status: "pending",
    reporter_id: "reader",
    resolution_note: null,
    resolved_at: null,
    resolved_by: null,
  };

  it.each(["admin", "core_admin"] as const)(
    "opens from an empty version queue as %s and restores a filtered page",
    async (role) => {
      const pinia = adminPinia();
      useAuthStore(pinia).currentUser = { id: "reviewer", role };
      const requests = serveQueue(
        () => queuePage([]),
        async (url) => {
          expect(url.pathname).toBe(endpoint);
          const offset = Number(url.searchParams.get("offset"));
          const status = url.searchParams.get("status");
          const items = Array.from({ length: Math.min(20, 25 - offset) }, (_, i) => ({
            ...record,
            id: `report-${offset + i}`,
            status,
            resolution_note: status === "dismissed" ? "证据不足" : null,
          }));
          return Response.json({ items, total: 25, limit: 20, offset });
        },
      );
      const { wrapper, router } = await openWorkbench(pinia, "/plugin-workbench");
      let href: string;
      try {
        const entry = wrapper.get(`a[href="${path}"]`);
        expect(entry.text()).toBe("插件举报");
        await entry.trigger("click");
        await flushPromises();
        await wrapper.get('nav[aria-label="举报状态"] a[href*="dismissed"]').trigger("click");
        await flushPromises();
        await wrapper.get('nav[aria-label="举报分页"] a').trigger("click");
        await flushPromises();
        href = router.currentRoute.value.fullPath;
        expect(router.currentRoute.value.query).toEqual({
          view: "reports",
          status: "dismissed",
          page: "2",
        });
        expect(requests.at(-1)?.searchParams.toString()).toBe(
          "status=dismissed&limit=20&offset=20",
        );
        expect(requests.filter((url) => url.pathname === groupsPath)).toHaveLength(1);
      } finally {
        wrapper.unmount();
        router.options.history.destroy();
      }
      requests.length = 0;
      const copy = await openWorkbench(pinia, href);
      try {
        expect(copy.wrapper.get("h1").text()).toBe("插件举报");
        expect(copy.wrapper.text()).toContain("结案说明：证据不足");
        expect(copy.wrapper.find("textarea").exists()).toBe(false);
        await copy.wrapper
          .findAll("button")
          .find((button) => button.text() === "刷新")!
          .trigger("click");
        await flushPromises();
        expect(copy.router.currentRoute.value.fullPath).toBe(href);
        expect(requests.map((url) => url.pathname + url.search)).toEqual(
          Array(2).fill(`${endpoint}?status=dismissed&limit=20&offset=20`),
        );
      } finally {
        copy.wrapper.unmount();
        copy.router.options.history.destroy();
      }
    },
  );

  it("keeps the report view when an earlier version queue request finishes", async () => {
    const versions = Promise.withResolvers<Response>();
    const requests = serveQueue(
      () => versions.promise,
      async () => Response.json({ items: [], total: 0, limit: 20, offset: 0 }),
    );
    const { wrapper, router } = await openWorkbench(adminPinia(), "/plugin-workbench?page=2");
    try {
      await wrapper.get(`a[href="${path}"]`).trigger("click");
      await flushPromises();
      versions.resolve(queuePage([queueGroup(20)], 19));
      await flushPromises();
      expect(router.currentRoute.value.fullPath).toBe(path);
      expect(wrapper.get("h1").text()).toBe("插件举报");
      expect(requests.map((url) => url.pathname)).toEqual(["/v1/me/plugins", groupsPath, endpoint]);
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it.each([false, true])("denies non-admin access (author: %s)", async (author) => {
    const pinia = createPinia();
    const store = usePluginStore(pinia);
    const auth = useAuthStore(pinia);
    auth.currentUser = { id: "member", role: "user", is_developer: author };
    vi.spyOn(auth, "loadCurrentUser").mockResolvedValue();
    vi.spyOn(store, "loadMyPlugins").mockResolvedValue([]);
    vi.spyOn(useArtifactStore(pinia), "loadMine").mockResolvedValue([]);
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    const { wrapper, router } = await openWorkbench(pinia, "/plugin-workbench");
    try {
      expect(wrapper.find(`a[href="${path}"]`).exists()).toBe(false);
      await router.push(path);
      await flushPromises();
      expect(wrapper.text()).toContain("需要管理员权限");
      expect(wrapper.find('nav[aria-label="举报状态"]').exists()).toBe(false);
      expect(fetch).not.toHaveBeenCalled();
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it.each([
    ["举报成立", "upheld", 200],
    ["不予采纳", "dismissed", 200],
    ["举报成立", "upheld", 409],
  ] as const)("saves %s (%s) and refreshes on HTTP %i", async (label, status, httpStatus) => {
    let closed = false;
    const fetch = vi.fn(async (url: string, init: RequestInit) => {
      expect(init.credentials).toBe("include");
      if (init.method === "PATCH") {
        expect(url).toBe(`${endpoint}/report-a`);
        if (typeof init.body !== "string") throw new Error("结案请求体必须是 JSON 字符串");
        expect(JSON.parse(init.body)).toEqual({ status, resolution_note: "核查结论" });
        closed = true;
        return httpStatus === 409
          ? Response.json(
              { code: "plugin_report_already_resolved", error: "该举报已经处理" },
              { status: 409 },
            )
          : Response.json({ ...record, status, resolution_note: "核查结论" });
      }
      expect(url).toBe(`${endpoint}?status=pending&limit=20&offset=0`);
      return Response.json({
        items: closed ? [] : [record],
        total: closed ? 0 : 1,
        limit: 20,
        offset: 0,
      });
    });
    vi.stubGlobal("fetch", fetch);
    const { wrapper, router } = await openWorkbench(adminPinia(), path);
    try {
      expect(wrapper.text()).toContain("<b>举报原文</b>");
      expect(wrapper.find(".report-card__text b").exists()).toBe(false);
      expect(wrapper.text()).toContain("插件 ID：p42");
      expect(wrapper.get(".report-card a").attributes("href")).toBe("/?q=p42");
      const action = wrapper.findAll("button").find((button) => button.text() === label)!;
      await wrapper.get("textarea").setValue("\u0085\ufeff");
      expect(action.attributes("disabled")).toBeDefined();
      await wrapper.get("textarea").setValue("核查结论");
      await action.trigger("click");
      await flushPromises();
      expect(fetch).toHaveBeenCalledTimes(3);
      expect(wrapper.text()).toContain("没有待处理的举报");
      expect(router.currentRoute.value.fullPath).toBe(path);
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });
});

describe("collaborator rereview and external review integration", () => {
  it.each(["user", "admin"] as const)("shows delegated ZIP rereview for %s", async (role) => {
    const pinia = createPinia();
    const auth = useAuthStore(pinia);
    auth.currentUser = { id: "collab-user", role, is_developer: false };
    vi.spyOn(auth, "loadCurrentUser").mockResolvedValue();
    const zipArtifact = {
      ...artifact("zip-1", "astrbot_plugin_collab"),
      owner_user_id: "owner-user",
      source_type: "upload",
    };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const target =
        typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      const url = new URL(target, "https://market.example");
      if (url.pathname === groupsPath) return queuePage([]);
      if (url.pathname === "/v1/me/plugins") {
        return Response.json({
          items: [],
          delegated_items: [{ id: zipArtifact.plugin_id, name: zipArtifact.plugin_id }],
        });
      }
      if (url.pathname === "/v1/me/artifacts") {
        return Response.json({ items: [zipArtifact] });
      }
      if (url.pathname === "/v1/artifacts/zip-1/review-context") {
        return Response.json({ artifact: zipArtifact, decisions: [] });
      }
      if (url.pathname === "/v1/artifacts/zip-1/author-rereview" && init?.method === "POST") {
        return Response.json(
          {
            outcome: "rescanned",
            mode: "reuse_existing",
            artifact_id: "zip-2",
            previous_artifact_id: "zip-1",
            previous_normalized_version: "1.0.0",
            normalized_version: "1.0.0",
            source_commit_sha: "",
            artifact: { ...zipArtifact, id: "zip-2" },
          },
          { status: 202 },
        );
      }
      return artifactResponse(url.pathname);
    });
    vi.stubGlobal("fetch", fetchMock);

    const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench?artifact=zip-1", {
      renderEvidence: true,
    });
    try {
      expect(wrapper.text()).toContain("协管权限");
      const reuseBtn = wrapper
        .findAll("button")
        .find((button) => button.text().includes("复用当前原包重审"));
      expect(reuseBtn).toBeDefined();
      await reuseBtn?.trigger("click");
      await flushPromises();
      const postCall = fetchMock.mock.calls.find(([input]) => {
        const target =
          typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
        return target.includes("/v1/artifacts/zip-1/author-rereview");
      });
      expect(postCall).toBeDefined();
      const bodyText = typeof postCall?.[1]?.body === "string" ? postCall[1].body : "";
      expect(JSON.parse(bodyText).mode).toBe("reuse_existing");
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });
});

describe("v1.2 side-check and framework dependency findings", () => {
  it("parses real API detail payloads and locates a pyright finding into the file view", async () => {
    const pinia = adminPinia();
    const pyrightRun = {
      id: "run-py",
      artifact_id: "v1",
      type: "pyright_typecheck",
      status: "succeeded",
      attempt: 1,
      advisory: true,
      label: "静态类型侧照（不参与审核）",
      summary: "类型侧照完成",
      tool_name: "pyright",
      tool_version: "1.1.405",
      coverage: {
        stage_name: "pyright_typecheck",
        outcome: "completed",
        complete: true,
        mode: "basic",
        config_source: "default_basic",
        venv_mode: "runtime_venv",
        checked_file_count: 3,
        error_count: 1,
        warning_count: 0,
        information_count: 2,
        truncated: false,
        config_warnings: [],
      },
      created_at: "2026-07-10T00:00:00Z",
    };
    const findings = [
      {
        id: "f-fw",
        artifact_id: "v1",
        run_id: "run-dep",
        fingerprint: "fp-fw",
        rule_id: "GHSA-rr9w-vmjp-9cg9",
        severity: "medium",
        message: "框架自带 pillow 命中基线通告",
        status: "open",
        source: "dependency",
        deterministic: true,
        advisory: false,
        label: "确定性检查",
        metadata: { origin: "framework", framework_baseline: true },
        version: 1,
        created_at: "2026-07-10T00:00:00Z",
      },
      {
        id: "f-py",
        artifact_id: "v1",
        run_id: "run-py",
        fingerprint: "fp-py",
        rule_id: "reportPrivateImportUsage",
        severity: "info",
        message: "私有导入类型提示",
        status: "open",
        source: "static",
        deterministic: true,
        advisory: false,
        label: "确定性检查",
        file_path: "main.py",
        line_start: 1,
        line_end: 1,
        metadata: { check_id: "pyright_typecheck", advisory_side_check: true },
        version: 1,
        created_at: "2026-07-10T00:00:00Z",
      },
    ];

    serveQueue(
      () => queuePage([queueGroup(1)]),
      (url) => {
        if (url.pathname === "/v1/artifacts/v1") {
          return Promise.resolve(
            Response.json({
              artifact: artifact("v1"),
              runs: [pyrightRun],
              findings,
              decisions: [],
            }),
          );
        }
        if (url.pathname === "/v1/artifacts/v1/files") {
          return Promise.resolve(evidencePage("v1", [file("v1", "file-main")]));
        }
        return undefined;
      },
    );

    const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench?artifact=v1", {
      renderEvidence: true,
    });
    try {
      await flushPromises();
      expect(wrapper.text()).toContain("静态类型侧照（不参与审核）");
      expect(wrapper.text()).toContain("框架自带依赖 · 不参与阻断");
      expect(wrapper.text()).toContain("Pyright 侧照");
      expect(wrapper.findAll("h1")).toHaveLength(1);

      const pyrightCard = wrapper
        .findAll(".findings-card .finding-item")
        .find((card) => card.text().includes("Pyright 侧照"));
      expect(pyrightCard).toBeDefined();
      await pyrightCard!.get('button[aria-label="在文件浏览器中定位风险发现"]').trigger("click");
      await flushPromises();

      expect(router.currentRoute.value.query).toMatchObject({
        artifact: "v1",
        view: "files",
        file: "file-main",
        line: "1",
        line_end: "1",
      });
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });
});

describe("artifact review progress auto-refresh", () => {
  function progressExternalStatus(phase: "running" | "completed") {
    return {
      request_id: "req-progress-role",
      attempt: 2,
      reviewer_id: "ext-reviewer",
      policy_version_id: "policy-1",
      phase,
      request_state: phase === "running" ? "active" : "terminal",
      queue_position: null,
      last_heartbeat_at: "2026-07-10T00:00:40Z",
    };
  }

  it.each([
    { roleName: "author", role: "user" as const, userId: "owner-user", delegated: false },
    {
      roleName: "effective collaborator",
      role: "user" as const,
      userId: "collab-user",
      delegated: true,
    },
    { roleName: "reviewer", role: "admin" as const, userId: "reviewer-user", delegated: false },
  ])(
    "shows selected version progress for $roleName through the authorized detail endpoint",
    async ({ role, userId, delegated }) => {
      const pinia = createPinia();
      const auth = useAuthStore(pinia);
      auth.currentUser = { id: userId, role };
      vi.spyOn(auth, "loadCurrentUser").mockResolvedValue();

      const target = {
        ...artifact("v-role", "astrbot_plugin_role"),
        owner_user_id: "owner-user",
        review_status: "scanning",
      };
      const externalReview = {
        ...progressExternalStatus("running"),
        phase: "queued",
        request_state: "active",
        queue_position: 5,
      };
      let detailReads = 0;
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: string | URL | Request) => {
          const raw =
            typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
          const url = new URL(raw, "https://market.example");
          if (url.pathname === "/v1/me/plugins") {
            return Response.json({
              items: [],
              delegated_items: delegated ? [{ id: target.plugin_id, name: target.plugin_id }] : [],
            });
          }
          if (url.pathname === "/v1/me/artifacts") {
            return Response.json({ items: [target] });
          }
          if (url.pathname.startsWith(groupsPath)) return queuePage([queueGroup(1)]);
          if (url.pathname === "/v1/artifacts/v-role/review-context") {
            return Response.json({ artifact: target, decisions: [] });
          }
          if (url.pathname === "/v1/artifacts/v-role") {
            detailReads += 1;
            return Response.json({
              artifact: target,
              external_review: externalReview,
              runs: [],
              findings: [],
              decisions: [],
            });
          }
          return artifactResponse(url.pathname);
        }),
      );

      const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench?artifact=v-role", {
        renderEvidence: true,
      });
      try {
        expect(detailReads).toBeGreaterThanOrEqual(1);
        expect(router.currentRoute.value.query.artifact).toBe("v-role");
        const progress = wrapper.get(".review-progress-card").text();
        expect(progress).toContain("排队中");
        expect(progress).toContain("第 5 位");
        expect(progress).toContain("第 2 次尝试");
        expect(wrapper.text()).not.toContain("静态扫描");
      } finally {
        wrapper.unmount();
        router.options.history.destroy();
      }
    },
  );

  it("silently polls without touching drafts or subresources, then clears evidence and stops on 403", async () => {
    vi.useFakeTimers();
    const pinia = createPinia();
    const auth = useAuthStore(pinia);
    auth.currentUser = { id: "reviewer", role: "admin" };
    vi.spyOn(auth, "loadCurrentUser").mockResolvedValue();

    const artifactStore = useArtifactStore(pinia);
    const workspaceStore = useReviewWorkspaceStore(pinia);
    let reviewStatus = "scanning";
    let revoked = false;
    let detailCalls = 0;
    let subresourceCalls = 0;
    const decision = {
      id: "dec-progress-1",
      artifact_id: "v-life",
      action: "comment",
      from_status: "pending_review",
      to_status: "pending_review",
      reason: "请补充网络调用说明",
      source: "admin",
      input_run_ids: [],
      input_fingerprints: [],
      metadata: {},
      created_at: "2026-07-10T00:02:00Z",
    };
    const currentArtifact = () => ({
      ...artifact("v-life"),
      owner_user_id: "owner-user",
      review_status: reviewStatus,
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request) => {
        const raw =
          typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
        const url = new URL(raw, "https://market.example");
        if (url.pathname.startsWith(groupsPath)) return queuePage([queueGroup(1)]);
        if (url.pathname === "/v1/artifacts/v-life") {
          detailCalls += 1;
          if (revoked) {
            return Response.json(
              { detail: { code: "artifact_forbidden", message: "无权查看该 Artifact" } },
              { status: 403 },
            );
          }
          return Response.json({
            artifact: currentArtifact(),
            external_review: progressExternalStatus(
              reviewStatus === "pending_review" ? "completed" : "running",
            ),
            runs: [],
            findings: [],
            decisions: reviewStatus === "pending_review" ? [decision] : [],
          });
        }
        if (url.pathname.startsWith("/v1/artifacts/v-life/")) {
          subresourceCalls += 1;
          if (revoked) {
            return Response.json(
              { detail: { code: "artifact_forbidden", message: "无权查看" } },
              { status: 403 },
            );
          }
          if (url.pathname === "/v1/artifacts/v-life/review-context") {
            return Response.json({ artifact: currentArtifact(), decisions: [] });
          }
        }
        return artifactResponse(url.pathname);
      }),
    );

    const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench?artifact=v-life", {
      renderEvidence: true,
    });
    let stopLoadingWatch: (() => void) | undefined;
    try {
      await flushPromises();
      expect(wrapper.get(".review-progress-card").text()).toContain("执行中");
      await wrapper.get('[aria-label="版本级审查意见"] textarea').setValue("尚未提交的审查草稿");

      const routeBefore = router.currentRoute.value.fullPath;
      const subresourcesBefore = subresourceCalls;
      let loadingFlickered = false;
      stopLoadingWatch = watch(
        () => artifactStore.loadingDetail,
        (value) => {
          if (value) loadingFlickered = true;
        },
      );

      reviewStatus = "pending_review";
      await vi.advanceTimersByTimeAsync(5_000);
      await flushPromises();

      expect(artifactStore.detail?.artifact.review_status).toBe("pending_review");
      expect(artifactStore.reviewContext?.artifact.review_status).toBe("pending_review");
      expect(artifactStore.selectedArtifact?.review_status).toBe("pending_review");
      expect(
        artifactStore.reviewContext?.decisions.some((item) => item.id === "dec-progress-1"),
      ).toBe(true);
      expect(wrapper.text()).toContain("请补充网络调用说明");
      const progressText = wrapper.get(".review-progress-card").text();
      expect(progressText).toContain("待人工审查");
      expect(progressText).toContain("每 30 秒");
      expect(
        (wrapper.get('[aria-label="版本级审查意见"] textarea').element as HTMLTextAreaElement)
          .value,
      ).toBe("尚未提交的审查草稿");
      expect(loadingFlickered).toBe(false);
      expect(subresourceCalls).toBe(subresourcesBefore);
      expect(router.currentRoute.value.fullPath).toBe(routeBefore);

      const afterManualEntry = detailCalls;
      await vi.advanceTimersByTimeAsync(5_000);
      await flushPromises();
      expect(detailCalls).toBe(afterManualEntry);

      await vi.advanceTimersByTimeAsync(25_000);
      await flushPromises();
      expect(detailCalls).toBe(afterManualEntry + 1);
      expect(subresourceCalls).toBe(subresourcesBefore);

      revoked = true;
      await vi.advanceTimersByTimeAsync(30_000);
      await flushPromises();

      expect(artifactStore.detail).toBeNull();
      expect(artifactStore.reviewContext).toBeNull();
      expect(artifactStore.selectedArtifact).toBeNull();
      expect(workspaceStore.activeArtifactId).toBe("");
      expect(workspaceStore.files).toBeNull();
      expect(workspaceStore.comments).toBeNull();
      expect(wrapper.get(".review-progress-error").text()).toContain("403");
      expect(wrapper.find(".review-progress-card").exists()).toBe(false);
      expect(router.currentRoute.value.fullPath).toBe(routeBefore);

      const afterForbidden = detailCalls;
      await vi.advanceTimersByTimeAsync(60_000);
      document.dispatchEvent(new Event("visibilitychange"));
      await flushPromises();
      expect(detailCalls).toBe(afterForbidden);
    } finally {
      stopLoadingWatch?.();
      vi.useRealTimers();
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it("clears old admin detail immediately on account switch and ignores its late response", async () => {
    const pinia = adminPinia();
    const auth = useAuthStore(pinia);
    const artifactStore = useArtifactStore(pinia);
    const workspaceStore = useReviewWorkspaceStore(pinia);
    const adminArtifact = {
      ...artifact("v-admin"),
      owner_user_id: "reviewer",
      review_status: "scanning",
    };
    const slowPoll = Promise.withResolvers<Response>();
    const nextDetail = Promise.withResolvers<Response>();
    let detailCalls = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request) => {
        const raw =
          typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
        const url = new URL(raw, "https://market.example");
        if (url.pathname.startsWith(groupsPath)) return queuePage([queueGroup(1)]);
        if (url.pathname === "/v1/artifacts/v-admin/review-context") {
          return Response.json({ artifact: adminArtifact, decisions: [] });
        }
        if (url.pathname === "/v1/artifacts/v-admin") {
          detailCalls += 1;
          if (detailCalls === 1) {
            return Response.json({
              artifact: adminArtifact,
              external_review: progressExternalStatus("running"),
              runs: [],
              findings: [],
              decisions: [],
            });
          }
          if (detailCalls === 2) return slowPoll.promise;
          return nextDetail.promise;
        }
        return artifactResponse(url.pathname);
      }),
    );

    const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench?artifact=v-admin", {
      renderEvidence: true,
    });
    try {
      await flushPromises();
      expect(artifactStore.detail?.artifact.id).toBe("v-admin");

      const pendingPoll = artifactStore.loadDetail("v-admin", { silent: true });
      expect(detailCalls).toBe(2);

      auth.currentUser = { id: "member", role: "user" };

      expect(artifactStore.detail).toBeNull();
      expect(artifactStore.reviewContext).toBeNull();
      expect(artifactStore.selectedArtifact).toBeNull();
      expect(artifactStore.items).toEqual([]);
      expect(workspaceStore.activeArtifactId).toBe("");
      expect(workspaceStore.files).toBeNull();

      slowPoll.resolve(
        Response.json({
          artifact: { ...adminArtifact, version: "9.9.9" },
          runs: [],
          findings: [],
          decisions: [],
        }),
      );
      await pendingPoll;
      await flushPromises();

      expect(artifactStore.detail).toBeNull();
      expect(artifactStore.reviewContext?.artifact.version).toBe("1.0.0");

      nextDetail.resolve(
        Response.json({
          artifact: { ...adminArtifact, owner_user_id: "member", version: "1.0.1" },
          runs: [],
          findings: [],
          decisions: [],
        }),
      );
      await flushPromises();
      expect(artifactStore.detail?.artifact.version).toBe("1.0.1");
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });
});

describe("workbench account watch scope", () => {
  it("keeps detail, queue and draft on same-id user replacement and clears on account switch", async () => {
    const pinia = adminPinia();
    const auth = useAuthStore(pinia);
    const artifactStore = useArtifactStore(pinia);
    const workspaceStore = useReviewWorkspaceStore(pinia);
    serveQueue(() => queuePage([queueGroup(1)]));

    const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench?artifact=v-keep", {
      renderEvidence: true,
    });
    try {
      await flushPromises();
      expect(artifactStore.detail?.artifact.id).toBe("v-keep");
      expect(artifactStore.groups?.items).toHaveLength(1);
      await wrapper
        .get('[aria-label="版本级审查意见"] textarea')
        .setValue("同账号对象替换时保留的审查草稿");
      const detailBefore = artifactStore.detail;
      const groupsBefore = artifactStore.groups;
      const epochBefore = auth.authEpoch;

      auth.currentUser = { ...auth.currentUser! };
      await flushPromises();
      await flushPromises();

      expect(auth.authEpoch).toBe(epochBefore);
      expect(artifactStore.detail).toBe(detailBefore);
      expect(artifactStore.groups).toBe(groupsBefore);
      expect(artifactStore.reviewContext?.artifact.id).toBe("v-keep");
      expect(workspaceStore.activeArtifactId).toBe("v-keep");
      expect(
        (wrapper.get('[aria-label="版本级审查意见"] textarea').element as HTMLTextAreaElement)
          .value,
      ).toBe("同账号对象替换时保留的审查草稿");

      auth.currentUser = { id: "member", role: "user" };
      expect(artifactStore.detail).toBeNull();
      expect(artifactStore.reviewContext).toBeNull();
      expect(artifactStore.groups).toBeNull();
      expect(workspaceStore.activeArtifactId).toBe("");
      await flushPromises();
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });

  it.each([
    ["approved", "已记录人工意见并批准，正在排队发布"],
    ["withdrawn", "审查项已撤回，未创建发布任务"],
  ] as const)("shows the %s manual review result", async (expectedStatus, expectedMessage) => {
    const pinia = adminPinia();
    const artifactStore = useArtifactStore(pinia);
    let reviewStatus = "scanning";
    const currentArtifact = () => ({ ...artifact("v-fresh"), review_status: reviewStatus });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string | URL | Request) => {
        const raw =
          typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
        const url = new URL(raw, "https://market.example");
        if (url.pathname.startsWith(groupsPath)) return queuePage([queueGroup(1)]);
        if (url.pathname === "/v1/artifacts/v-fresh/review-context") {
          return Response.json({ artifact: currentArtifact(), decisions: [] });
        }
        if (url.pathname === "/v1/artifacts/v-fresh") {
          return Response.json({
            artifact: currentArtifact(),
            runs: [],
            findings: [],
            decisions: [],
          });
        }
        if (url.pathname === "/v1/admin/artifacts/v-fresh/review-action") {
          return Response.json({ artifact: currentArtifact() });
        }
        if (url.pathname === "/v1/artifacts/v-fresh/history") {
          return Response.json({
            artifact_id: "v-fresh",
            items: [],
            has_more: false,
            next_cursor: null,
          });
        }
        return artifactResponse(url.pathname);
      }),
    );
    const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench?artifact=v-fresh", {
      renderEvidence: true,
    });
    try {
      await flushPromises();
      expect(artifactStore.selectedArtifact?.review_status).toBe("scanning");
      const detailSpy = vi.spyOn(artifactStore, "loadDetail");
      const contextSpy = vi.spyOn(artifactStore, "loadContext");

      reviewStatus = expectedStatus;
      wrapper
        .getComponent(ReviewManualPanel)
        .vm.$emit("action", { action: "manual_approve", reason: "核对通过" });
      await flushPromises();
      await flushPromises();
      expect(document.body.textContent).toContain(expectedMessage);

      expect(detailSpy.mock.calls.filter(([, options]) => options?.fresh)).toHaveLength(1);
      expect(contextSpy.mock.calls.filter(([, options]) => options?.fresh)).toHaveLength(1);
      expect(detailSpy.mock.calls.filter(([, options]) => options?.fresh)[0]).toEqual([
        "v-fresh",
        { fresh: true },
      ]);
      expect(contextSpy.mock.calls.filter(([, options]) => options?.fresh)[0]).toEqual([
        "v-fresh",
        { fresh: true },
      ]);
      expect(artifactStore.selectedArtifact?.review_status).toBe(expectedStatus);
      expect(artifactStore.detail?.artifact.review_status).toBe(expectedStatus);
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });
});
