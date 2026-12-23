import { describe, expect, it, vi } from "vite-plus/test";
import {
  parsePluginItem,
  parsePluginListResponse,
  parsePluginSearchResponse,
  parsePluginSubmissionMetadataPreview,
  parsePluginSubmissionReceipt,
} from "./plugin";

describe("plugin schemas", () => {
  it("keeps optional cdn_state and last_error_code fields", () => {
    const parsed = parsePluginItem(
      {
        id: "p1",
        name: "astrbot_plugin_ScoreEcho",
        cdn_state: "blocked",
        last_error_code: "plugin_name_invalid",
      },
      0,
    );
    expect(parsed).toMatchObject({
      name: "astrbot_plugin_ScoreEcho",
      cdn_state: "blocked",
      last_error_code: "plugin_name_invalid",
    });
    expect(parsePluginItem({ id: "p2" }, 0)?.cdn_state).toBeUndefined();
  });
  it("rejects non-objects and records without a valid identifier", () => {
    expect(parsePluginItem(null, 0)).toBeNull();
    expect(parsePluginItem(undefined, 0)).toBeNull();
    expect(parsePluginItem("plugin", 0)).toBeNull();
    expect(parsePluginItem(42, 0)).toBeNull();
    expect(parsePluginItem([], 0)).toBeNull();
    expect(parsePluginItem({}, 0)).toBeNull();
    expect(parsePluginItem({ id: "", name: "   " }, 0)).toBeNull();
    expect(parsePluginItem({ id: 0 }, 0)).toBeNull();
    expect(parsePluginItem({ id: -1 }, 0)).toBeNull();
    expect(parsePluginItem({ id: 1.5 }, 0)).toBeNull();
  });

  it("normalizes known fields and keeps unknown fields for valid items", () => {
    const parsed = parsePluginItem(
      {
        id: 7,
        name: " astrbot_plugin_a ",
        display_name: "天气助手",
        version: "  ",
        logo: null,
        tags: [" ai ", 42, "", "ai", " 工具 "],
        category: "AI Tools",
        stars: 12,
        likes: "8",
        comments_count: Infinity,
        download_count: -3,
        cdn_whitelist: "true",
        repo_provider: "github",
        owner_user_id: 9,
      },
      3,
    );

    expect(parsed).toMatchObject({
      id: 7,
      name: "astrbot_plugin_a",
      display_name: "天气助手",
      version: "1.0.0",
      logo: "",
      tags: ["ai", "工具"],
      category: "ai_context",
      stars: 12,
      likes: 8,
      comments_count: 0,
      download_count: 0,
      cdn_whitelist: false,
      repo_provider: "github",
      owner_user_id: 9,
      list_index: 3,
    });
  });

  it("falls back to the other valid identifier and applies defaults", () => {
    expect(parsePluginItem({ id: "plugin-a" }, 1)).toMatchObject({
      id: "plugin-a",
      name: "plugin-a",
      display_name: "",
      version: "1.0.0",
      logo: "",
      tags: [],
      category: "other",
      stars: 0,
      likes: 0,
      comments_count: 0,
      download_count: 0,
      cdn_whitelist: false,
      list_index: 1,
    });
    expect(parsePluginItem({ name: " astrbot_plugin_b " }, 0)).toMatchObject({
      id: "astrbot_plugin_b",
      name: "astrbot_plugin_b",
    });
    expect(parsePluginItem({ id: "x", name: " y ", cdn_whitelist: true }, 0)).toMatchObject({
      cdn_whitelist: true,
    });
  });

  it("parses array and items-wrapped lists while dropping damaged entries", () => {
    const raw = [
      { id: "p1", name: "astrbot_plugin_one" },
      null,
      {},
      { id: "p2", name: "astrbot_plugin_two" },
    ];

    const fromArray = parsePluginListResponse(raw);
    expect(fromArray).not.toBeNull();
    expect(fromArray?.items.map((item) => item.id)).toEqual(["p1", "p2"]);
    expect(fromArray?.items.map((item) => item.list_index)).toEqual([0, 1]);
    expect(fromArray?.droppedCount).toBe(2);
    expect(fromArray?.totalCount).toBe(4);

    const fromObject = parsePluginListResponse({ items: raw.slice(0, 1) });
    expect(fromObject?.items.map((item) => item.id)).toEqual(["p1"]);
    expect(fromObject?.droppedCount).toBe(0);
    expect(fromObject?.totalCount).toBe(1);
  });

  it("distinguishes an empty list from a fully corrupted or malformed response", () => {
    expect(parsePluginListResponse([])).toEqual({ items: [], droppedCount: 0, totalCount: 0 });
    expect(parsePluginListResponse({ items: [] })).toEqual({
      items: [],
      droppedCount: 0,
      totalCount: 0,
    });
    expect(parsePluginListResponse(null)).toBeNull();
    expect(parsePluginListResponse("plugins")).toBeNull();
    expect(parsePluginListResponse(42)).toBeNull();
    expect(parsePluginListResponse({})).toBeNull();
    expect(parsePluginListResponse({ items: "invalid" })).toBeNull();
    expect(parsePluginListResponse([{}, null])).toBeNull();
  });

  it("warns about dropped entries only in development", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      vi.stubEnv("DEV", true);
      parsePluginListResponse([{ id: "p1", name: "astrbot_plugin_one" }, null]);
      expect(warn).toHaveBeenCalledTimes(1);
      expect(warn.mock.calls[0]?.[1]).toEqual(["items.1"]);

      vi.stubEnv("DEV", false);
      parsePluginListResponse([{ id: "p1", name: "astrbot_plugin_one" }, null]);
      expect(warn).toHaveBeenCalledTimes(1);
    } finally {
      vi.unstubAllEnvs();
      warn.mockRestore();
    }
  });

  it("parses remote search scores and skips malformed entries", () => {
    const scores = parsePluginSearchResponse({
      query: "天气",
      total: 6,
      items: [
        { id: "p1", score: 7.5 },
        { id: 3, score: 0 },
        { id: "  p2 ", score: "bad" },
        { id: "", score: 1 },
        { id: "p3" },
        { id: "p4", score: Infinity },
        null,
        { id: "p1", score: 2 },
      ],
    });

    expect(scores).not.toBeNull();
    expect(Array.from(scores?.entries() ?? [])).toEqual([
      ["p1", 2],
      ["3", 0],
    ]);
    expect(parsePluginSearchResponse({ items: [] })).toEqual(new Map());
    expect(parsePluginSearchResponse(null)).toBeNull();
    expect(parsePluginSearchResponse([])).toBeNull();
    expect(parsePluginSearchResponse({ items: null })).toBeNull();
    expect(parsePluginSearchResponse({ items: [{ id: "p1" }, null] })).toBeNull();
  });
});

