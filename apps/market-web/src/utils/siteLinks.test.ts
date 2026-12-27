import { describe, expect, it } from "vite-plus/test";
import { canonicalActionPath, describeSitePath, extractNotificationActions } from "./siteLinks";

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
      `审查健康已启用\nhttps://plugins.eloina.cn/plugin-workbench?view=health`,
      ORIGIN,
    );
    expect(policy.actions[0]?.label).toBe("审查健康");
    const legacyPolicy = extractNotificationActions(
      "历史通知：https://plugins.eloina.cn/plugin-workbench?view=policy",
      ORIGIN,
    );
    expect(legacyPolicy.actions[0]?.label).toBe("审查健康");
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

  it("maps collaboration settings deep link to a 协同管理 button and strips dangling label", () => {
    const fromUrl = extractNotificationActions(
      "授权范围已更新。\n协同管理：https://plugins.eloina.cn/settings/personal?section=collaboration",
      ORIGIN,
    );
    expect(fromUrl.body).toBe("授权范围已更新。");
    expect(fromUrl.actions).toEqual([
      {
        path: "/settings/personal?section=collaboration",
        url: `${ORIGIN}/settings/personal?section=collaboration`,
        label: "协同管理",
        presentation: "button",
      },
    ]);

    const fromMetadata = extractNotificationActions("邀请待处理", ORIGIN, {
      action_path: "/settings/personal?section=collaboration&extra=1",
      action_label: "协同管理",
    });
    expect(fromMetadata.actions[0]?.path).toBe("/settings/personal?section=collaboration");
    expect(fromMetadata.actions[0]?.presentation).toBe("button");
    expect(describeSitePath("/settings/personal?section=profile")).toEqual({
      label: "账号设置",
      presentation: "text",
    });
    expect(canonicalActionPath("/settings/personal?section=profile")).toBe("/settings/personal");
  });
  it("maps author page links and strips dangling labels", () => {
    const fromUrl = extractNotificationActions(
      "送审已暂停。\n我的插件：https://plugins.eloina.cn/author/Alice",
      ORIGIN,
    );
    expect(fromUrl.body).toBe("送审已暂停。");
    expect(fromUrl.actions).toEqual([
      {
        path: "/author/Alice",
        url: "https://plugins.eloina.cn/author/Alice",
        label: "我的插件",
        presentation: "button",
      },
    ]);
    expect(canonicalActionPath("/author/Alice?extra=1")).toBe("/author/Alice");
    expect(describeSitePath("/author/")).toBeNull();
  });
});
