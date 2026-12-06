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
          PluginReviewWorkspace: { template: '<div><slot name="header" /></div>' },
          ThemeModeButton: true,
        },
      },
    },
  );
  await flushPromises();
  return { router, wrapper };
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
      const { pathname } = new URL(input, "https://market.example");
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
        [view === "files" ? "file" : "diff"]: "target",
      });
    } finally {
      wrapper.unmount();
      router.options.history.destroy();
    }
  });
});
