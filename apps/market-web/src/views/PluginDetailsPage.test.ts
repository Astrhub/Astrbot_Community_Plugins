// @vitest-environment jsdom
import { defineComponent } from "vue";
import { DOMWrapper, flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { NConfigProvider, NDialogProvider, NMessageProvider } from "naive-ui";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vite-plus/test";
import PluginDetailsPage from "./PluginDetailsPage.vue";
import { useSeo } from "@/composables/useSeo";
import { useAuthStore } from "@/stores/auth";
import { useSiteStore } from "@/stores/site";
import { usePluginStore } from "@/stores/plugins";
import type { PluginChangelogDocument, PluginDetail, PluginVersionsResponse, User } from "@/types";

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
  astrbot_version: ">=4.27.0",
  support_platforms: ["aiocqhttp", "telegram"],
  version_updated_at: "2026-12-05T08:00:00Z",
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
  status: "listed",
  can_manage: false,
  management_role: "none",
  liked: false,
  comments: [
    {
      id: "c1",
      plugin_id: "plugin-weather",
      user_id: "u-bob",
      parent_id: null,
      likes: 0,
      liked: false,
      muted: false,
      deleted: false,
      floor: 1,
      is_admin: false,
      is_plugin_author: false,
      can_delete: false,
      body: "非常实用",
      public_username: "bob",
      created_at: "2026-12-06T00:00:00Z",
    },
  ],
};

const changelogFixture: PluginChangelogDocument = {
  source: "file",
  content: "## v1.2.3\n- 修复天气缓存",
  source_url: "https://github.com/AliceGH/astrbot_plugin_weather/blob/main/CHANGELOG.md",
  file_path: "CHANGELOG.md",
  repo_url: "https://github.com/AliceGH/astrbot_plugin_weather",
  fetched_at: "2026-12-08T00:00:00Z",
  cached: true,
  releases: [],
};

const versionsFixture: PluginVersionsResponse = {
  current: {
    version: "1.2.3",
    repo_version: "1.2.3",
    published_version: "1.2.3",
    cdn_enabled: true,
    cdn_synced: true,
    download_url: "https://market.example/packages/plugin-weather/art-1",
    version_updated_at: "2026-12-05T08:00:00Z",
    astrbot_version: ">=4.27.0",
    support_platforms: ["aiocqhttp", "telegram"],
  },
  items: [
    {
      version: "1.2.3",
      title: "v1.2.3",
      published_at: "2026-12-05T08:00:00Z",
      prerelease: false,
      is_current: true,
      sources: ["cdn", "release"],
      cdn: {
        artifact_id: "art-1",
        version: "1.2.3",
        normalized_version: "1.2.3",
        published_at: "2026-12-05T08:00:00Z",
        size_bytes: 102400,
        archive_sha256: "a".repeat(64),
        source_ref: "v1.2.3",
        source_commit_sha: "b".repeat(40),
        download_url: "https://market.example/packages/plugin-weather/art-1",
      },
      release_notes: "稳定版发布",
      release_url: "https://github.com/AliceGH/astrbot_plugin_weather/releases/tag/v1.2.3",
      commit_sha: "b".repeat(40),
    },
  ],
  total: 1,
  cached: false,
  fetched_at: "2026-12-08T00:00:00Z",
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

async function mountPluginDetailsPage(
  pluginOverrides: Partial<PluginDetail> = {},
  options: {
    currentUser?: User | null;
    initialQuery?: string;
    attachTo?: HTMLElement;
    readme?: string;
    apiBaseUrl?: string;
  } = {},
) {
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
      if (pathname === expectedPath || pathname === `/v1/plugins/${payload.id}`) {
        return new Response(JSON.stringify(payload), { status: 200 });
      }
      if (pathname === `/v1/plugins/${payload.id}/readme`) {
        return Response.json({
          content: options.readme ?? "# 插件说明",
          source_url: "",
          fetched_at: "",
          cached: true,
        });
      }
      if (pathname === `/v1/plugins/${payload.id}/changelog`) {
        return new Response(JSON.stringify(changelogFixture), { status: 200 });
      }
      if (pathname === `/v1/plugins/${payload.id}/versions`) {
        return new Response(JSON.stringify(versionsFixture), { status: 200 });
      }
      if (pathname === `/v1/plugins/${payload.id}/view`) {
        return new Response(null, { status: 204 });
      }
      return new Response("{}", { status: 404 });
    }),
  );

  const pinia = createPinia();
  setActivePinia(pinia);
  const store = useAuthStore();
  vi.spyOn(store, "loadCurrentUser").mockResolvedValue();
  usePluginStore().apiBaseUrl = options.apiBaseUrl ?? "";
  const siteStore = useSiteStore();
  siteStore.siteConfig.web_url = "https://market.example";
  if (options.currentUser !== undefined) {
    store.currentUser = options.currentUser;
  }

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/", name: "Home", component: { template: "<div />" } },
      { path: "/author/:username", name: "AuthorPage", component: { template: "<div />" } },
      { path: "/plugin/:username/:name", name: "PluginDetails", component: PluginDetailsPage },
    ],
  });

  const querySuffix = options.initialQuery ? `?${options.initialQuery}` : "";
  await router.push(
    `/plugin/${encodeURIComponent(expectedUsername)}/${encodeURIComponent(payload.name)}${querySuffix}`,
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
    attachTo: options.attachTo,
    global: {
      plugins: [pinia, router],
      stubs: {
        AppHeader: { template: "<header data-testid='app-header' />" },
        AppFooter: { template: "<footer data-testid='app-footer' />" },
        PluginComment: { template: "<div data-testid='plugin-comment-tab' />" },
      },
    },
  });

  await flushPromises();
  expect(requestedPaths).toContain(expectedPath);
  return { wrapper, router, store, siteStore, requestedPaths };
}