describe("plugin submission responses", () => {
  it("normalizes metadata previews and keeps extension fields", () => {
    expect(
      parsePluginSubmissionMetadataPreview({
        repo: " https://github.com/alice/astrbot_plugin_demo ",
        name: "astrbot_plugin_demo",
        desc: "有效简介",
        author: " Alice ",
        category: "Productivity",
        tags: ["a", "b", "a", " b ", ""],
        stars: 12,
      }),
    ).toEqual({
      repo: "https://github.com/alice/astrbot_plugin_demo",
      name: "astrbot_plugin_demo",
      desc: "有效简介",
      author: "Alice",
      category: "productivity",
      tags: ["a", "b"],
      stars: 12,
    });
    expect(parsePluginSubmissionMetadataPreview({ repo: "https://github.com/a/b" })).toEqual({
      repo: "https://github.com/a/b",
      tags: [],
    });
  });

  it("rejects metadata previews without a repository address", () => {
    expect(parsePluginSubmissionMetadataPreview({ name: "astrbot_plugin_demo" })).toBeNull();
    expect(parsePluginSubmissionMetadataPreview({ repo: "   " })).toBeNull();
    expect(parsePluginSubmissionMetadataPreview([])).toBeNull();
    expect(parsePluginSubmissionMetadataPreview(null)).toBeNull();
  });

  it("requires a valid id in submission receipts and keeps the other fields", () => {
    expect(parsePluginSubmissionReceipt({ id: 7, status: "listed", cdn_enabled: false })).toEqual({
      id: 7,
      status: "listed",
      cdn_enabled: false,
    });
    expect(parsePluginSubmissionReceipt({ id: "sub-1", status: null })).toMatchObject({
      id: "sub-1",
      status: "",
    });
    expect(parsePluginSubmissionReceipt({ status: "listed" })).toBeNull();
    expect(parsePluginSubmissionReceipt({ id: "" })).toBeNull();
    expect(parsePluginSubmissionReceipt({ id: 0 })).toBeNull();
    expect(parsePluginSubmissionReceipt(null)).toBeNull();
    expect(parsePluginSubmissionReceipt([{ id: 1 }])).toBeNull();
  });
});
