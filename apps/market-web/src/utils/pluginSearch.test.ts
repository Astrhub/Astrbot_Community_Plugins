import { describe, expect, it } from "vite-plus/test";
import type { Plugin } from "@/types";
import { MAX_QUICK_DESC_CHARS, MAX_SEARCH_QUERY_LENGTH, quickSearchPlugins } from "./pluginSearch";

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

describe("quickSearchPlugins", () => {
  it("matches multi-term space-separated queries across public fields", () => {
    const both = makePlugin({
      id: "both",
      display_name: "课表助手",
      desc: "支持群内自动提醒上课",
    });
    const onlyOne = makePlugin({
      id: "one",
      display_name: "课表查询",
      desc: "查看每日安排",
    });

    const results = quickSearchPlugins([onlyOne, both], "课表 提醒");
    expect(Array.from(results.keys())).toEqual([both]);
  });

  it("scores display_name > name/id > tags > desc and matches public plugin.id", () => {
    const inTitle = makePlugin({ id: "a", display_name: "翻译小助手", desc: "辅助插件" });
    const inId = makePlugin({
      id: "plugin_translate_99",
      name: "astrbot_plugin_generic",
      display_name: "通用工具",
    });
    const inTag = makePlugin({
      id: "c",
      display_name: "日常工具",
      tags: ["翻译"],
      desc: "辅助插件",
    });
    const inDesc = makePlugin({
      id: "d",
      display_name: "文本工具",
      desc: "内置翻译功能",
    });

    const ranked = Array.from(quickSearchPlugins([inDesc, inTag, inTitle], "翻译").entries())
      .sort((left, right) => right[1] - left[1])
      .map(([plugin]) => plugin.id);
    expect(ranked).toEqual(["a", "c", "d"]);

    const idMatches = quickSearchPlugins([inTitle, inId], "plugin_translate_99");
    expect(Array.from(idMatches.keys())).toEqual([inId]);
  });

  it("clips oversized queries and descriptions and ignores owner_user_id and repo URLs", () => {
    const plugin = makePlugin({
      id: "p1",
      display_name: "课表插件",
      desc: `${"简介内容".repeat(120)}尾部秘密词`,
      owner_user_id: "usr_internal_secret_999",
      repo: "https://github.com/secretorg/astrbot_plugin_hiddenurl",
    });

    expect(plugin.desc!.length).toBeGreaterThan(MAX_QUICK_DESC_CHARS);
    expect(quickSearchPlugins([plugin], "尾部秘密词").size).toBe(0);
    expect(quickSearchPlugins([plugin], "usr_internal_secret_999").size).toBe(0);
    expect(quickSearchPlugins([plugin], "hiddenurl").size).toBe(0);
    expect(quickSearchPlugins([plugin], "github").size).toBe(0);

    const longQuery = `${"课表 ".repeat(60)}`;
    expect(longQuery.length).toBeGreaterThan(MAX_SEARCH_QUERY_LENGTH);
    expect(Array.from(quickSearchPlugins([plugin], longQuery).keys())).toEqual([plugin]);
  });
});
