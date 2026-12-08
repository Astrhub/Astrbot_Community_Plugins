// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import type { Plugin } from "../types";
import { usePluginStore } from "./plugins";

describe("plugin search and category filtering", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("preserves an explicit display name even if it equals desc and leaves missing names empty", async () => {
    setActivePinia(createPinia());
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          items: [
            { id: "a", name: "astrbot_plugin_a", display_name: "真实名称", desc: "真实名称" },
            { id: "b", name: "astrbot_plugin_b", desc: "描述" },
          ],
        }),
      }),
    );
    const store = usePluginStore();
    await store.loadPlugins();
    expect(store.plugins.map((plugin) => plugin.display_name)).toEqual(["真实名称", ""]);
  });

  it("always lists all 10 official categories including empty ones", () => {
    setActivePinia(createPinia());
    const store = usePluginStore();
    store.plugins = [
      {
        id: "util-1",
        name: "astrbot_plugin_util",
        display_name: "工具",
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

    expect(store.categoryOptions).toHaveLength(11);
    expect(store.categoryOptions[0]).toEqual({ label: "全部", value: "all", count: 1 });
    expect(store.categoryOptions.find((item) => item.value === "utility")?.count).toBe(1);
    expect(store.categoryOptions.find((item) => item.value === "game")?.count).toBe(0);
    expect(store.categoryOptions.find((item) => item.value === "other")?.count).toBe(0);
  });

  it("keeps relevance descending in default sort regardless of sortDirection and merges remote BM25 results", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        query: "画图",
        total: 2,
        items: [
          { id: "synonym-hit", score: 7.5 },
          { id: "title-hit", score: 5.2 },
        ],
      }),
    });
    vi.stubGlobal("fetch", fetchMock);

    setActivePinia(createPinia());
    const store = usePluginStore();
    store.plugins = [
      {
        id: "desc-hit",
        name: "astrbot_plugin_desc",
        display_name: "辅助插件",
        version: "1.0.0",
        logo: "",
        desc: "内置画图模块",
        tags: [],
        category: "utility",
        stars: 0,
        likes: 0,
        comments_count: 0,
        list_index: 0,
      },
      {
        id: "synonym-hit",
        name: "astrbot_plugin_sd",
        display_name: "Stable Diffusion 生图",
        version: "1.0.0",
        logo: "",
        desc: "文生图工具",
        tags: ["ai"],
        category: "media",
        stars: 10,
        likes: 0,
        comments_count: 0,
        list_index: 1,
      },
      {
        id: "title-hit",
        name: "astrbot_plugin_draw",
        display_name: "画图工具",
        version: "1.0.0",
        logo: "",
        desc: "快速绘图",
        tags: ["画图"],
        category: "media",
        stars: 2,
        likes: 0,
        comments_count: 0,
        list_index: 2,
      },
    ];

    store.sortDirection = "desc";
    store.searchQuery = "画图";

    expect(store.filteredPlugins.map((plugin) => plugin.id)).toEqual(["title-hit", "desc-hit"]);
    expect(store.isServerSearching).toBe(true);

    await vi.advanceTimersByTimeAsync(200);
    vi.runAllTicks();

    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/v1/plugins/search?q=%E7%94%BB%E5%9B%BE"),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(store.isServerSearching).toBe(false);
    expect(store.filteredPlugins.map((plugin) => plugin.id)).toEqual(["synonym-hit", "title-hit"]);

    store.resetPluginFilters();
  });

  it("keeps local quick-search fallback when remote BM25 search fails and ignores stale responses", async () => {
    vi.useFakeTimers();
    let resolveStale: ((value: unknown) => void) | undefined;
    const fetchMock = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveStale = resolve;
          }),
      )
      .mockRejectedValueOnce(new Error("network offline"));
    vi.stubGlobal("fetch", fetchMock);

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
      {
        id: "p2",
        name: "astrbot_plugin_notes",
        display_name: "课堂笔记",
        version: "1.0.0",
        logo: "",
        tags: ["效率"],
        category: "productivity",
        stars: 0,
        likes: 0,
        comments_count: 0,
        list_index: 1,
      },
    ];

    const staleCall = store.searchPluginsRemote("课表", { immediate: true });
    store.searchQuery = "课堂";
    await vi.advanceTimersByTimeAsync(200);
    vi.runAllTicks();

    resolveStale?.({
      ok: true,
      json: async () => ({ query: "课表", total: 1, items: [{ id: "p1", score: 9 }] }),
    });
    await staleCall;

    expect(store.isServerSearching).toBe(false);
    expect(store.filteredPlugins.map((plugin) => plugin.id)).toEqual(["p2"]);

    store.resetPluginFilters();
  });

  it("does not match internal owner_user_id during public plugin search", () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ items: [] }) }),
    );

    setActivePinia(createPinia());
    const store = usePluginStore();
    store.plugins = [
      {
        id: "p1",
        name: "astrbot_plugin_weather",
        display_name: "天气查询",
        version: "1.0.0",
        logo: "",
        author: "Alice",
        owner_username: "alice",
        owner_user_id: "usr_internal_secret_999",
        tags: ["工具"],
        category: "utility",
        stars: 0,
        likes: 0,
        comments_count: 0,
        list_index: 0,
      } as Plugin,
    ];
    store.searchQuery = "usr_internal_secret_999";
    expect(store.filteredPlugins).toHaveLength(0);
    store.searchQuery = "alice";
    expect(store.filteredPlugins).toHaveLength(1);

    store.resetPluginFilters();
  });

  it("reuses HTTP cache for default loadPlugins and reloads cache when force is true", async () => {
    setActivePinia(createPinia());
    const fetchMock = vi.fn().mockImplementation(async () => ({
      ok: true,
      json: async () => ({ items: [] }),
    }));
    vi.stubGlobal("fetch", fetchMock);
    const store = usePluginStore();
    await store.loadPlugins();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]?.[1]).toBeUndefined();

    await store.loadPlugins({ force: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1]?.[1]).toEqual({ cache: "reload" });
  });

  it("does not coalesce a forced refresh with an in-flight load and ignores stale responses", async () => {
    setActivePinia(createPinia());
    let resolveInitial: ((value: unknown) => void) | undefined;
    let resolveForced: ((value: unknown) => void) | undefined;
    const fetchMock = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveInitial = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveForced = resolve;
          }),
      );
    vi.stubGlobal("fetch", fetchMock);
    const store = usePluginStore();
    const initialLoad = store.loadPlugins();
    const coalescedLoad = store.loadPlugins();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    const forcedLoad = store.loadPlugins({ force: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1]?.[1]).toEqual({ cache: "reload" });

    resolveForced?.({
      ok: true,
      json: async () => ({
        items: [{ id: "fresh", name: "astrbot_plugin_fresh", display_name: "新插件" }],
      }),
    });
    await forcedLoad;
    expect(store.plugins.map((plugin) => plugin.id)).toEqual(["fresh"]);
    expect(store.isLoading).toBe(false);

    resolveInitial?.({
      ok: true,
      json: async () => ({
        items: [{ id: "stale", name: "astrbot_plugin_stale", display_name: "旧插件" }],
      }),
    });
    await Promise.all([initialLoad, coalescedLoad]);
    expect(store.plugins.map((plugin) => plugin.id)).toEqual(["fresh"]);
    expect(store.isLoading).toBe(false);
  });
});
