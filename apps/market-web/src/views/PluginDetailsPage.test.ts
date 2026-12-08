// @vitest-environment jsdom
import { defineComponent } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { NConfigProvider, NDialogProvider, NMessageProvider } from "naive-ui";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import PluginDetailsPage from "./PluginDetailsPage.vue";
import { usePluginStore } from "@/stores/plugins";
import type { PluginDetail } from "@/types";

const confirmExternalOpenMock = vi.fn();

vi.mock("@/composables/useExternalOpenConfirm", () => ({
  useExternalOpenConfirm: () => ({ confirmExternalOpen: confirmExternalOpenMock }),
}));

vi.mock("@/composables/useSeo", () => ({
  useSeo: vi.fn(),
  useSeoContext: () => ({
    brandName: { value: "Astrhub 插件市场" },
    absoluteSiteUrl: (path: string) => `https://market.example${path}`,
  }),
}));

const basePlugin: PluginDetail = {
  id: "plugin-weather",
  name: "astrbot_plugin_weather",
  display_name: "天气助手",
  desc: "实时天气查询插件",
  version: "1.2.3",
  logo: "",
  author: "Alice Name",
  owner_username: "AlicePublic",
  owner_github_login: "AliceGH",
  repo: "https://github.com/AliceGH/astrbot_plugin_weather",
  repo_provider: "github",
  social_link: "https://alice.example.com",
  contributors: [
    {
      name: "Bob",
      contact: { homepage: "https://bob.example.com", email: "bob@example.com" },
    },
    {
      name: "Carol",
      contact: { email: "carol@example.com" },
    },
    {
      name: "Dave",
    },
  ],
  links: {
    homepage: "https://plugin.example.com",
    documentation: "https://docs.example.com",
    issues: "https://issues.example.com",
    community: "https://community.example.com",
    funding: {
      github: "https://github.com/sponsors/alice",
      afdian: "https://afdian.com/a/alice",
    },
  },
  tags: ["weather", "utility"],
  category: "utility",
  stars: 128,
  likes: 42,
  comments_count: 12,
  download_count: 1024,
  list_index: 0,
  cdn_enabled: true,
};

function requestPathname(input: RequestInfo | URL): string {
  const url =
    typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
  try {
    return new URL(url, "https://market.example").pathname;
  } catch {
    return url;
  }
}

async function mountPluginDetailsPage(pluginOverrides: Partial<PluginDetail> = {}) {
  confirmExternalOpenMock.mockReset();
  const payload: PluginDetail = {
    ...basePlugin,
    ...pluginOverrides,
  };
  const expectedUsername = payload.owner_username || payload.owner_github_login || "AlicePublic";
  const expectedPath = `/v1/plugins/by-author/${encodeURIComponent(expectedUsername)}/${encodeURIComponent(payload.name)}`;
  const requestedPaths: string[] = [];

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const pathname = requestPathname(input);
      requestedPaths.push(pathname);
      if (pathname === expectedPath) {
        return new Response(JSON.stringify(payload), { status: 200 });
      }
      return new Response("{}", { status: 404 });
    }),
  );

  const pinia = createPinia();
  setActivePinia(pinia);
  const store = usePluginStore();
  store.siteConfig.web_url = "https://market.example";

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/", name: "Home", component: { template: "<div />" } },
      { path: "/author/:username", name: "AuthorPage", component: { template: "<div />" } },
      { path: "/plugin/:username/:name", name: "PluginDetails", component: PluginDetailsPage },
    ],
  });

  await router.push(
    `/plugin/${encodeURIComponent(expectedUsername)}/${encodeURIComponent(payload.name)}`,
  );
  await router.isReady();

  const Host = defineComponent({
    components: {
      NConfigProvider,
      NDialogProvider,
      NMessageProvider,
      PluginDetailsPage,
    },
    template: `
      <n-config-provider>
        <n-message-provider>
          <n-dialog-provider>
            <plugin-details-page />
          </n-dialog-provider>
        </n-message-provider>
      </n-config-provider>
    `,
  });

  const wrapper = mount(Host, {
    global: {
      plugins: [pinia, router],
      stubs: {
        AppHeader: { template: "<header data-testid='app-header' />" },
        AppFooter: { template: "<footer data-testid='app-footer' />" },
        PluginDetails: { template: "<div data-testid='plugin-details-embedded' />" },
      },
    },
  });

  await flushPromises();
  expect(requestedPaths).toContain(expectedPath);
  return { wrapper, router };
}

