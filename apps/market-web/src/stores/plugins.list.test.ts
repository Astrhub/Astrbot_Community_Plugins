// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { useAuthStore } from "./auth";
import { usePluginStore } from "./plugins";

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "content-type": "application/json" },
  });
}

describe("plugin list response handling", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("shows the maintenance message and retry interval for all CDN intake actions", async () => {
    setActivePinia(createPinia());
    const store = usePluginStore();
    vi.stubGlobal("fetch", async () =>
      Response.json(
        { code: "artifact_review_maintenance", message: "审查服务维护中" },
        { status: 503, headers: { "Retry-After": "300" } },
      ),
    );
    for (const action of [
      () => store.submitPlugin({ cdn_enabled: true }),
      () => store.updatePluginCdn("p", true),
      () => store.refreshPluginGithubMetadata("p"),
      () => store.refreshAdminPluginGithubMetadata("p"),
    ]) {
      await expect(action()).rejects.toThrow("审查服务维护中，请在 300 秒后重试");
    }
  });

  it("discards delegated plugins and late portfolio replies after logout", async () => {
    setActivePinia(createPinia());
    const auth = useAuthStore();
    const store = usePluginStore();
    const late = Promise.withResolvers<Response>();
    const portfolio = { items: [], delegated_items: [{ id: "p1", name: "astrbot_plugin_one" }] };
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce(jsonResponse(portfolio))
        .mockReturnValueOnce(late.promise)
        .mockResolvedValue(jsonResponse({})),
    );
    await store.loadMyPlugins();
    expect(store.myDelegatedPlugins).toHaveLength(1);
    const pending = store.loadMyPlugins();
    await auth.logout();
    expect(store.myDelegatedPlugins).toEqual([]);
    late.resolve(jsonResponse(portfolio));
    await expect(pending).rejects.toThrow("登录状态已变化");
    expect(store.myDelegatedPlugins).toEqual([]);
  });

  it("keeps valid plugins when part of the list is damaged", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        jsonResponse({
          items: [
            { id: "p1", name: "astrbot_plugin_one" },
            null,
            {},
            { id: "p2", name: "astrbot_plugin_two" },
          ],
        }),
      ),
    );
    setActivePinia(createPinia());
    const store = usePluginStore();

    const result = await store.loadPlugins();

    expect(result.map((plugin) => plugin.id)).toEqual(["p1", "p2"]);
    expect(result.map((plugin) => plugin.list_index)).toEqual([0, 1]);
    expect(store.pluginsError).toBe("");
    expect(store.isLoading).toBe(false);
  });

  it("treats an empty list as available data", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({ items: [] })));
    setActivePinia(createPinia());
    const store = usePluginStore();

    await store.loadPlugins();

    expect(store.plugins).toEqual([]);
    expect(store.pluginsError).toBe("");
    expect(store.isLoading).toBe(false);
  });

  it("reports an error when all records or the response shape are invalid", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({ items: [{}, null] })));
    setActivePinia(createPinia());
    const store = usePluginStore();

    await store.loadPlugins();

    expect(store.plugins).toEqual([]);
    expect(store.pluginsError).toBe("加载插件列表失败，请稍后重试");
    expect(store.isLoading).toBe(false);

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({ items: "invalid" })));
    setActivePinia(createPinia());
    const secondStore = usePluginStore();
    await secondStore.loadPlugins();
    expect(secondStore.pluginsError).toBe("加载插件列表失败，请稍后重试");
  });

  it("keeps the previously loaded plugins when a forced refresh fails", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse({ items: [{ id: "old", name: "astrbot_plugin_old" }] }))
      .mockRejectedValueOnce(new Error("network offline"))
      .mockResolvedValueOnce(jsonResponse({ items: [{ id: "new", name: "astrbot_plugin_new" }] }));
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    const store = usePluginStore();

    await store.loadPlugins();
    expect(store.plugins.map((plugin) => plugin.id)).toEqual(["old"]);

    await store.loadPlugins({ force: true });
    expect(store.plugins.map((plugin) => plugin.id)).toEqual(["old"]);
    expect(store.pluginsError).toBe("加载插件列表失败，请稍后重试");

    await store.loadPlugins({ force: true });
    expect(store.plugins.map((plugin) => plugin.id)).toEqual(["new"]);
    expect(store.pluginsError).toBe("");
  });

  it("falls back to local quick search when the remote response shape is invalid", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({ items: "invalid" })));
    setActivePinia(createPinia());
    const store = usePluginStore();
    store.plugins = [
      {
        id: "p1",
        name: "astrbot_plugin_schedule",
        display_name: "课表查询",
        version: "1.0.0",
        logo: "",
        tags: ["校园"],
        category: "utility",
        stars: 0,
        likes: 0,
        comments_count: 0,
        list_index: 0,
      },
    ];

    store.searchQuery = "课表";
    await vi.advanceTimersByTimeAsync(200);
    vi.runAllTicks();

    expect(store.isServerSearching).toBe(false);
    expect(store.filteredPlugins.map((plugin) => plugin.id)).toEqual(["p1"]);
    store.resetPluginFilters();
  });

  it("filters damaged entries from the personal plugin portfolio and rejects missing items", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(
        jsonResponse({
          items: [{ id: "mine", name: "astrbot_plugin_mine" }, null, {}],
          delegated_items: [{}, { id: "shared", name: "astrbot_plugin_shared" }],
        }),
      ),
    );
    setActivePinia(createPinia());
    const store = usePluginStore();

    const portfolio = await store.loadMyPluginPortfolio();
    expect(portfolio.items.map((plugin) => plugin.id)).toEqual(["mine"]);
    expect(portfolio.delegated_items.map((plugin) => plugin.id)).toEqual(["shared"]);

    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(jsonResponse({ items: "invalid" })));
    await expect(store.loadMyPluginPortfolio()).rejects.toThrow("我的插件列表响应异常");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(jsonResponse({ items: [null, {}] })));
    await expect(store.loadMyPluginPortfolio()).rejects.toThrow("我的插件列表响应异常");
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(jsonResponse({ items: [], delegated_items: "invalid" })),
    );
    await expect(store.loadMyPluginPortfolio()).rejects.toThrow("我的插件列表响应异常");

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(
        jsonResponse({
          items: [{ id: "mine", name: "astrbot_plugin_mine" }],
          delegated_items: [null],
        }),
      ),
    );
    const degraded = await store.loadMyPluginPortfolio();
    expect(degraded.items.map((plugin) => plugin.id)).toEqual(["mine"]);
    expect(degraded.delegated_items).toEqual([]);
  });

  it("skips damaged submissions when loading the admin plugin list", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(
        jsonResponse({
          items: [
            {
              id: "sub-1",
              plugin_id: "p1",
              payload: { name: "astrbot_plugin_ok" },
              status: "pending",
            },
            { id: "sub-2", plugin_id: "", payload: {} },
            null,
          ],
        }),
      ),
    );
    setActivePinia(createPinia());
    const store = usePluginStore();

    const plugins = await store.loadAdminPlugins();
    expect(plugins.map((plugin) => plugin.id)).toEqual(["p1"]);
    expect(plugins[0]?.name).toBe("astrbot_plugin_ok");
  });

  it("surfaces malformed admin list responses instead of showing an empty list", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(jsonResponse({ items: "invalid" })));
    setActivePinia(createPinia());
    await expect(usePluginStore().loadAdminPlugins()).rejects.toThrow("插件审核列表响应异常");

    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(jsonResponse({ items: [null] })));
    setActivePinia(createPinia());
    await expect(usePluginStore().loadAdminPlugins()).rejects.toThrow("插件审核列表响应异常");
  });
});

