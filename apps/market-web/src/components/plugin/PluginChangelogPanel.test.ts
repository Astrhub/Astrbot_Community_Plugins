// @vitest-environment jsdom
import { defineComponent } from "vue";
import { mount } from "@vue/test-utils";
import { NConfigProvider, NMessageProvider } from "naive-ui";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import PluginChangelogPanel from "./PluginChangelogPanel.vue";
import type { PluginChangelogDocument } from "@/types";

const confirmExternalOpenMock = vi.fn();

vi.mock("@/composables/useExternalOpenConfirm", () => ({
  useExternalOpenConfirm: () => ({ confirmExternalOpen: confirmExternalOpenMock }),
}));

function mountChangelog(props: {
  changelog: PluginChangelogDocument | null;
  loading?: boolean;
  error?: string;
  repoUrl?: string;
  repoProvider?: string;
}) {
  const Host = defineComponent({
    components: { NConfigProvider, NMessageProvider, PluginChangelogPanel },
    setup: () => ({ props }),
    template: `
      <n-config-provider>
        <n-message-provider>
          <plugin-changelog-panel v-bind="props" />
        </n-message-provider>
      </n-config-provider>
    `,
  });
  return mount(Host);
}

describe("PluginChangelogPanel", () => {
  afterEach(() => {
    confirmExternalOpenMock.mockReset();
  });

  it("renders CHANGELOG.md file content with H1 demoted and emits refresh", async () => {
    const wrapper = mountChangelog({
      changelog: {
        source: "file",
        content: "# 更新日志\n\n## v1.2.0\n- 修复问题",
        source_url: "https://github.com/alice/astrbot_plugin_demo/blob/main/CHANGELOG.md",
        file_path: "CHANGELOG.md",
        repo_url: "https://github.com/alice/astrbot_plugin_demo",
        fetched_at: "2026-12-08T00:00:00Z",
        cached: true,
        releases: [],
      },
      repoUrl: "https://github.com/alice/astrbot_plugin_demo",
    });

    expect(wrapper.text()).toContain("来源：CHANGELOG.md");
    expect(wrapper.find("h1").exists()).toBe(false);
    expect(wrapper.find("h2").text()).toBe("更新日志");

    await wrapper.get('[data-testid="refresh-changelog"]').trigger("click");
    const panel = wrapper.findComponent(PluginChangelogPanel);
    expect(panel.emitted("refresh")).toHaveLength(1);
    wrapper.unmount();
  });

  it("renders upstream releases fallback and empty state with external confirmation", () => {
    const releasesWrapper = mountChangelog({
      changelog: {
        source: "releases",
        content: "",
        source_url: "https://github.com/alice/astrbot_plugin_demo/releases",
        file_path: "",
        repo_url: "https://github.com/alice/astrbot_plugin_demo",
        fetched_at: "2026-12-08T00:00:00Z",
        cached: false,
        releases: [
          {
            tag_name: "v1.2.0",
            name: "v1.2.0 稳定版",
            body: "## 亮点\n- 支持多平台",
            prerelease: false,
            published_at: "2026-12-05T00:00:00Z",
            html_url: "https://github.com/alice/astrbot_plugin_demo/releases/tag/v1.2.0",
            commit_sha: "",
            provider: "github",
          },
        ],
      },
      repoUrl: "https://github.com/alice/astrbot_plugin_demo",
    });

    expect(releasesWrapper.text()).toContain("来源：GitHub Releases");
    expect(releasesWrapper.text()).toContain("v1.2.0 稳定版");
    const releaseLink = releasesWrapper.get(".release-note-link");
    const clickEvent = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    releaseLink.element.dispatchEvent(clickEvent);
    expect(clickEvent.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenCalledWith(
      "https://github.com/alice/astrbot_plugin_demo/releases/tag/v1.2.0",
    );
    releasesWrapper.unmount();

    const emptyWrapper = mountChangelog({
      changelog: {
        source: "none",
        content: "",
        source_url: "",
        file_path: "",
        repo_url: "https://github.com/alice/astrbot_plugin_demo",
        fetched_at: "2026-12-08T00:00:00Z",
        cached: false,
        releases: [],
      },
      repoUrl: "https://github.com/alice/astrbot_plugin_demo",
    });
    expect(emptyWrapper.text()).toContain("作者暂未提供 CHANGELOG.md 或 Release 更新说明");
    expect(emptyWrapper.text()).toContain("前往 GitHub 仓库");
    emptyWrapper.unmount();
  });
});