describe("PluginDetailsPage", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders single main/h1, ordered fact rows, contributors, and hides empty tags", async () => {
    const { wrapper } = await mountPluginDetailsPage({ tags: [] });

    expect(wrapper.findAll("main")).toHaveLength(1);
    expect(wrapper.findAll("h1")).toHaveLength(1);
    expect(wrapper.get("h1").text()).toBe("天气助手");
    expect(wrapper.find(".plugin-tags").exists()).toBe(false);

    const labels = wrapper.findAll(".plugin-fact-label").map((node) => node.text());
    expect(labels).toEqual(["版本", "分类", "发布者", "作者", "贡献者"]);

    expect(wrapper.get(".author-profile-link").attributes("href")).toBe("/author/AlicePublic");
    const factLinks = wrapper.findAll(".plugin-fact-link");
    expect(factLinks.map((node) => node.text())).toEqual(["AliceGH", "Bob", "Carol"]);
    expect(factLinks[1].attributes("href")).toBe("https://bob.example.com");
    expect(factLinks[2].attributes("href")).toBe("mailto:carol@example.com");
    expect(wrapper.find(".plugin-fact-plain").text()).toBe("Dave");

    wrapper.unmount();
  });

  it("renders related link buttons without raw URLs, keeps view-repo, removes repo-copy, and shows funding", async () => {
    const { wrapper } = await mountPluginDetailsPage();

    expect(wrapper.text()).not.toContain("问题跟踪");
    expect(wrapper.find(".repo-copy").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("复制仓库地址");

    const linkButtons = wrapper.findAll(".plugin-link-button");
    expect(linkButtons).toHaveLength(5);
    expect(linkButtons.map((node) => node.text().trim())).toEqual([
      "项目主页",
      "文档",
      "反馈",
      "社区",
      "作者主页",
    ]);
    expect(linkButtons.map((node) => node.attributes("href"))).toEqual([
      "https://plugin.example.com",
      "https://docs.example.com",
      "https://issues.example.com",
      "https://community.example.com",
      "https://alice.example.com",
    ]);
    for (const button of linkButtons) {
      expect(button.attributes("target")).toBe("_blank");
      expect(button.attributes("rel")).toBe("noopener noreferrer");
      expect(button.text()).not.toContain("https://");
    }

    const repoButton = wrapper.get(".plugin-sidebar-actions a");
    expect(repoButton.text()).toContain("查看 GitHub 仓库");
    expect(repoButton.attributes("href")).toBe(basePlugin.repo);
    expect(repoButton.attributes("target")).toBe("_blank");
    expect(repoButton.attributes("rel")).toBe("noopener noreferrer");

    const fundingLinks = wrapper.findAll(".plugin-funding-link");
    expect(fundingLinks.map((node) => node.text().trim())).toEqual(["GitHub Sponsors", "爱发电"]);
    expect(fundingLinks.map((node) => node.attributes("href"))).toEqual([
      "https://github.com/sponsors/alice",
      "https://afdian.com/a/alice",
    ]);

    const metrics = wrapper.findAll(".plugin-metric");
    expect(metrics.map((node) => node.attributes("aria-label"))).toEqual([
      "星标数：128",
      "喜欢数：42",
      "评论数：12",
      "下载次数：1024",
    ]);

    wrapper.unmount();
  });

  it("confirms plain left-clicks on external links while preserving modifier clicks and mailto links", async () => {
    const { wrapper } = await mountPluginDetailsPage();

    const repoButton = wrapper.get(".plugin-sidebar-actions a");
    const repoClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    repoButton.element.dispatchEvent(repoClick);
    expect(repoClick.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenLastCalledWith(basePlugin.repo);

    const feedbackButton = wrapper.findAll(".plugin-link-button")[2];
    const feedbackClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    feedbackButton.element.dispatchEvent(feedbackClick);
    expect(feedbackClick.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenLastCalledWith("https://issues.example.com");

    const authorLink = wrapper.findAll(".plugin-fact-link")[0];
    const authorClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    authorLink.element.dispatchEvent(authorClick);
    expect(authorClick.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenLastCalledWith("https://github.com/AliceGH");

    const contributorHomeLink = wrapper.findAll(".plugin-fact-link")[1];
    const contributorClick = new MouseEvent("click", {
      bubbles: true,
      cancelable: true,
      button: 0,
    });
    contributorHomeLink.element.dispatchEvent(contributorClick);
    expect(contributorClick.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenLastCalledWith("https://bob.example.com");

    const fundingLink = wrapper.findAll(".plugin-funding-link")[0];
    const fundingClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    fundingLink.element.dispatchEvent(fundingClick);
    expect(fundingClick.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenLastCalledWith("https://github.com/sponsors/alice");

    confirmExternalOpenMock.mockClear();
    const ctrlClick = new MouseEvent("click", {
      bubbles: true,
      cancelable: true,
      button: 0,
      ctrlKey: true,
    });
    feedbackButton.element.dispatchEvent(ctrlClick);
    expect(ctrlClick.defaultPrevented).toBe(false);
    expect(confirmExternalOpenMock).not.toHaveBeenCalled();

    const metaClick = new MouseEvent("click", {
      bubbles: true,
      cancelable: true,
      button: 0,
      metaKey: true,
    });
    repoButton.element.dispatchEvent(metaClick);
    expect(metaClick.defaultPrevented).toBe(false);
    expect(confirmExternalOpenMock).not.toHaveBeenCalled();

    const mailLink = wrapper.findAll(".plugin-fact-link")[2];
    const mailClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    mailLink.element.dispatchEvent(mailClick);
    expect(mailClick.defaultPrevented).toBe(false);
    expect(confirmExternalOpenMock).not.toHaveBeenCalled();

    wrapper.unmount();
  });

  it("hides empty link/funding sections and applies single-column class for a lone related link", async () => {
    const emptyView = await mountPluginDetailsPage({ links: {}, social_link: "" });
    expect(emptyView.wrapper.find(".plugin-link-grid").exists()).toBe(false);
    expect(emptyView.wrapper.find(".plugin-funding-list").exists()).toBe(false);
    emptyView.wrapper.unmount();

    const singleView = await mountPluginDetailsPage({
      links: { issues: "https://issues.example.com" },
      social_link: "",
    });
    expect(singleView.wrapper.find(".plugin-link-grid").classes()).toContain(
      "plugin-link-grid--single",
    );
    expect(singleView.wrapper.findAll(".plugin-link-button")).toHaveLength(1);
    expect(singleView.wrapper.find(".plugin-link-button").text().trim()).toBe("反馈");
    singleView.wrapper.unmount();
  });
});