describe("plugin submission response handling", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("normalizes metadata previews and keeps extension fields", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        jsonResponse({
          repo: "https://github.com/alice/astrbot_plugin_demo",
          name: "astrbot_plugin_demo",
          category: "Productivity",
          tags: ["a", "a", " b "],
          stars: 12,
        }),
      ),
    );
    setActivePinia(createPinia());
    const store = usePluginStore();

    await expect(
      store.fetchPluginSubmissionMetadata("https://github.com/alice/astrbot_plugin_demo"),
    ).resolves.toEqual({
      repo: "https://github.com/alice/astrbot_plugin_demo",
      name: "astrbot_plugin_demo",
      category: "productivity",
      tags: ["a", "b"],
      stars: 12,
    });
  });

  it("rejects malformed metadata previews and receipts without an id", async () => {
    setActivePinia(createPinia());
    const store = usePluginStore();
    const repo = "https://github.com/alice/astrbot_plugin_demo";

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(jsonResponse({ name: "astrbot_plugin_demo" })),
    );
    await expect(store.fetchPluginSubmissionMetadata(repo)).rejects.toThrow(
      "服务器返回的元数据预览异常，请重试",
    );

    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(jsonResponse({ status: "listed" })));
    await expect(store.submitPlugin({ repo })).rejects.toThrow(
      "服务器未返回提交结果，请刷新插件列表核对",
    );

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(jsonResponse({ id: 7, status: "listed" })),
    );
    await expect(store.submitPlugin({ repo })).resolves.toMatchObject({ id: 7, status: "listed" });
  });
});
