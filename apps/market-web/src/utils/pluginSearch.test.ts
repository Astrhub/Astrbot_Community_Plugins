import { describe, expect, it } from "vite-plus/test";
import type { Plugin } from "@/types";
import { createPluginSearchIndex, tokenizeDocumentText, tokenizeQueryClause } from "./pluginSearch";

function makePlugin(overrides: Partial<Plugin> & { id: string }): Plugin {
  return {
    name: `astrbot_plugin_${overrides.id}`,
    display_name: overrides.id,
    version: "1.0.0",
    logo: "",
    desc: "",
    short_desc: "",
    author: "dev",
    repo: "https://github.com/dev/repo",
    tags: [],
    category: "other",
    stars: 0,
    likes: 0,
    comments_count: 0,
    list_index: 0,
    ...overrides,
  };
}

describe("pluginSearch", () => {
  it("matches Chinese compound words without splitting multi-char queries into unigram noise", () => {
    const weather = makePlugin({ id: "weather", display_name: "天气预报助手" });
    const unrelated = makePlugin({ id: "mood", display_name: "今天生气了" });
    const index = createPluginSearchIndex([weather, unrelated]);

    const results = index.search("天气");
    expect(Array.from(results.keys())).toEqual([weather]);
    expect(tokenizeQueryClause("天气")).not.toContain("天");
    expect(tokenizeQueryClause("天")).toEqual(["天"]);
    expect(tokenizeDocumentText("天气预报").terms).toContain("天气");
  });

  it("supports single-character Chinese queries", () => {
    const poem = makePlugin({ id: "poem", display_name: "每日诗句" });
    const other = makePlugin({ id: "calc", display_name: "计算器" });
    const index = createPluginSearchIndex([poem, other]);

    const results = index.search("诗");
    expect(Array.from(results.keys())).toEqual([poem]);
  });

  it("matches multi-term space-separated queries and ranks full matches highest", () => {
    const both = makePlugin({
      id: "both",
      display_name: "群管助手",
      desc: "自动清理刷屏消息并禁言",
    });
    const onlyOne = makePlugin({
      id: "one",
      display_name: "天气推送",
      desc: "支持群内自动播报天气",
    });
    const index = createPluginSearchIndex([onlyOne, both]);

    const ranked = Array.from(index.search("群管 自动").entries())
      .sort((a, b) => b[1] - a[1])
      .map(([plugin]) => plugin.id);

    expect(ranked[0]).toBe("both");
    expect(ranked).toContain("one");
  });

  it("ranks display_name > tags > desc by field weight", () => {
    const inTitle = makePlugin({ id: "title", display_name: "翻译小助手", desc: "辅助插件" });
    const inTag = makePlugin({
      id: "tag",
      display_name: "通用工具",
      tags: ["翻译"],
      desc: "辅助插件",
    });
    const inDesc = makePlugin({
      id: "desc",
      display_name: "日常工具",
      desc: "内置翻译功能用于转换语种",
    });
    const index = createPluginSearchIndex([inDesc, inTag, inTitle]);

    const ranked = Array.from(index.search("翻译").entries())
      .sort((a, b) => b[1] - a[1])
      .map(([plugin]) => plugin.id);

    expect(ranked).toEqual(["title", "tag", "desc"]);
  });

  it("supports English prefix matching and ranks exact hits higher", () => {
    const exact = makePlugin({ id: "exact", display_name: "Trans Tool", name: "astrbot_trans" });
    const prefixed = makePlugin({
      id: "prefixed",
      display_name: "Translator",
      desc: "Translate text messages",
    });
    const index = createPluginSearchIndex([prefixed, exact]);

    const scores = index.search("trans");
    expect(scores.has(exact)).toBe(true);
    expect(scores.has(prefixed)).toBe(true);
    expect((scores.get(exact) || 0) > (scores.get(prefixed) || 0)).toBe(true);
  });

  it("expands community synonyms while preferring direct hits over synonym-only hits", () => {
    const direct = makePlugin({ id: "direct", display_name: "AI 画图生成器" });
    const synonym = makePlugin({ id: "synonym", display_name: "Stable Diffusion 生图插件" });
    const index = createPluginSearchIndex([synonym, direct]);

    const scores = index.search("画图");
    expect(scores.has(direct)).toBe(true);
    expect(scores.has(synonym)).toBe(true);
    expect((scores.get(direct) || 0) > (scores.get(synonym) || 0)).toBe(true);
  });

  it("keeps positive BM25 scores when corpus has only one plugin", () => {
    const single = makePlugin({ id: "single", display_name: "唯一天气插件" });
    const index = createPluginSearchIndex([single]);

    const scores = index.search("天气");
    expect(scores.get(single)).toBeGreaterThan(0);
  });

  it("never matches internal owner_user_id or repo URL noise", () => {
    const plugin = makePlugin({
      id: "p1",
      display_name: "天气插件",
      owner_user_id: "usr_internal_secret_999",
      repo: "https://github.com/secretorg/astrbot_plugin_hiddenurl",
    });
    const index = createPluginSearchIndex([plugin]);

    expect(index.search("usr_internal_secret_999").size).toBe(0);
    expect(index.search("hiddenurl").size).toBe(0);
    expect(index.search("github").size).toBe(0);
  });
});
