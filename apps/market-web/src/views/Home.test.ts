// @vitest-environment jsdom
import { flushPromises, shallowMount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import Home from "./Home.vue";
import { usePluginStore } from "../stores/plugins";

vi.mock("@/composables/useSeo", () => ({
  useSeo: vi.fn(),
  useSeoContext: () => ({
    brandName: { value: "Astrhub 插件市场" },
    absoluteSiteUrl: (path: string) => `https://market.example${path}`,
  }),
}));

vi.mock("@/composables/usePluginLogoPreload", () => ({
  usePluginLogoPreload: vi.fn(),
}));

vi.mock("naive-ui", async (original) => ({
  ...(await original<typeof import("naive-ui")>()),
  useMessage: () => ({ success: vi.fn(), error: vi.fn() }),
}));

function jsonResponse(payload: unknown): Response {
  return new Response(JSON.stringify(payload), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

async function createTestRouter() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/", component: { template: "<div />" } },
      { path: "/submit", component: { template: "<div />" } },
      { path: "/plugin/:id", component: { template: "<div />" } },
      { path: "/author/:username", component: { template: "<div />" } },
    ],
  });
  await router.push("/");
  await router.isReady();
  return router;
}

describe("Home plugin list states", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("shows an error state on first-load failure and retries with a forced reload", async () => {
    const fetchMock = vi
      .fn()
      .mockRejectedValueOnce(new Error("network offline"))
      .mockResolvedValueOnce(jsonResponse({ items: [] }));
    vi.stubGlobal("fetch", fetchMock);
    const pinia = createPinia();
    setActivePinia(pinia);
    const router = await createTestRouter();
    const wrapper = shallowMount(Home, { global: { plugins: [pinia, router] } });
    await flushPromises();

    expect(wrapper.text()).toContain("插件列表加载失败");
    expect(wrapper.text()).toContain("加载插件列表失败，请稍后重试");
    expect(wrapper.text()).not.toContain("当前没有可用的插件数据");

    const retryButton = wrapper.get(".retry-button");
    expect(retryButton.attributes("disabled")).toBeUndefined();
    void retryButton.trigger("click");
    expect(usePluginStore(pinia).isLoading).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await flushPromises();
    expect(fetchMock.mock.calls[1]?.[1]).toEqual({ cache: "reload" });

    expect(wrapper.text()).toContain("当前没有可用的插件数据");
    expect(wrapper.find(".plugins-error-banner").exists()).toBe(false);
    wrapper.unmount();
  });

  it("keeps the loaded plugins visible with a retry banner when a refresh fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("network offline")));
    const pinia = createPinia();
    setActivePinia(pinia);
    const store = usePluginStore();
    store.plugins = [
      {
        id: "p1",
        name: "astrbot_plugin_one",
        display_name: "插件一",
        version: "1.0.0",
        logo: "",
        tags: [],
        category: "utility",
        stars: 0,
        likes: 0,
        comments_count: 0,
        list_index: 0,
      },
    ];
    const router = await createTestRouter();
    const wrapper = shallowMount(Home, { global: { plugins: [pinia, router] } });
    await flushPromises();

    expect(store.plugins.map((plugin) => plugin.id)).toEqual(["p1"]);
    expect(wrapper.find(".plugins-error-banner").exists()).toBe(true);
    expect(wrapper.find(".plugins-error-banner").text()).toContain("加载插件列表失败，请稍后重试");
    expect(wrapper.text()).not.toContain("当前没有可用的插件数据");
    wrapper.unmount();
  });

  it("shows the empty state for a valid empty list", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({ items: [] })));
    const pinia = createPinia();
    setActivePinia(pinia);
    const router = await createTestRouter();
    const wrapper = shallowMount(Home, { global: { plugins: [pinia, router] } });
    await flushPromises();

    expect(wrapper.text()).toContain("当前没有可用的插件数据");
    expect(wrapper.find(".plugins-error-banner").exists()).toBe(false);
    wrapper.unmount();
  });
});
