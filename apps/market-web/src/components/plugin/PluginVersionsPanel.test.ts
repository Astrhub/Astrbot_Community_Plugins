// @vitest-environment jsdom
import { defineComponent } from "vue";
import { mount } from "@vue/test-utils";
import { NConfigProvider, NMessageProvider } from "naive-ui";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import PluginVersionsPanel from "./PluginVersionsPanel.vue";
import type { PluginDetail, PluginVersionsResponse } from "@/types";

const confirmExternalOpenMock = vi.fn();

vi.mock("@/composables/useExternalOpenConfirm", () => ({
  useExternalOpenConfirm: () => ({ confirmExternalOpen: confirmExternalOpenMock }),
}));

const pluginFixture: PluginDetail = {
  id: "plugin-demo",
  name: "astrbot_plugin_demo",
  display_name: "Demo",
  version: "1.3.0",
  repo_version: "1.3.0",
  published_version: "1.2.0",
  cdn_enabled: true,
  astrbot_version: ">=4.27.0",
  support_platforms: ["aiocqhttp", "telegram"],
  logo: "",
  repo: "https://github.com/alice/astrbot_plugin_demo",
  repo_provider: "github",
  tags: [],
  category: "utility",
  stars: 10,
  likes: 2,
  comments_count: 1,
  list_index: 0,
};

function mountVersions(versions: PluginVersionsResponse | null) {
  const Host = defineComponent({
    components: { NConfigProvider, NMessageProvider, PluginVersionsPanel },
    setup: () => ({ plugin: pluginFixture, versions }),
    template: `
      <n-config-provider>
        <n-message-provider>
          <plugin-versions-panel :plugin="plugin" :versions="versions" />
        </n-message-provider>
      </n-config-provider>
    `,
  });
  return mount(Host);
}

describe("PluginVersionsPanel", () => {
  afterEach(() => {
    confirmExternalOpenMock.mockReset();
    vi.unstubAllGlobals();
  });

  it("shows current summary, CDN sync mismatch notice, merged history, and expandable notes", async () => {
    const writeText = vi.fn(async () => {});
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    const wrapper = mountVersions({
      current: {
        version: "1.3.0",
        repo_version: "1.3.0",
        published_version: "1.2.0",
        cdn_enabled: true,
        cdn_synced: false,
        download_url: "https://market.example/packages/plugin-demo/art-120",
        version_updated_at: "2026-12-06T00:00:00Z",
        astrbot_version: ">=4.27.0",
        support_platforms: ["aiocqhttp", "telegram"],
      },
      items: [
        {
          version: "1.2.0",
          title: "v1.2.0 Stable",
          published_at: "2026-12-05T10:00:00Z",
          prerelease: false,
          is_current: true,
          sources: ["cdn", "release"],
          cdn: {
            artifact_id: "art-120",
            version: "1.2.0",
            normalized_version: "1.2.0",
            published_at: "2026-12-05T10:00:00Z",
            size_bytes: 148000,
            archive_sha256: "f".repeat(64),
            source_ref: "v1.2.0",
            source_commit_sha: "a".repeat(40),
            download_url: "https://market.example/packages/plugin-demo/art-120",
          },
          release_notes: "## 更新要点\n- 支持自定义卡片",
          release_url: "https://github.com/alice/astrbot_plugin_demo/releases/tag/v1.2.0",
          commit_sha: "a".repeat(40),
        },
      ],
      total: 1,
      cached: false,
      fetched_at: "2026-12-08T00:00:00Z",
      releases_error: "暂时无法从仓库获取 Release 记录，请稍后重试",
    });

    expect(wrapper.text()).toContain(">=4.27.0");
    expect(wrapper.text()).toContain("aiocqhttp、telegram");
    expect(wrapper.text()).toContain("仓库最新版本为 v1.3.0，当前社区源 CDN 分发版本为 v1.2.0");
    expect(wrapper.text()).toContain("暂时无法从仓库获取 Release 记录");
    expect(wrapper.text()).toContain("下载 ZIP");

    await wrapper.get(".sha-copy-button").trigger("click");
    expect(writeText).toHaveBeenCalledWith("f".repeat(64));

    expect(wrapper.find(".version-card__notes").exists()).toBe(false);
    const toggleBtn = wrapper.findAll("button").find((btn) => btn.text().includes("展开更新说明"));
    expect(toggleBtn).toBeDefined();
    await toggleBtn!.trigger("click");
    expect(wrapper.find(".version-card__notes").text()).toContain("支持自定义卡片");

    wrapper.unmount();
  });

  it("renders empty state with changelog switch button when no history exists", async () => {
    const wrapper = mountVersions({
      current: {
        version: "1.0.0",
        repo_version: "1.0.0",
        published_version: "",
        cdn_enabled: false,
        cdn_synced: false,
        download_url: "",
        version_updated_at: "",
        astrbot_version: "",
        support_platforms: [],
      },
      items: [],
      total: 0,
      cached: false,
      fetched_at: "2026-12-08T00:00:00Z",
    });

    expect(wrapper.text()).toContain("暂未发现历史 Release 或站内 CDN 归档版本");
    const changelogBtn = wrapper
      .findAll("button")
      .find((btn) => btn.text().includes("查看更新日志"));
    expect(changelogBtn).toBeDefined();
    await changelogBtn!.trigger("click");
    expect(wrapper.findComponent(PluginVersionsPanel).emitted("openChangelog")).toHaveLength(1);
    wrapper.unmount();
  });
});