describe("PluginDetailsPage", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("renders single main/h1, 4 crawlable tabs, ordered compatibility facts, contributors, and hides empty tags", async () => {
    const { wrapper } = await mountPluginDetailsPage({ tags: [] });

    expect(wrapper.findAll("main")).toHaveLength(1);
    expect(wrapper.findAll("h1")).toHaveLength(1);
    expect(wrapper.get("h1").text()).toBe("天气助手");
    expect(wrapper.find(".plugin-tags").exists()).toBe(false);

    const tabs = wrapper.findAll(".plugin-tab");
    expect(tabs).toHaveLength(4);
    expect(tabs.map((node) => node.text().replace(/\s+/g, " ").trim())).toEqual([
      "简介",
      "更新日志",
      "版本",
      "评价12",
    ]);
    expect(tabs[3].get(".plugin-tab__count").text()).toBe("12");
    expect(tabs.map((node) => node.attributes("href"))).toEqual([
      "/plugin/AlicePublic/astrbot_plugin_weather",
      "/plugin/AlicePublic/astrbot_plugin_weather?tab=changelog",
      "/plugin/AlicePublic/astrbot_plugin_weather?tab=versions",
      "/plugin/AlicePublic/astrbot_plugin_weather?tab=comments",
    ]);

    const labels = wrapper.findAll(".plugin-fact-label").map((node) => node.text());
    expect(labels).toEqual([
      "版本",
      "更新时间",
      "适用版本",
      "支持平台",
      "分类",
      "发布者",
      "作者",
      "贡献者",
    ]);
    expect(wrapper.text()).toContain(">=4.27.0");
    expect(wrapper.text()).toContain("aiocqhttp、telegram");

    expect(wrapper.get(".author-profile-link").attributes("href")).toBe("/author/AlicePublic");
    const factLinks = wrapper.findAll(".plugin-fact-link");
    // Index 0 is the clickable version link pointing to ?tab=versions
    expect(factLinks[0].attributes("href")).toBe(
      "/plugin/AlicePublic/astrbot_plugin_weather?tab=versions",
    );
    expect(factLinks.slice(1).map((node) => node.text())).toEqual(["AliceGH", "Bob", "Carol"]);
    expect(factLinks[2].attributes("href")).toBe("https://bob.example.com");
    expect(factLinks[3].attributes("href")).toBe("mailto:carol@example.com");
    expect(wrapper.find(".plugin-fact-plain").text()).toBe("Dave");

    wrapper.unmount();
  });

  it("keeps Git README previews scoped to the registered repository", async () => {
    const { wrapper, requestedPaths } = await mountPluginDetailsPage(
      {},
      { readme: "[文档](docs/guide.md)\n\n~~~js\nfoo()\n~~~" },
    );
    onTestFinished(() => wrapper.unmount());
    await vi.waitFor(() => expect(wrapper.find(".markdown-content a").exists()).toBe(true));
    expect(wrapper.text()).toContain("刷新缓存");
    expect(wrapper.get(".markdown-copy-code").text()).toBe("复制");
    await wrapper.get(".markdown-content a").trigger("click");
    await flushPromises();
    expect(requestedPaths).toContain(
      "/repos/AliceGH/astrbot_plugin_weather/contents/docs/guide.md",
    );
  });
  it("renders ZIP hosting without Git actions", async () => {
    const { wrapper, requestedPaths, store } = await mountPluginDetailsPage(
      {
        hosting_mode: "zip",
        repo: "",
        cdn_enabled: true,
        logo: "/v1/plugins/plugin-weather/logo",
      },
      {
        currentUser: { id: "admin", role: "admin" },
        apiBaseUrl: "https://api.example",
        readme: `# 纯 ZIP 说明

<style>body{display:none}</style>

<form><input><button>假按钮</button><textarea>输入</textarea><select></select></form>

<iframe src="relative"></iframe>

<p style="color:red" data-readme-owner="fake">正文</p>

![相对图](./logo.png) [相对链接](/docs/info)

<a href="https://example.org/docs" data-readme-internal="true" data-readme-kind="file" data-readme-raw-url="https://example.org/fake">外链</a>

![远程图](https://example.org/logo.png)`,
      },
    );
    onTestFinished(() => wrapper.unmount());

    await vi.waitFor(() => expect(wrapper.get(".markdown-content h2").text()).toBe("纯 ZIP 说明"));
    const md = wrapper.get(".markdown-content");
    expect(store.currentUser?.role).toBe("admin");
    expect(wrapper.findAll("h1")).toHaveLength(1);
    expect(md.find("style, [style], form, input, button, textarea, select, iframe").exists()).toBe(
      false,
    );
    expect(md.html()).not.toContain("data-readme-");
    expect(md.findAll("img").map((img) => img.attributes("src"))).toEqual([
      "https://example.org/logo.png",
    ]);
    expect(md.findAll("a[href]").map((link) => link.attributes("href"))).toEqual([
      "https://example.org/docs",
    ]);
    await md.get("a[href]").trigger("click");
    expect(confirmExternalOpenMock).toHaveBeenCalledWith("https://example.org/docs");
    expect(wrapper.text()).not.toContain("刷新缓存");
    expect(requestedPaths.filter((path) => path.includes("/readme"))).toEqual([
      "/v1/plugins/plugin-weather/readme",
    ]);
    expect(wrapper.get(".plugin-hero__logo").attributes("src")).toBe(
      "https://api.example/v1/plugins/plugin-weather/logo",
    );
    expect(wrapper.text()).toContain("ZIP 托管");
    expect(wrapper.find('[data-testid="hero-repo-button"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="refresh-metadata-button"]').exists()).toBe(false);
  });

  it("keeps a report draft after network and quota errors, then shows only the server receipt", async () => {
    const { wrapper, router } = await mountPluginDetailsPage(
      { links: {}, cdn_enabled: false, comments: [] },
      { currentUser: { id: "reader", role: "user" } },
    );
    onTestFinished(() => wrapper.unmount());
    const path = router.currentRoute.value.fullPath;
    const pending = Promise.withResolvers<Response>();
    const submit = vi
      .fn()
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockResolvedValueOnce(
        Response.json({ code: "plugin_report_rate_limited", error: "限额" }, { status: 429 }),
      )
      .mockReturnValueOnce(pending.promise);
    vi.stubGlobal("fetch", submit);
    const button = wrapper
      .get(".plugin-hero__actions")
      .findAll("button")
      .find((item) => item.text() === "举报插件")!;
    await button.trigger("click");
    await flushPromises();
    const input = new DOMWrapper(
      document.querySelector<HTMLTextAreaElement>("#plugin-report-reason")!,
    );
    const form = new DOMWrapper(input.element.closest("form")!);
    const submitButton = form.get<HTMLButtonElement>('button[type="submit"]');
    const validReason = "𠀀".repeat(25) + "\u0085\uFEFF";
    await input.setValue(validReason);
    expect(submitButton.element.disabled).toBe(true);
    await form.get('input[value="privacy"]').setValue(true);
    await input.setValue("𠀀".repeat(24) + "\u0085\uFEFF");
    expect(submitButton.element.disabled).toBe(true);
    await input.setValue(validReason);
    expect(submitButton.element.disabled).toBe(false);
    await form.trigger("submit");
    await flushPromises();
    expect(form.text()).toContain("请检查网络");
    await form.trigger("submit");
    await flushPromises();
    expect(form.text()).toContain("北京时间次日 00:00");
    expect(input.element.value).toBe(validReason);
    expect(form.get<HTMLInputElement>('input[value="privacy"]').element.checked).toBe(true);
    await form.trigger("submit");
    await form.trigger("submit");
    expect(submit).toHaveBeenCalledTimes(3);
    expect(submit).toHaveBeenLastCalledWith(
      `/v1/plugins/${basePlugin.id}/reports`,
      expect.objectContaining({
        method: "POST",
        credentials: "include",
        body: JSON.stringify({ category: "privacy", reason: validReason }),
      }),
    );
    pending.resolve(
      Response.json(
        { id: "real-receipt", status: "pending", created_at: "2026-12-05T00:00:00Z" },
        { status: 201 },
      ),
    );
    await flushPromises();
    expect(document.body.textContent).toContain("举报编号：real-receipt");
    expect(router.currentRoute.value.fullPath).toBe(path);
  });

  it("uses metadata instead of the publisher and drops the old install target during navigation", async () => {
    const { wrapper, router, siteStore } = await mountPluginDetailsPage({
      author: "饰乐 +& Co",
    });
    onTestFinished(() => wrapper.unmount());
    siteStore.siteConfig.web_url = "https://private-market.example:8443/team";
    const openInstall = async () => {
      const trigger = wrapper.get('.plugin-hero__actions button[aria-haspopup="dialog"]');
      expect(trigger.text()).toBe("安装到 AstrBot");
      await trigger.trigger("click");
      await flushPromises();
      return new DOMWrapper(document.body).get('[role="dialog"][aria-label="安装到 AstrBot"]');
    };
    const first = await openInstall();
    const desktop = new URL(first.get<HTMLAnchorElement>('a[href^="astrbot://"]').element.href);
    expect([...desktop.searchParams]).toEqual([
      ["market_plugin_id", `饰乐 +& Co/${basePlugin.name}`],
      ["registry_url", "https://private-market.example:8443/team/plugins.json"],
    ]);

    const next = {
      ...basePlugin,
      id: "other-id",
      author: "Other Author",
      name: "MiX+Case",
      owner_username: "OtherPublisher",
    };
    const pending = Promise.withResolvers<Response>();
    vi.mocked(fetch).mockReturnValueOnce(pending.promise);
    await router.push("/plugin/OtherPublisher/MiX%2BCase");
    expect(document.querySelector('a[href^="astrbot://"]')).toBeNull();
    expect(wrapper.find('.plugin-hero__actions button[aria-haspopup="dialog"]').exists()).toBe(
      false,
    );
    pending.resolve(Response.json(next));
    await flushPromises();
    const second = await openInstall();
    const launcher = new URL(
      second.get<HTMLAnchorElement>('a[href^="astrbot-launcher://"]').element.href,
    );
    expect(launcher.searchParams.get("market_plugin_id")).toBe("Other Author/MiX+Case");
    expect(second.text()).not.toContain(`饰乐 +& Co/${basePlugin.name}`);

    siteStore.siteConfig.web_url = "http://private-market.example/team";
    await flushPromises();
    expect(second.text()).toContain("请手动安装");
    expect(second.find('a[href^="astrbot"]').exists()).toBe(false);
    expect(second.find("#install-webui-address").exists()).toBe(false);
    expect(wrapper.get('[data-testid="hero-copy-repo"]').text()).toBe("复制仓库地址");
  });

  it("keeps manual repository copying on the detail page when the original author is missing", async () => {
    const { wrapper } = await mountPluginDetailsPage({ author: undefined });
    onTestFinished(() => wrapper.unmount());
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    await wrapper.get('.plugin-hero__actions button[aria-haspopup="dialog"]').trigger("click");
    await flushPromises();
    const dialog = new DOMWrapper(document.body).get(
      '[role="dialog"][aria-label="安装到 AstrBot"]',
    );
    expect(dialog.text()).toContain("请手动安装");
    expect(dialog.find("a[href], input").exists()).toBe(false);
    expect(dialog.text()).not.toContain("复制仓库地址");
    await dialog.get('[aria-label="close"]').trigger("click");
    await wrapper.get('[data-testid="hero-copy-repo"]').trigger("click");
    expect(writeText).toHaveBeenCalledWith(basePlugin.repo);
  });

  it("renders hero actions (like, repo, copy repo) and toggles refresh-metadata visibility by role", async () => {
    const writeText = vi.fn(async () => {});
    const guestView = await mountPluginDetailsPage();
    const report = guestView.wrapper
      .get(".plugin-hero__actions")
      .findAll("button")
      .find((item) => item.text() === "举报插件")!;
    await report.trigger("click");
    await flushPromises();
    expect(document.body.textContent).toContain("请先登录后再举报插件");
    expect(guestView.requestedPaths.some((path) => path.endsWith("/reports"))).toBe(false);
    vi.stubGlobal("navigator", { clipboard: { writeText } });

    expect(guestView.wrapper.find('[data-testid="refresh-metadata-button"]').exists()).toBe(false);
    const repoButton = guestView.wrapper.get('[data-testid="hero-repo-button"]');
    expect(repoButton.text()).toContain("查看 GitHub 仓库");
    expect(repoButton.attributes("href")).toBe(basePlugin.repo);
    expect(repoButton.attributes("target")).toBe("_blank");
    expect(repoButton.attributes("rel")).toBe("noopener noreferrer");

    const copyBtn = guestView.wrapper.get('[data-testid="hero-copy-repo"]');
    expect(copyBtn.text()).toContain("复制仓库地址");
    await copyBtn.trigger("click");
    expect(writeText).toHaveBeenCalledWith(basePlugin.repo);
    expect(copyBtn.text()).toContain("已复制");
    guestView.wrapper.unmount();

    const ownerView = await mountPluginDetailsPage(
      { can_manage: true, management_role: "owner" },
      {
        currentUser: { id: "u-owner", public_username: "AlicePublic", role: "user" },
      },
    );
    expect(ownerView.wrapper.find('[data-testid="refresh-metadata-button"]').exists()).toBe(true);
    ownerView.wrapper.unmount();
  });

  it("lazily fetches changelog and versions on tab switches and mounts comments tab directly", async () => {
    const host = document.body.appendChild(document.createElement("div"));
    onTestFinished(() => host.remove());
    const { wrapper, router, requestedPaths } = await mountPluginDetailsPage(
      {},
      { attachTo: host },
    );
    onTestFinished(() => wrapper.unmount());

    const readmeSelector = ".plugin-details--embedded";
    const initialReadme = wrapper.get(readmeSelector).element;
    function expectReadmeVisible(visible: boolean) {
      const readme = wrapper.get(readmeSelector);
      expect(readme.element).toBe(initialReadme);
      expect(readme.isVisible()).toBe(visible);
    }

    expectReadmeVisible(true);
    expect(requestedPaths).not.toContain("/v1/plugins/plugin-weather/changelog");
    expect(requestedPaths).not.toContain("/v1/plugins/plugin-weather/versions");

    const tabs = wrapper.findAll(".plugin-tab");
    await tabs[1].trigger("click");
    await flushPromises();
    await vi.waitFor(() => {
      expect(requestedPaths).toContain("/v1/plugins/plugin-weather/changelog");
      expect(wrapper.text()).toContain("修复天气缓存");
    });
    expect(wrapper.get(".changelog-panel").isVisible()).toBe(true);
    expectReadmeVisible(false);

    await tabs[2].trigger("click");
    await flushPromises();
    await vi.waitFor(() => {
      expect(requestedPaths).toContain("/v1/plugins/plugin-weather/versions");
      expect(wrapper.text()).toContain("历史版本");
      expect(wrapper.text()).toContain("展开更新说明");
    });
    expect(wrapper.get(".versions-panel").isVisible()).toBe(true);
    expectReadmeVisible(false);
    const expandNotesBtn = wrapper
      .findAll("button")
      .find((btn) => btn.text().includes("展开更新说明"));
    expect(expandNotesBtn).toBeDefined();
    await expandNotesBtn!.trigger("click");
    expect(wrapper.text()).toContain("稳定版发布");

    await tabs[3].trigger("click");
    await flushPromises();
    await vi.waitFor(() => {
      expect(wrapper.get('[data-testid="plugin-comment-tab"]').isVisible()).toBe(true);
    });
    expectReadmeVisible(false);

    await tabs[0].trigger("click");
    await flushPromises();
    expect(router.currentRoute.value.query.tab).toBeUndefined();
    expectReadmeVisible(true);
  });

  it("toggles collapsible mobile sidebar info drawer", async () => {
    const { wrapper } = await mountPluginDetailsPage();
    const sidebar = wrapper.get(".plugin-sidebar");
    const toggleBtn = wrapper.get(".mobile-info-toggle");

    expect(toggleBtn.attributes("aria-expanded")).toBe("false");
    expect(sidebar.classes()).not.toContain("plugin-sidebar--mobile-open");

    await toggleBtn.trigger("click");
    expect(toggleBtn.attributes("aria-expanded")).toBe("true");
    expect(sidebar.classes()).toContain("plugin-sidebar--mobile-open");

    wrapper.unmount();
  });

  it("renders related link buttons without raw URLs, clickable comment metric, and funding", async () => {
    const { wrapper } = await mountPluginDetailsPage();

    expect(wrapper.text()).not.toContain("问题跟踪");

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

    const fundingLinks = wrapper.findAll(".plugin-funding-link");
    expect(fundingLinks.map((node) => node.text().trim())).toEqual(["GitHub Sponsors", "爱发电"]);

    const metrics = wrapper.findAll(".plugin-metric");
    expect(metrics.map((node) => node.attributes("aria-label"))).toEqual([
      "星标数：128",
      "喜欢数：42",
      "评论数：12",
      "下载次数：1024",
    ]);
    expect(metrics[2].attributes("href")).toBe(
      "/plugin/AlicePublic/astrbot_plugin_weather?tab=comments",
    );

    wrapper.unmount();
  });

  it("confirms plain left-clicks on external links while preserving modifier clicks and mailto links", async () => {
    const { wrapper } = await mountPluginDetailsPage();

    const repoButton = wrapper.get('[data-testid="hero-repo-button"]');
    const repoClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    repoButton.element.dispatchEvent(repoClick);
    expect(repoClick.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenLastCalledWith(basePlugin.repo);

    const feedbackButton = wrapper.findAll(".plugin-link-button")[2];
    const feedbackClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    feedbackButton.element.dispatchEvent(feedbackClick);
    expect(feedbackClick.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenLastCalledWith("https://issues.example.com");

    const authorLink = wrapper.findAll(".plugin-fact-link")[1];
    const authorClick = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    authorLink.element.dispatchEvent(authorClick);
    expect(authorClick.defaultPrevented).toBe(true);
    expect(confirmExternalOpenMock).toHaveBeenLastCalledWith("https://github.com/AliceGH");

    const contributorHomeLink = wrapper.findAll(".plugin-fact-link")[2];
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

    const mailLink = wrapper.findAll(".plugin-fact-link")[3];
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

  it("prefers version_updated_at over updated_at in SoftwareApplication JSON-LD dateModified", async () => {
    const useSeoMock = vi.mocked(useSeo);
    useSeoMock.mockClear();

    const { wrapper } = await mountPluginDetailsPage({
      version_updated_at: "2026-12-05T08:00:00Z",
      updated_at: "2026-12-10T18:30:00Z",
      created_at: "2026-01-01T00:00:00Z",
    });

    const seoCall = useSeoMock.mock.calls.at(-1)?.[0] as
      | { jsonLd?: { value?: Record<string, unknown> | null } }
      | undefined;
    expect(seoCall?.jsonLd?.value?.dateModified).toBe("2026-12-05T08:00:00Z");
    wrapper.unmount();
  });

  it("sends one silent view beacon after dwelling on a visible page and cancels on quick leave", async () => {
    vi.useFakeTimers();
    try {
      const quickLeave = await mountPluginDetailsPage();
      await vi.advanceTimersByTimeAsync(1500);
      quickLeave.wrapper.unmount();
      await vi.advanceTimersByTimeAsync(2000);
      expect(quickLeave.requestedPaths).not.toContain(`/v1/plugins/${basePlugin.id}/view`);

      const stayed = await mountPluginDetailsPage();
      await vi.advanceTimersByTimeAsync(1900);
      expect(stayed.requestedPaths).not.toContain(`/v1/plugins/${basePlugin.id}/view`);

      await vi.advanceTimersByTimeAsync(200);
      await flushPromises();
      expect(
        stayed.requestedPaths.filter((path) => path === `/v1/plugins/${basePlugin.id}/view`),
      ).toHaveLength(1);

      // Reloading detail state (e.g. after login change) does not resend the beacon.
      const store = useAuthStore();
      store.currentUser = {
        id: "u1",
        role: "user",
        public_username: "bob",
      } as User;
      await flushPromises();
      await vi.advanceTimersByTimeAsync(3000);
      expect(
        stayed.requestedPaths.filter((path) => path === `/v1/plugins/${basePlugin.id}/view`),
      ).toHaveLength(1);
      stayed.wrapper.unmount();
    } finally {
      vi.useRealTimers();
    }
  });
});
