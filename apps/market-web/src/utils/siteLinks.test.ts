import { describe, expect, it } from "vite-plus/test";
import { extractNotificationActions } from "./siteLinks";

const ORIGIN = "https://plugins.eloina.cn";

describe("extractNotificationActions", () => {
  it("prefers metadata and strips historical site URLs", () => {
    const extracted = extractNotificationActions(
      "请进入站内工作台查看审查意见。\n查看详情：https://plugins.eloina.cn/plugin-workbench?artifact=artifact-1",
      ORIGIN,
      {
        action_path: "/plugin-workbench?artifact=artifact-1",
        action_label: "插件审查工作台",
      },
    );
    expect(extracted.body).toBe("请进入站内工作台查看审查意见。");
    expect(extracted.actions).toEqual([
      {
        path: "/plugin-workbench?artifact=artifact-1",
        url: `${ORIGIN}/plugin-workbench?artifact=artifact-1`,
        label: "插件审查工作台",
        presentation: "button",
      },
    ]);
  });

  it("maps policy and plugin detail paths", () => {
    const policy = extractNotificationActions(
      `策略已启用\nhttps://plugins.eloina.cn/plugin-workbench?view=policy`,
      ORIGIN,
    );
    expect(policy.actions[0]?.label).toBe("审查策略");
    const plugin = extractNotificationActions(
      `有新评论\n插件详情：https://plugins.eloina.cn/plugin/alice/astrbot_plugin_demo`,
      ORIGIN,
    );
    expect(plugin.body).toBe("有新评论");
    expect(plugin.actions[0]?.label).toBe("插件详情");
    expect(plugin.actions[0]?.path).toBe("/plugin/alice/astrbot_plugin_demo");
  });

  it("keeps foreign URLs as text", () => {
    const extracted = extractNotificationActions("仓库：https://github.com/alice/demo", ORIGIN);
    expect(extracted.body).toContain("https://github.com/alice/demo");
    expect(extracted.actions).toEqual([]);
  });

  it("strips Chinese punctuation and ignores malformed URLs", () => {
    const extracted = extractNotificationActions(
      "见 http://[:: 以及 https://plugins.eloina.cn/plugin-workbench?artifact=artifact-1。",
      ORIGIN,
    );
    expect(extracted.body).toContain("http://[::");
    expect(extracted.actions[0]?.path).toBe("/plugin-workbench?artifact=artifact-1");
  });

  it("stops the URL before trailing Chinese text", () => {
    const extracted = extractNotificationActions(
      "评论里贴了 https://plugins.eloina.cn/plugin-workbench?artifact=artifact-1。还有别的内容",
      ORIGIN,
    );
    expect(extracted.actions[0]?.path).toBe("/plugin-workbench?artifact=artifact-1");
    expect(extracted.body).toContain("还有别的内容");
    expect(extracted.body).not.toContain("%E8%BF%98");
  });
});
