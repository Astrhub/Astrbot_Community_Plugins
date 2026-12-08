// @vitest-environment jsdom
import { defineComponent, shallowRef } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { NConfigProvider, NDialogProvider, NMessageProvider } from "naive-ui";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import PluginDetails from "./PluginDetails.vue";
import type { PluginDetail, PluginReadmeDocument } from "@/types";

const confirmExternalOpenMock = vi.fn();

const readmeDocument: PluginReadmeDocument = {
  content: "# Demo\n\n[外部文档](https://example.com/guide)",
  source_url: "https://raw.githubusercontent.com/AliceGH/astrbot_plugin_weather/main/README.md",
  fetched_at: "2026-12-08T00:00:00Z",
  cached: true,
  context: {
    owner: "AliceGH",
    repo: "astrbot_plugin_weather",
    branch: "main",
    path: "README.md",
  },
};

vi.mock("@/composables/useExternalOpenConfirm", () => ({
  useExternalOpenConfirm: () => ({ confirmExternalOpen: confirmExternalOpenMock }),
}));

vi.mock("@/composables/usePluginReadme", () => ({
  buildReadmeBrowserUrl: () =>
    "https://github.com/AliceGH/astrbot_plugin_weather/blob/main/README.md",
  usePluginReadme: () => ({
    document: shallowRef(readmeDocument),
    load: vi.fn(async () => readmeDocument),
  }),
}));

const pluginFixture: PluginDetail = {
  id: "plugin-weather",
  name: "astrbot_plugin_weather",
  display_name: "天气助手",
  version: "1.2.3",
  logo: "",
  repo: "https://github.com/AliceGH/astrbot_plugin_weather",
  tags: [],
  category: "utility",
  stars: 0,
  likes: 0,
  comments_count: 0,
  list_index: 0,
};

describe("PluginDetails README external links", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("confirms plain left-clicks on README external links while allowing modifier clicks", async () => {
    confirmExternalOpenMock.mockReset();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 401 })),
    );

    const pinia = createPinia();
    setActivePinia(pinia);

    const Host = defineComponent({
      components: {
        NConfigProvider,
        NDialogProvider,
        NMessageProvider,
        PluginDetails,
      },
      setup: () => ({ plugin: pluginFixture }),
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <plugin-details embedded :plugin="plugin" />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });

    const wrapper = mount(Host, {
      global: {
        plugins: [pinia],
        stubs: {
          PluginComment: { template: "<div data-testid='plugin-comment' />" },
        },
      },
    });

    await flushPromises();

    const externalLink = wrapper.get(".markdown-content a");
    expect(externalLink.attributes("href")).toBe("https://example.com/guide");
    expect(externalLink.attributes("target")).toBe("_blank");
    expect(externalLink.attributes("rel")).toBe("noopener noreferrer");

    const plainClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    externalLink.element.dispatchEvent(plainClick);
    expect(plainClick.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenCalledTimes(1);
    expect(confirmExternalOpenMock).toHaveBeenCalledWith("https://example.com/guide");

    confirmExternalOpenMock.mockClear();

    const ctrlClick = new MouseEvent("click", {
      bubbles: true,
      cancelable: true,
      button: 0,
      ctrlKey: true,
    });
    externalLink.element.dispatchEvent(ctrlClick);
    expect(ctrlClick.defaultPrevented).toBe(false);
    expect(confirmExternalOpenMock).not.toHaveBeenCalled();

    const metaClick = new MouseEvent("click", {
      bubbles: true,
      cancelable: true,
      button: 0,
      metaKey: true,
    });
    externalLink.element.dispatchEvent(metaClick);
    expect(metaClick.defaultPrevented).toBe(false);
    expect(confirmExternalOpenMock).not.toHaveBeenCalled();

    wrapper.unmount();
  });
});
