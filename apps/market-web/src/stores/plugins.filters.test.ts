// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { describe, expect, it, vi } from "vite-plus/test";
import type { Plugin } from "../types";
import { usePluginStore } from "./plugins";

describe("plugin search and category filtering", () => {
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
    try {
      const store = usePluginStore();
      await store.loadPlugins();
      expect(store.plugins.map((plugin) => plugin.display_name)).toEqual(["真实名称", ""]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("matches tags in BM25 search and ranks higher-relevance hits first", () => {
    setActivePinia(createPinia());
    const store = usePluginStore();
    store.plugins = [
      {
        id: "desc-only",
        name: "astrbot_plugin_helper",
        display_name: "日常助手",
        version: "1.0.0",
        logo: "",
        desc: "包含一些绘图说明文字",
        tags: [],
        category: "utility",
        stars: 50,
        likes: 0,
        comments_count: 0,
        list_index: 0,
      },
      {
        id: "tag-hit",
        name: "astrbot_plugin_palette",
        display_name: "调色盘",
        version: "1.0.0",
        logo: "",
        desc: "辅助插件",
        tags: ["绘图"],
        category: "media",
        stars: 1,
        likes: 0,
        comments_count: 0,
        list_index: 1,
      },
      {
        id: "title-hit",
        name: "astrbot_plugin_draw",
        display_name: "绘图工坊",
        version: "1.0.0",
        logo: "",
        desc: "辅助插件",
        tags: ["绘图"],
        category: "media",
        stars: 2,
        likes: 0,
        comments_count: 0,
        list_index: 2,
      },
    ];

    store.searchQuery = "绘图";
    expect(store.filteredPlugins.map((plugin) => plugin.id)).toEqual([
      "title-hit",
      "tag-hit",
      "desc-only",
    ]);

    store.searchQuery = "画图";
    expect(store.filteredPlugins.map((plugin) => plugin.id)).toEqual([
      "title-hit",
      "tag-hit",
      "desc-only",
    ]);
  });

  it("filters by official category, resets page, and combines with multi-term BM25 search", () => {
    setActivePinia(createPinia());
    const store = usePluginStore();
    store.plugins = [
      {
        id: "util-weather",
        name: "astrbot_plugin_weather",
        display_name: "天气预报",
        version: "1.0.0",
        logo: "",
        desc: "支持群聊定时播报天气",
        tags: ["天气"],
        category: "utility",
        stars: 10,
        likes: 0,
        comments_count: 0,
        list_index: 0,
      },
      {
        id: "media-weather",
        name: "astrbot_plugin_weather_card",
        display_name: "天气卡片",
        version: "1.0.0",
        logo: "",
        desc: "生成天气图片卡片",
        tags: ["天气"],
        category: "media",
        stars: 20,
        likes: 0,
        comments_count: 0,
        list_index: 1,
      },
    ];

    expect(store.categoryOptions).toEqual([
      { label: "全部", value: "all", count: 2 },
      { label: "实用工具", value: "utility", count: 1 },
      { label: "媒体", value: "media", count: 1 },
    ]);

    store.currentPage = 3;
    store.setSelectedCategory("utility");
    expect(store.currentPage).toBe(1);
    store.searchQuery = "天气 播报";
    expect(store.filteredPlugins.map((plugin) => plugin.id)).toEqual(["util-weather"]);

    store.setSelectedCategory("all");
    expect(store.filteredPlugins.map((plugin) => plugin.id)).toEqual([
      "util-weather",
      "media-weather",
    ]);
  });
  it("does not match internal owner_user_id during public plugin search", () => {
    setActivePinia(createPinia());
    const store = usePluginStore();
    store.plugins = [
      {
        id: "p1",
        name: "astrbot_plugin_weather",
        display_name: "天气查询",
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
  });

  it("reuses HTTP cache for default loadPlugins and reloads cache when force is true", async () => {
    setActivePinia(createPinia());
    const fetchMock = vi.fn().mockImplementation(async () => ({
      ok: true,
      json: async () => ({ items: [] }),
    }));
    vi.stubGlobal("fetch", fetchMock);
    try {
      const store = usePluginStore();
      await store.loadPlugins();
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(fetchMock.mock.calls[0]?.[1]).toBeUndefined();

      await store.loadPlugins({ force: true });
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(fetchMock.mock.calls[1]?.[1]).toEqual({ cache: "reload" });
    } finally {
      vi.unstubAllGlobals();
    }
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
    try {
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
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
