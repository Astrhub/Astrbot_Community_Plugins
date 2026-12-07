// @vitest-environment jsdom

import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, type Pinia } from "pinia";
import { NMessageProvider } from "naive-ui";
import { createMemoryHistory, createRouter, RouterView } from "vue-router";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { usePluginStore } from "@/stores/plugins";
import { useArtifactStore } from "@/stores/artifacts";
import PluginWorkbench from "./PluginWorkbench.vue";

async function openWorkbench(pinia: Pinia, path: string) {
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
          PluginReviewWorkspace: {
            template: '<div><slot name="header" /><slot name="sidebar" /></div>',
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

function adminPinia() {
  const pinia = createPinia();
  const plugins = usePluginStore(pinia);
  plugins.currentUser = { id: "reviewer", role: "admin" };
  vi.spyOn(plugins, "loadCurrentUser").mockResolvedValue();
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
    const artifact = url.pathname.match(/^\/v1\/artifacts\/([^/]+)(?:\/review-context)?$/);
    if (artifact) {
      return Response.json({
        artifact: { id: artifact[1] },
        runs: [],
        findings: [],
        decisions: [],
      });
    }
    return queuePage([]);
  });
  return requests;
}

afterEach(() => vi.unstubAllGlobals());

describe("workbench navigation", () => {
  it.each(["identity", "author plugins"])("stops after leaving during %s", async (phase) => {
    const pinia = createPinia();
    const plugins = usePluginStore(pinia);
    const artifacts = useArtifactStore(pinia);
    const pending = Promise.withResolvers<void>();
    vi.spyOn(plugins, "loadCurrentUser").mockImplementation(async () => {
      if (phase === "identity") await pending.promise;
      plugins.currentUser = { id: "owner" };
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

  it.each(["files", "diff"])("keeps a pending %s selection across queue changes", async (view) => {
    const pinia = createPinia();
    const plugins = usePluginStore(pinia);
    plugins.currentUser = { id: "reviewer", role: "admin" };
    vi.spyOn(plugins, "loadCurrentUser").mockResolvedValue();
    const pending = Promise.withResolvers<Response>();
    const empty = { items: [], limit: 20, offset: 0, has_more: false, tree_sha256: "tree" };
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
      if (pathname === "/v1/artifacts/v" || pathname.endsWith("/review-context")) {
        return Response.json({ artifact: { id: "v" }, runs: [], findings: [], decisions: [] });
      }
      return Response.json(empty);
    });
    const { router, wrapper } = await openWorkbench(pinia, "/plugin-workbench?artifact=v");
    try {
      await router.replace({ query: { artifact: "v", view } });
      await flushPromises();
      expect(reads).toBe(2);
      await router.replace({ query: { artifact: "v", view, status: "all", page: "2" } });
      await flushPromises();
      pending.resolve(
        Response.json({ ...empty, items: [{ id: "target", current_file_id: "file" }] }),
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
      return queuePage([{ id: offset === 20 ? "last" : "v21" }], offset, offset === 0);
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
      return queuePage([{ id: "last" }], offset);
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
      files.resolve(Response.json({ items: [{ id: "first-file" }] }));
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
