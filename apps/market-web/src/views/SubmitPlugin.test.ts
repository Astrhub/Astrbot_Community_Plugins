// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createTestingPinia } from "@pinia/testing";
import { NDropdown, NModal, NSelect, NDynamicTags } from "naive-ui";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import { usePluginStore } from "../stores/plugins";
import { useAuthStore } from "../stores/auth";
import { useSiteStore } from "../stores/site";
import SubmitPlugin from "./SubmitPlugin.vue";

const messages = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
}));
const routeState = vi.hoisted(() => ({ query: {} as Record<string, string> }));
const routerReplace = vi.hoisted(() => vi.fn());

vi.mock("../composables/useSeo", async () => {
  const { ref } = await import("vue");
  return {
    useSeo: vi.fn(),
    useSeoContext: () => ({
      siteOrigin: ref("http://127.0.0.1:8787"),
      brandName: ref("Astrhub 插件市场"),
      defaultOgImage: ref("http://127.0.0.1:8787/og-cover.png"),
      absoluteSiteUrl: (path: string) => `http://127.0.0.1:8787${path}`,
    }),
  };
});
vi.mock("vue-router", () => ({
  useRoute: () => ({ query: routeState.query }),
  useRouter: () => ({ push: vi.fn(), back: vi.fn(), replace: routerReplace }),
}));
vi.mock("naive-ui", async (original) => ({
  ...(await original<typeof import("naive-ui")>()),
  useMessage: () => messages,
}));

const repositories = ["a", "b"].map((id) => ({
  id,
  name: `astrbot_plugin_${id}`,
  full_name: `my-org/astrbot_plugin_${id}`,
  repo: `https://github.com/my-org/astrbot_plugin_${id}`,
  owner: "my-org",
  owner_type: "Organization" as const,
  description: `Plugin ${id}`,
}));
const submittedRepository = {
  id: "submitted",
  name: "astrbot_plugin_submitted",
  full_name: "my-org/astrbot_plugin_submitted",
  repo: "https://github.com/my-org/astrbot_plugin_submitted",
  owner: "my-org",
  owner_type: "Organization" as const,
  description: "Already submitted",
  submitted: true,
};

const forkRepository = {
  id: "fork",
  name: "astrbot_plugin_fork",
  full_name: "my-org/astrbot_plugin_fork",
  repo: "https://github.com/my-org/astrbot_plugin_fork",
  owner: "my-org",
  owner_type: "Organization" as const,
  description: "Forked plugin",
  fork: true,
};

function setup() {
  messages.success.mockClear();
  messages.info.mockClear();
  routeState.query = {};
  routerReplace.mockResolvedValue(undefined);
  const pinia = createTestingPinia({ createSpy: vi.fn });
  const store = usePluginStore(pinia);
  const authStore = useAuthStore(pinia);
  const siteStore = useSiteStore(pinia);
  authStore.currentUser = { id: "user-1", github_login: "alice" } as never;
  vi.mocked(authStore.loadCurrentUser).mockResolvedValue(undefined);
  vi.mocked(store.loadGithubRepositories).mockResolvedValue({
    items: repositories,
    next_page: null,
  });
  return {
    pinia,
    siteStore,
    store,
    authStore,
    mount: () => mount(SubmitPlugin, { global: { plugins: [pinia] } }),
  };
}
it("marks submitted repositories as disabled and shows fork/submitted labels", async () => {
  const context = setup();
  vi.mocked(context.store.loadGithubRepositories).mockResolvedValue({
    items: [...repositories, submittedRepository, forkRepository],
    next_page: null,
  });
  const wrapper = context.mount();
  await flushPromises();

  const select = wrapper.findAllComponents(NSelect)[0]!;
  const options = select.props("options") as Array<{
    label: string;
    value: string;
    disabled?: boolean;
  }>;
  const submitted = options.find((option) => option.label.includes("已提交"));
  const fork = options.find((option) => option.label.includes("Fork"));

  expect(submitted?.disabled).toBe(true);
  expect(fork?.label).toContain("Fork");
  expect(options.find((option) => option.value === "a")?.disabled).toBeFalsy();
  wrapper.unmount();
});

it("persistently shows GitHub one-click batch import before selecting a repo and submits selected repos", async () => {
  const context = setup();
  vi.mocked(context.store.fetchPluginSubmissionMetadata)
    .mockResolvedValueOnce({
      name: "astrbot_plugin_ScoreEcho",
      desc: "导入简介 A",
      author: "作者 A",
      repo: repositories[0]!.repo,
    } as never)
    .mockResolvedValueOnce({
      name: "astrbot_plugin_b",
      desc: "导入简介 B",
      author: "作者 B",
      repo: repositories[1]!.repo,
    } as never);
  vi.mocked(context.store.submitPlugin).mockResolvedValue({
    cdn_enabled: false,
    status: "listed",
  });
  const wrapper = mount(SubmitPlugin, {
    global: {
      plugins: [context.pinia],
      stubs: { teleport: true },
    },
  });
  await flushPromises();

  const importButton = wrapper
    .findAll("button")
    .find((button) => button.text().includes("一键导入已有插件"));
  expect(importButton).toBeDefined();
  await importButton!.trigger("click");
  await flushPromises();

  const modal = wrapper.findComponent(NModal);
  expect(modal.props("show")).toBe(true);
  expect(wrapper.text()).toContain("my-org/astrbot_plugin_a");
  expect(wrapper.text()).toContain("my-org/astrbot_plugin_b");

  const batchSubmitBtn = wrapper
    .findAll("button")
    .find((button) => button.text().includes("一键导入并提交"));
  expect(batchSubmitBtn).toBeDefined();
  await batchSubmitBtn!.trigger("click");
  await flushPromises();

  expect(context.store.fetchPluginSubmissionMetadata).toHaveBeenCalledWith(
    repositories[0]!.repo,
    "a",
    true,
  );
  expect(context.store.fetchPluginSubmissionMetadata).toHaveBeenCalledWith(
    repositories[1]!.repo,
    "b",
    true,
  );
  expect(context.store.submitPlugin).toHaveBeenCalledTimes(2);
  expect(vi.mocked(context.store.submitPlugin).mock.calls[0]![0].name).toBe(
    "astrbot_plugin_ScoreEcho",
  );
  wrapper.unmount();
});

it("starts batch whitelist off independently and shows each server result", async () => {
  const { store, authStore, pinia } = setup();
  authStore.currentUser = { id: "admin", github_login: "alice", role: "admin" } as never;
  vi.mocked(store.fetchPluginSubmissionMetadata).mockImplementation(
    async (_repo, id) =>
      ({
        name: `astrbot_plugin_${id}`,
        desc: "导入简介",
        author: "Alice",
      }) as never,
  );
  vi.mocked(store.submitPlugin)
    .mockResolvedValueOnce({ cdn_enabled: true, cdn_whitelist: false })
    .mockResolvedValueOnce({ cdn_enabled: true, cdn_whitelist: true });
  const wrapper = mount(SubmitPlugin, { global: { plugins: [pinia], stubs: { teleport: true } } });
  await flushPromises();
  await wrapper.get('.cdn-options [role="switch"]').trigger("click");
  await wrapper.get(".cdn-whitelist-switch").trigger("click");
  await wrapper
    .findAll("button")
    .find((b) => b.text().includes("一键导入已有插件"))!
    .trigger("click");
  await flushPromises();
  const options = wrapper.get(".batch-import-options");
  const whitelist = options.findAll('[role="switch"]')[1]!;
  expect(whitelist.attributes("aria-checked")).toBe("false");
  expect(options.get("#batch-cdn-wl-state").text()).toBe("已关闭");
  await whitelist.trigger("click");
  expect(options.get("#batch-cdn-wl-state").text()).toBe("已开启");
  await wrapper
    .findAll("button")
    .find((b) => b.text().includes("一键导入并提交"))!
    .trigger("click");
  await flushPromises();
  expect(store.submitPlugin).toHaveBeenCalledTimes(2);
  for (const [payload] of vi.mocked(store.submitPlugin).mock.calls) {
    expect(payload).toMatchObject({ cdn_enabled: true, cdn_whitelist: true });
  }
  const results = wrapper.findAll(".batch-repo-item");
  expect(results[0]!.text()).toContain("已开启 CDN，新版本通过审查后提供资源链接");
  expect(results[1]!.text()).toContain("已开启 CDN 白名单直发");
  wrapper.unmount();
});

describe("SubmitPlugin repository selection", () => {
  afterEach(() => vi.restoreAllMocks());
  it.each([
    { auto: true, cdn: false, status: "listed", label: "提交并上架", result: "插件已上架" },
    { auto: false, cdn: false, status: "pending", label: "提交审核", result: "已提交上架审核" },
    {
      auto: true,
      cdn: true,
      status: "pending",
      label: "提交 CDN 审查",
      result: "已开启 CDN，新版本通过审查后提供资源链接",
    },
    { auto: true, cdn: false, status: "pending", label: "提交并上架", result: "已提交上架审核" },
  ])(
    "submits the selected CDN choice and reports the server outcome: $label / $status",
    async (scenario) => {
      const context = setup();
      context.siteStore.siteConfig.market.plugin_auto_approve_enabled = scenario.auto;
      vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
        name: "astrbot_plugin_a",
        desc: "有效简介",
        author: "Alice",
      } as never);
      vi.mocked(context.store.submitPlugin).mockResolvedValue({
        cdn_enabled: scenario.cdn,
        status: scenario.status,
      });
      const wrapper = context.mount();
      await flushPromises();
      expect(wrapper.get('.cdn-options [role="switch"]').attributes("aria-checked")).toBe("false");
      wrapper.findAllComponents(NSelect)[0]!.vm.$emit("update:value", "a");
      await flushPromises();
      if (scenario.cdn) {
        await wrapper.get('.cdn-options [role="switch"]').trigger("click");
        expect(wrapper.text()).toContain("每次版本更新都需要审查");
      } else {
        expect(wrapper.text()).toContain("不使用 CDN");
        expect(wrapper.text()).toContain(scenario.auto ? "可直接上架" : "进行上架审核");
        expect(wrapper.text()).not.toContain(scenario.auto ? "进行上架审核" : "可直接上架");
        expect(wrapper.text()).not.toContain("每次版本更新都需要审查");
      }
      const button = wrapper.findAll("button").find((item) => item.text() === scenario.label)!;
      await button.trigger("click");
      await flushPromises();
      expect(context.store.submitPlugin).toHaveBeenCalledWith(
        expect.objectContaining({ cdn_enabled: scenario.cdn }),
      );
      expect(messages.success).toHaveBeenCalledWith(scenario.result);
      wrapper.unmount();
    },
  );

  it("truncates autofilled tags to the site limit and reports tags over the limit", async () => {
    const context = setup();
    context.siteStore.siteConfig.market.max_plugin_tags = 1;
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      name: "astrbot_plugin_a",
      tags: ["one", "two"],
    } as never);
    const wrapper = context.mount();
    await flushPromises();
    wrapper.findAllComponents(NSelect)[0]!.vm.$emit("update:value", "a");
    await flushPromises();

    const tags = wrapper.findAllComponents(NDynamicTags)[0]!;
    expect(tags.props("max")).toBe(1);
    expect(tags.props("value")).toEqual(["one"]);

    tags.vm.$emit("update:value", ["one", "two"]);
    await flushPromises();
    const submitButton = wrapper.findAll("button").find((item) => item.text() === "提交审核")!;
    await submitButton.trigger("click");
    await flushPromises();

    expect(wrapper.text()).toContain("标签最多 1 个");
    expect(context.store.submitPlugin).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("keeps at most 8 autofilled tags under the default site limit", async () => {
    const context = setup();
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      name: "astrbot_plugin_a",
      tags: ["1", "2", "3", "4", "5", "6", "7", "8", "9"],
    } as never);
    const wrapper = context.mount();
    await flushPromises();
    wrapper.findAllComponents(NSelect)[0]!.vm.$emit("update:value", "a");
    await flushPromises();

    const tags = wrapper.findAllComponents(NDynamicTags)[0]!;
    expect(tags.props("max")).toBe(8);
    expect(tags.props("value")).toEqual(["1", "2", "3", "4", "5", "6", "7", "8"]);
    wrapper.unmount();
  });

  it("leaves every missing metadata field empty instead of using repository details", async () => {
    const context = setup();
    vi.mocked(context.store.fetchPluginSubmissionMetadata)
      .mockResolvedValueOnce({
        name: "astrbot_plugin_a",
        display_name: "名称",
        desc: "描述",
        short_desc: "短描述",
        tags: ["文件标签"],
        author: "文件作者",
      } as never)
      .mockResolvedValueOnce({ repo: repositories[1]!.repo } as never);
    const wrapper = context.mount();
    await flushPromises();
    const select = wrapper.findAllComponents(NSelect)[0]!;
    select.vm.$emit("update:value", "a");
    await flushPromises();
    expect(wrapper.findComponent(NDynamicTags).props("value")).toEqual(["文件标签"]);
    select.vm.$emit("update:value", "b");
    await flushPromises();
    for (const name of [
      "plugin-name",
      "plugin-display-name",
      "plugin-description",
      "plugin-short-description",
      "plugin-author",
    ]) {
      expect((wrapper.get(`[name="${name}"]`).element as HTMLInputElement).value).toBe("");
    }
    expect(wrapper.findComponent(NDynamicTags).props("value")).toEqual([]);
    wrapper.unmount();
  });

  it("retains the complete metadata description and keeps short_desc separate", async () => {
    const context = setup();
    const description = "完整描述".repeat(80);
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      desc: description,
      short_desc: "卡片短描述",
    } as never);
    const wrapper = context.mount();
    await flushPromises();
    wrapper.findAllComponents(NSelect)[0]!.vm.$emit("update:value", "a");
    await flushPromises();
    expect((wrapper.get('[name="plugin-description"]').element as HTMLTextAreaElement).value).toBe(
      description,
    );
    expect(
      (wrapper.get('[name="plugin-short-description"]').element as HTMLInputElement).value,
    ).toBe("卡片短描述");
    wrapper.unmount();
  });
  it("loads matching repositories across empty pages and fills metadata on selection", async () => {
    const context = setup();
    vi.mocked(context.store.loadGithubRepositories)
      .mockResolvedValueOnce({ items: [], next_page: 2 })
      .mockResolvedValueOnce({ items: repositories, next_page: null });
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      name: "astrbot_plugin_a",
      display_name: "自动名称",
      author: "作者",
      desc: "自动简介",
    } as never);
    const wrapper = context.mount();
    await flushPromises();
    expect(context.store.loadGithubRepositories).toHaveBeenNthCalledWith(2, 2);
    wrapper.findAllComponents(NSelect)[0]!.vm.$emit("update:value", "a");
    await flushPromises();
    expect(context.store.fetchPluginSubmissionMetadata).toHaveBeenCalledWith(
      repositories[0]!.repo,
      "a",
      false,
    );
    expect(
      (wrapper.get('input[name="plugin-display-name"]').element as HTMLInputElement).value,
    ).toBe("自动名称");
    expect(wrapper.find('input[name="plugin-repo"]').exists()).toBe(false);
    expect(wrapper.findAll("button").some((button) => button.text() === "刷新仓库")).toBe(false);
    wrapper.unmount();
  });

  it("does not let a slow previous repository overwrite the current selection", async () => {
    const context = setup();
    let finishFirst!: (value: never) => void;
    vi.mocked(context.store.fetchPluginSubmissionMetadata)
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishFirst = resolve;
          }),
      )
      .mockResolvedValueOnce({ name: "astrbot_plugin_b", display_name: "仓库 B" } as never);
    const wrapper = context.mount();
    await flushPromises();
    const select = wrapper.findAllComponents(NSelect)[0]!;
    select.vm.$emit("update:value", "a");
    await flushPromises();
    select.vm.$emit("update:value", "b");
    await flushPromises();
    finishFirst({ name: "astrbot_plugin_a", display_name: "仓库 A" } as never);
    await flushPromises();
    expect(
      (wrapper.get('input[name="plugin-display-name"]').element as HTMLInputElement).value,
    ).toBe("仓库 B");
    wrapper.unmount();
  });

  it("offers a GitHub reconnect instead of requesting a personal token", async () => {
    const context = setup();
    vi.mocked(context.store.loadGithubRepositories).mockRejectedValue(
      Object.assign(new Error("请连接 GitHub"), { code: "github_authorization_required" }),
    );
    const wrapper = context.mount();
    await flushPromises();
    const button = wrapper.findAll("button").find((item) => item.text() === "连接 GitHub");
    expect(button).toBeDefined();
    await button!.trigger("click");
    expect(context.authStore.loginWithGithub).toHaveBeenCalledWith("/submit");
    expect(wrapper.find('input[type="password"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("refreshes periodically without showing loading or overwriting the draft", async () => {
    const now = vi.spyOn(Date, "now").mockReturnValue(1000);
    const timers = vi.spyOn(window, "setInterval");
    const clear = vi.spyOn(window, "clearInterval");
    const context = setup();
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      display_name: "自动名称",
    } as never);
    const wrapper = context.mount();
    await flushPromises();
    const select = wrapper.findAllComponents(NSelect)[0]!;
    select.vm.$emit("update:value", "a");
    await flushPromises();
    await wrapper.get('input[name="plugin-display-name"]').setValue("用户正在编辑的名称");
    let finish!: (value: { items: typeof repositories; next_page: null }) => void;
    vi.mocked(context.store.loadGithubRepositories).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const tick = timers.mock.calls.find(([, delay]) => delay === 60_000)?.[0] as () => void;
    expect(tick).toBeTypeOf("function");
    now.mockReturnValue(61_000);
    tick();
    await flushPromises();
    expect(context.store.loadGithubRepositories).toHaveBeenCalledTimes(2);
    expect(select.props("loading")).toBe(false);
    expect(
      wrapper
        .findAll("button")
        .find((button) => button.text() === "提交审核")!
        .attributes("disabled"),
    ).toBeUndefined();
    finish({ items: [repositories[1]!], next_page: null });
    await flushPromises();
    expect(
      (wrapper.get('input[name="plugin-display-name"]').element as HTMLInputElement).value,
    ).toBe("用户正在编辑的名称");
    expect(select.props("value")).toBe("a");
    expect(context.store.fetchPluginSubmissionMetadata).toHaveBeenCalledTimes(1);
    wrapper.unmount();
    expect(clear).toHaveBeenCalled();
  });

  it("pauses refresh while hidden and updates once when returning", async () => {
    const now = vi.spyOn(Date, "now").mockReturnValue(1000);
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const context = setup();
    const wrapper = context.mount();
    await flushPromises();
    now.mockReturnValue(61_000);
    visibility.mockReturnValue("hidden");
    document.dispatchEvent(new Event("visibilitychange"));
    await flushPromises();
    expect(context.store.loadGithubRepositories).toHaveBeenCalledTimes(1);
    visibility.mockReturnValue("visible");
    document.dispatchEvent(new Event("visibilitychange"));
    window.dispatchEvent(new Event("focus"));
    await flushPromises();
    expect(context.store.loadGithubRepositories).toHaveBeenCalledTimes(2);
    wrapper.unmount();
    now.mockReturnValue(121_000);
    window.dispatchEvent(new Event("focus"));
    expect(context.store.loadGithubRepositories).toHaveBeenCalledTimes(2);
  });

  it("supports direct repository URL submission for admins in local storage mode", async () => {
    const context = setup();
    context.siteStore.siteConfig.storage_mode = "local";
    context.siteStore.siteConfig.market.plugin_auto_approve_enabled = true;
    context.authStore.currentUser = {
      id: "admin-1",
      internal_username: "owner",
      role: "core_admin",
    } as never;
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      name: "astrbot_plugin_local",
      display_name: "本地插件",
      desc: "本地直填提交",
      author: "owner",
    } as never);
    vi.mocked(context.store.submitPlugin).mockResolvedValue({
      cdn_enabled: false,
      status: "listed",
    });

    const wrapper = context.mount();
    await flushPromises();

    expect(context.store.loadGithubRepositories).not.toHaveBeenCalled();
    expect(wrapper.find(".cdn-panel").exists()).toBe(false);

    const repoInput = wrapper.get('input[name="plugin-repo"]');
    await repoInput.setValue("https://github.com/astrhub/astrbot_plugin_local");
    const fetchButton = wrapper.findAll("button").find((button) => button.text() === "读取信息");
    await fetchButton!.trigger("click");
    await flushPromises();

    expect(context.store.fetchPluginSubmissionMetadata).toHaveBeenCalledWith(
      "https://github.com/astrhub/astrbot_plugin_local",
      "",
      false,
    );
    const submitButton = wrapper.findAll("button").find((button) => button.text() === "提交并上架");
    await submitButton!.trigger("click");
    await flushPromises();

    expect(context.store.submitPlugin).toHaveBeenCalledWith(
      expect.objectContaining({
        cdn_enabled: false,
        repo: "https://github.com/astrhub/astrbot_plugin_local",
        name: "astrbot_plugin_local",
      }),
    );
    wrapper.unmount();
  });

  it("prompts registered email users without OAuth binding to connect OAuth before submitting", async () => {
    const context = setup();
    context.siteStore.siteConfig.auth.github_login_enabled = true;
    context.authStore.currentUser = {
      id: "email-user-1",
      public_username: "email_only",
      role: "user",
      account_tier: "user",
      has_oauth_binding: false,
    } as never;

    const wrapper = context.mount();
    await flushPromises();

    expect(context.store.loadGithubRepositories).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("当前账号尚未绑定 OAuth 身份");
    const submitButton = wrapper.findAll("button").find((button) => button.text() === "提交审核")!;
    expect(submitButton.attributes("disabled")).toBeDefined();
    wrapper.unmount();
  });

  it("lets email-only developers with a GitHub App installation select and submit App repositories", async () => {
    const context = setup();
    context.siteStore.siteConfig.auth.github_app_enabled = true;
    context.siteStore.siteConfig.auth.github_app_configured = true;
    context.authStore.currentUser = {
      id: "email-dev-1",
      public_username: "email_dev",
      role: "user",
      account_tier: "developer",
      is_developer: true,
      has_oauth_binding: false,
      has_github_app_installation: true,
    } as never;
    const appRepo = {
      ...repositories[0]!,
      auth_source: "github_app" as const,
      installation_id: "42",
    };
    vi.mocked(context.store.loadGithubRepositories).mockResolvedValue({
      items: [appRepo],
      next_page: null,
      restricted_organizations: [],
    });
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      name: "astrbot_plugin_a",
      desc: "组织插件简介",
      author: "my-org",
    } as never);
    vi.mocked(context.store.submitPlugin).mockResolvedValue({
      cdn_enabled: false,
      status: "pending",
    });

    const wrapper = context.mount();
    await flushPromises();

    expect(context.store.loadGithubRepositories).toHaveBeenCalledWith(1);
    expect(wrapper.text()).not.toContain("当前账号尚未绑定 OAuth 身份");
    const select = wrapper.findAllComponents(NSelect)[0]!;
    const options = select.props("options") as Array<{ label: string; value: string }>;
    expect(options[0]?.label).toContain("[GitHub App]");

    select.vm.$emit("update:value", "a");
    await flushPromises();
    const submitButton = wrapper.findAll("button").find((button) => button.text() === "提交审核")!;
    expect(submitButton.attributes("disabled")).toBeUndefined();
    await submitButton.trigger("click");
    await flushPromises();

    expect(context.store.submitPlugin).toHaveBeenCalledWith(
      expect.objectContaining({
        repository_id: "a",
        repo: appRepo.repo,
        name: "astrbot_plugin_a",
      }),
    );
    wrapper.unmount();
  });

  it("keeps GitHub available and marked bound when only GitHub App and GitLab OAuth are enabled", async () => {
    const context = setup();
    context.siteStore.siteConfig.auth.github_login_enabled = false;
    context.siteStore.siteConfig.auth.gitlab_login_enabled = true;
    context.siteStore.siteConfig.auth.github_app_enabled = true;
    context.siteStore.siteConfig.auth.github_app_configured = true;
    context.siteStore.siteConfig.auth.oauth_providers = [
      {
        provider: "github",
        label: "GitHub",
        host: "github.com",
        instance_url: "https://github.com",
        enabled: false,
        configured: false,
        login_path: "/v1/auth/github/login",
      },
      {
        provider: "gitlab",
        label: "GitLab",
        host: "gitlab.com",
        instance_url: "https://gitlab.com",
        enabled: true,
        configured: true,
        login_path: "/v1/auth/oauth/gitlab/login",
      },
    ];
    context.authStore.currentUser = {
      id: "email-dev-app",
      public_username: "email_dev",
      role: "user",
      has_oauth_binding: false,
      has_github_app_installation: true,
      oauth_identities: [],
    } as never;
    vi.mocked(context.store.loadGithubRepositories).mockResolvedValue({
      items: [{ ...repositories[0]!, auth_source: "github_app", installation_id: "42" }],
      next_page: null,
      restricted_organizations: [],
    });

    const wrapper = context.mount();
    await flushPromises();

    expect(context.store.loadGithubRepositories).toHaveBeenCalledWith(1);
    expect(context.store.loadProviderRepositories).not.toHaveBeenCalled();
    const dropdown = wrapper.findComponent(NDropdown);
    const options = dropdown.props("options") as Array<{ key: string; label: string }>;
    expect(options).toEqual([
      expect.objectContaining({ key: "github", label: "GitHub · 已绑定" }),
      expect.objectContaining({ key: "gitlab", label: "GitLab · 未绑定" }),
    ]);
    const select = wrapper.findAllComponents(NSelect)[0]!;
    expect(select.props("disabled")).toBe(false);
    expect((select.props("options") as Array<{ label: string }>)[0]?.label).toContain(
      "[GitHub App]",
    );
    expect(wrapper.text()).not.toContain("当前账号尚未绑定 OAuth 身份");
    wrapper.unmount();
  });

  it("hides the GitHub OAuth connect button when only GitHub App can authorize GitHub", async () => {
    const context = setup();
    context.siteStore.siteConfig.auth.github_login_enabled = false;
    context.siteStore.siteConfig.auth.gitlab_login_enabled = true;
    context.siteStore.siteConfig.auth.github_app_enabled = true;
    context.siteStore.siteConfig.auth.github_app_configured = true;
    context.siteStore.siteConfig.auth.oauth_providers = [
      {
        provider: "gitlab",
        label: "GitLab",
        host: "gitlab.com",
        instance_url: "https://gitlab.com",
        enabled: true,
        configured: true,
        login_path: "/v1/auth/oauth/gitlab/login",
      },
    ];
    context.authStore.currentUser = {
      id: "gitlab-user",
      public_username: "gitlab_user",
      role: "developer",
      has_oauth_binding: true,
      has_github_app_installation: false,
      oauth_identities: [{ id: "id-1", provider: "gitlab", provider_login: "gitlab_user" }],
    } as never;
    vi.mocked(context.store.loadProviderRepositories).mockResolvedValue({
      items: [],
      next_page: null,
    });
    vi.mocked(context.store.loadGithubRepositories).mockRejectedValue(
      Object.assign(new Error("请连接 GitHub"), { code: "github_authorization_required" }),
    );

    const wrapper = context.mount();
    await flushPromises();
    wrapper.findComponent(NDropdown).vm.$emit("select", "github");
    await flushPromises();

    expect(wrapper.text()).toContain("通过 GitHub App 授权组织仓库后");
    expect(wrapper.findAll("button").some((button) => button.text().trim() === "连接 GitHub")).toBe(
      false,
    );
    const installButton = wrapper
      .findAll("button")
      .find((button) => button.text().includes("安装 GitHub App 授权组织仓库"));
    expect(installButton).toBeDefined();
    await installButton!.trigger("click");
    expect(context.store.installGithubApp).toHaveBeenCalledWith("/submit");
    wrapper.unmount();
  });

  it("preserves restricted organizations from earlier pages when loading more repositories", async () => {
    const context = setup();
    vi.mocked(context.store.loadGithubRepositories).mockImplementation(async (page = 1) => {
      if (page === 1) {
        return {
          items: [repositories[0]!],
          next_page: 2,
          restricted_organizations: ["locked-org"],
        };
      }
      if (page === 11) {
        return {
          items: [repositories[1]!],
          next_page: null,
          restricted_organizations: [],
        };
      }
      return { items: [], next_page: page + 1, restricted_organizations: [] };
    });

    const wrapper = context.mount();
    await flushPromises();
    expect(wrapper.text()).toContain("locked-org");

    const moreButton = wrapper
      .findAll("button")
      .find((button) => button.text().includes("继续加载仓库"));
    expect(moreButton).toBeDefined();
    await moreButton!.trigger("click");
    await flushPromises();

    expect(context.store.loadGithubRepositories).toHaveBeenLastCalledWith(11);
    expect(wrapper.text()).toContain("locked-org");
    const options = wrapper.findAllComponents(NSelect)[0]!.props("options") as Array<{
      value: string;
    }>;
    expect(options.map((option) => option.value)).toEqual(["a", "b"]);
    wrapper.unmount();
  });

  it("warns about organizations that restrict third-party OAuth access", async () => {
    const context = setup();
    vi.mocked(context.store.loadGithubRepositories).mockResolvedValue({
      items: repositories,
      next_page: null,
      restricted_organizations: ["locked-org", "security-team"],
    });

    const wrapper = context.mount();
    await flushPromises();

    expect(wrapper.text()).toContain("locked-org、security-team");
    expect(wrapper.text()).toContain("限制了第三方 OAuth 应用访问");
    expect(wrapper.text()).toContain("改用 GitHub App 授权组织仓库");
    wrapper.unmount();
  });

  it("shows the GitHub App install entry when no authorization exists or GitHub needs reconnect", async () => {
    const context = setup();
    context.siteStore.siteConfig.auth.github_login_enabled = true;
    context.siteStore.siteConfig.auth.github_app_enabled = true;
    context.siteStore.siteConfig.auth.github_app_configured = true;
    context.authStore.currentUser = {
      id: "email-user-2",
      role: "user",
      has_oauth_binding: false,
      has_github_app_installation: false,
    } as never;

    const wrapper = context.mount();
    await flushPromises();

    const installButton = wrapper
      .findAll("button")
      .find((button) => button.text().includes("安装 GitHub App 授权组织仓库"));
    expect(installButton).toBeDefined();
    await installButton!.trigger("click");
    expect(context.store.installGithubApp).toHaveBeenCalledWith("/submit");
    wrapper.unmount();

    const reconnect = setup();
    reconnect.siteStore.siteConfig.auth.github_login_enabled = true;
    reconnect.siteStore.siteConfig.auth.github_app_enabled = true;
    reconnect.siteStore.siteConfig.auth.github_app_configured = true;
    reconnect.authStore.currentUser = {
      id: "oauth-user-1",
      github_login: "alice",
      has_oauth_binding: true,
      has_github_app_installation: false,
    } as never;
    vi.mocked(reconnect.store.loadGithubRepositories).mockRejectedValue(
      Object.assign(new Error("请连接 GitHub"), { code: "github_authorization_required" }),
    );
    const reconnectWrapper = reconnect.mount();
    await flushPromises();

    expect(reconnectWrapper.text()).toContain("连接 GitHub");
    expect(
      reconnectWrapper
        .findAll("button")
        .some((button) => button.text().includes("安装 GitHub App 授权组织仓库")),
    ).toBe(true);
    reconnectWrapper.unmount();
  });

  it("refreshes the user and repositories after a connected GitHub App callback", async () => {
    const context = setup();
    routeState.query = { github_app_status: "connected" };

    const wrapper = context.mount();
    await flushPromises();

    expect(messages.success).toHaveBeenCalledWith("GitHub App 安装授权已连接");
    expect(context.authStore.loadCurrentUser).toHaveBeenCalledWith({ force: true });
    expect(context.store.loadGithubRepositories).toHaveBeenCalled();
    expect(routerReplace).toHaveBeenCalledWith({ query: {} });
    wrapper.unmount();
  });

  it("supports switching to third-party OAuth providers and shows AstrBot v4.27.0 direct-clone hint", async () => {
    const context = setup();
    context.siteStore.siteConfig.auth.github_login_enabled = true;
    context.siteStore.siteConfig.auth.gitlab_login_enabled = true;
    context.siteStore.siteConfig.auth.oauth_providers = [
      {
        provider: "github",
        label: "GitHub",
        host: "github.com",
        instance_url: "https://github.com",
        enabled: true,
        configured: true,
        login_path: "/v1/auth/github/login",
      },
      {
        provider: "gitlab",
        label: "GitLab",
        host: "gitlab.com",
        instance_url: "https://gitlab.com",
        enabled: true,
        configured: true,
        login_path: "/v1/auth/oauth/gitlab/login",
      },
    ];
    vi.mocked(context.store.loadProviderRepositories).mockResolvedValue({
      items: [
        {
          id: "gl-1",
          provider: "gitlab",
          name: "astrbot_plugin_gl",
          full_name: "team/sub/astrbot_plugin_gl",
          repo: "https://gitlab.com/team/sub/astrbot_plugin_gl",
          owner: "team/sub",
          owner_type: "Group",
          description: "GitLab nested plugin",
        },
      ],
      next_page: null,
    });
    const wrapper = context.mount();
    await flushPromises();

    const dropdown = wrapper.findComponent(NDropdown);
    expect(dropdown.exists()).toBe(true);
    const options = dropdown.props("options") as Array<{ key: string; label: string }>;
    expect(options.some((item) => item.key === "gitlab")).toBe(true);
    dropdown.vm.$emit("select", "gitlab");
    await flushPromises();

    expect(context.store.loadProviderRepositories).toHaveBeenCalledWith("gitlab", 1);
    expect(wrapper.text()).toContain("v4.27.0");
    expect(
      wrapper.findAll("button").some((button) => button.text().includes("一键导入已有插件")),
    ).toBe(false);
    wrapper.unmount();
  });

  it("shows admin-only CDN whitelist option and submits cdn_whitelist for admin users", async () => {
    const context = setup();
    context.authStore.currentUser = {
      id: "admin-user-1",
      github_login: "alice_admin",
      role: "admin",
    } as never;
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      name: "astrbot_plugin_a",
      desc: "管理员插件简介",
      author: "alice_admin",
    } as never);
    vi.mocked(context.store.submitPlugin).mockResolvedValue({
      cdn_enabled: true,
      cdn_whitelist: true,
      status: "listed",
    });

    const wrapper = context.mount();
    await flushPromises();

    wrapper.findAllComponents(NSelect)[0]!.vm.$emit("update:value", "a");
    await flushPromises();

    expect(wrapper.text()).not.toContain("管理员白名单直发");
    await wrapper.get('.cdn-options [role="switch"]').trigger("click");
    await flushPromises();

    expect(wrapper.text()).toContain("管理员白名单直发");
    expect(wrapper.get("#submit-cdn-wl-state").text()).toBe("已关闭");
    const switches = wrapper.findAll('.cdn-options [role="switch"]');
    expect(switches.length).toBe(2);
    await switches[1]!.trigger("click");
    await flushPromises();
    expect(wrapper.get("#submit-cdn-wl-state").text()).toBe("已开启");
    expect(wrapper.text()).not.toContain("每次版本更新都需要审查");

    const submitButton = wrapper
      .findAll("button")
      .find((button) => button.text() === "白名单直发 CDN");
    expect(submitButton).toBeDefined();
    await submitButton!.trigger("click");
    await flushPromises();

    expect(context.store.submitPlugin).toHaveBeenCalledWith(
      expect.objectContaining({
        cdn_enabled: true,
        cdn_whitelist: true,
      }),
    );
    expect(messages.success).toHaveBeenCalledWith(
      "已开启 CDN 白名单直发，符合条件的新包将在发布时验证",
    );
    wrapper.unmount();
  });

  it("accepts third-party allowlisted HTTPS URLs in local admin direct submit mode", async () => {
    const context = setup();
    context.siteStore.siteConfig.storage_mode = "local";
    context.authStore.currentUser = {
      id: "admin-1",
      internal_username: "owner",
      role: "core_admin",
    } as never;
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      name: "astrbot_plugin_nested",
      display_name: "GitLab 插件",
      desc: "来自 GitLab 子组",
      author: "owner",
    } as never);
    const wrapper = context.mount();
    await flushPromises();

    const repoInput = wrapper.get('input[name="plugin-repo"]');
    await repoInput.setValue("https://gitlab.com/org/sub/astrbot_plugin_nested");
    const fetchButton = wrapper.findAll("button").find((button) => button.text() === "读取信息");
    await fetchButton!.trigger("click");
    await flushPromises();

    expect(context.store.fetchPluginSubmissionMetadata).toHaveBeenCalledWith(
      "https://gitlab.com/org/sub/astrbot_plugin_nested",
      "",
      false,
    );
    expect(wrapper.text()).toContain("v4.27.0");
    wrapper.unmount();
  });

  it("lets a pure email all_future collaborator pick owner repos and submits with owner_user_id", async () => {
    const context = setup();
    context.siteStore.siteConfig.market.plugin_auto_approve_enabled = true;
    context.authStore.currentUser = {
      id: "email-bob",
      public_username: "bob",
      role: "user",
      is_developer: false,
      has_oauth_binding: false,
      has_github_app_installation: false,
      can_submit_plugin: true,
      has_delegated_plugins: true,
    } as never;
    const delegatedRepo = {
      id: "repo-next",
      name: "astrbot_plugin_next",
      full_name: "my-org/astrbot_plugin_next",
      repo: "https://github.com/my-org/astrbot_plugin_next",
      owner: "my-org",
      owner_type: "Organization",
      description: "Next plugin",
      auth_source: "github_app" as const,
      installation_id: "42",
      fork: false,
      submitted: false,
    };
    vi.mocked(context.store.loadMyPluginGrants).mockResolvedValue({
      outgoing: [],
      incoming: [
        {
          id: "grant-1",
          owner_user_id: "owner-1",
          owner_username: "alice",
          owner_display_name: "Alice",
          owner_avatar_url: "",
          grantee_user_id: "email-bob",
          grantee_username: "bob",
          grantee_display_name: "Bob",
          grantee_avatar_url: "",
          scope: "all_future",
          status: "active",
          note: "",
          plugin_ids: [],
          plugins: [],
          invited_at: "2026-12-11T00:00:00Z",
          expires_at: "2026-12-18T00:00:00Z",
          accepted_at: "2026-12-11T00:00:00Z",
          ended_at: null,
          updated_at: "2026-12-11T00:00:00Z",
        },
      ],
    });
    vi.mocked(context.store.loadDelegatedGrantRepositories).mockResolvedValue({
      items: [delegatedRepo],
      has_github_app_installations: true,
    });
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      name: "astrbot_plugin_next",
      display_name: "Next Plugin",
      desc: "代主号提交",
      author: "Alice",
      repo: delegatedRepo.repo,
    } as never);
    vi.mocked(context.store.submitPlugin).mockResolvedValue({
      id: "p-next",
      cdn_enabled: false,
      status: "listed",
    });

    const wrapper = context.mount();
    await flushPromises();

    expect(wrapper.find('[data-testid="submission-owner-select"]').exists()).toBe(true);
    expect(context.store.loadDelegatedGrantRepositories).toHaveBeenCalledWith("grant-1");
    expect(wrapper.text()).toContain("提交后的插件将归属 @alice 主号名下");
    expect(wrapper.text()).not.toContain("当前账号尚未绑定 OAuth 身份");

    const selects = wrapper.findAllComponents(NSelect);
    expect(selects.length).toBeGreaterThanOrEqual(2);
    const repoSelect = selects[1]!;
    const optionLabels = (repoSelect.props("options") as Array<{ label: string }>).map(
      (option) => option.label,
    );
    expect(optionLabels[0]).toContain("[主号 GitHub App]");

    repoSelect.vm.$emit("update:value", "repo-next");
    await flushPromises();
    expect(context.store.fetchPluginSubmissionMetadata).toHaveBeenCalledWith(
      delegatedRepo.repo,
      "repo-next",
      false,
      "owner-1",
    );

    const submitButton = wrapper
      .findAll("button")
      .find((button) => button.text() === "提交并上架")!;
    expect(submitButton.attributes("disabled")).toBeUndefined();
    await submitButton.trigger("click");
    await flushPromises();

    expect(context.store.submitPlugin).toHaveBeenCalledWith(
      expect.objectContaining({
        owner_user_id: "owner-1",
        repo: delegatedRepo.repo,
        name: "astrbot_plugin_next",
      }),
    );
    const payload = vi.mocked(context.store.submitPlugin).mock.calls[0]![0];
    expect(payload).not.toHaveProperty("cdn_whitelist");
    wrapper.unmount();
  });

  it("keeps owner GitHub App repositories when the collaborator personal OAuth request fails", async () => {
    const context = setup();
    context.siteStore.siteConfig.market.plugin_auto_approve_enabled = true;
    context.authStore.currentUser = {
      id: "gitlab-bob",
      public_username: "bob",
      role: "user",
      is_developer: true,
      has_oauth_binding: true,
      has_github_app_installation: false,
    } as never;
    const delegatedRepo = {
      id: "repo-owner-app",
      name: "astrbot_plugin_owner_app",
      full_name: "my-org/astrbot_plugin_owner_app",
      repo: "https://github.com/my-org/astrbot_plugin_owner_app",
      owner: "my-org",
      owner_type: "Organization",
      description: "Owner App repo",
      auth_source: "github_app" as const,
      installation_id: "42",
      fork: false,
      submitted: false,
    };
    vi.mocked(context.store.loadMyPluginGrants).mockResolvedValue({
      outgoing: [],
      incoming: [
        {
          id: "grant-fallback",
          owner_user_id: "owner-1",
          owner_username: "alice",
          owner_display_name: "Alice",
          owner_avatar_url: "",
          grantee_user_id: "gitlab-bob",
          grantee_username: "bob",
          grantee_display_name: "Bob",
          grantee_avatar_url: "",
          scope: "all_future",
          status: "active",
          note: "",
          plugin_ids: [],
          plugins: [],
          invited_at: "2026-12-11T00:00:00Z",
          expires_at: "2026-12-18T00:00:00Z",
          accepted_at: "2026-12-11T00:00:00Z",
          ended_at: null,
          updated_at: "2026-12-11T00:00:00Z",
        },
      ],
    });
    vi.mocked(context.store.loadDelegatedGrantRepositories).mockResolvedValue({
      items: [delegatedRepo],
      has_github_app_installations: true,
    });
    vi.mocked(context.store.loadGithubRepositories).mockRejectedValue(
      Object.assign(new Error("GitHub 授权已失效，请重新连接"), {
        code: "github_authorization_required",
      }),
    );
    vi.mocked(context.store.fetchPluginSubmissionMetadata).mockResolvedValue({
      name: "astrbot_plugin_owner_app",
      display_name: "Owner App Plugin",
      desc: "主号仓库",
      author: "Alice",
      repo: delegatedRepo.repo,
    } as never);
    vi.mocked(context.store.submitPlugin).mockResolvedValue({
      id: "p-owner-app",
      cdn_enabled: false,
      status: "listed",
    });

    const wrapper = context.mount();
    await flushPromises();

    wrapper.findAllComponents(NSelect)[0]!.vm.$emit("update:value", "grant:grant-fallback");
    await flushPromises();

    expect(context.store.loadGithubRepositories).toHaveBeenCalledWith(1);
    expect(wrapper.text()).not.toContain("GitHub 授权已失效");
    expect(wrapper.text()).not.toContain("当前账号尚未绑定 OAuth 身份");

    const repoSelect = wrapper.findAllComponents(NSelect)[1]!;
    const options = repoSelect.props("options") as Array<{ label: string; value: string }>;
    expect(options).toHaveLength(1);
    expect(options[0]?.label).toContain("my-org/astrbot_plugin_owner_app");
    expect(options[0]?.label).toContain("[主号 GitHub App]");

    repoSelect.vm.$emit("update:value", "repo-owner-app");
    await flushPromises();
    const submitButton = wrapper
      .findAll("button")
      .find((button) => button.text() === "提交并上架")!;
    await submitButton.trigger("click");
    await flushPromises();

    expect(context.store.submitPlugin).toHaveBeenCalledWith(
      expect.objectContaining({
        owner_user_id: "owner-1",
        repository_id: "repo-owner-app",
        repo: delegatedRepo.repo,
      }),
    );
    wrapper.unmount();
  });

  it("hides admin whitelist switch when submitting on behalf of an owner", async () => {
    const context = setup();
    context.authStore.currentUser = {
      id: "admin-bob",
      github_login: "bob",
      role: "admin",
      is_developer: true,
      has_oauth_binding: true,
    } as never;
    vi.mocked(context.store.loadMyPluginGrants).mockResolvedValue({
      outgoing: [],
      incoming: [
        {
          id: "grant-admin",
          owner_user_id: "owner-1",
          owner_username: "alice",
          owner_display_name: "Alice",
          owner_avatar_url: "",
          grantee_user_id: "admin-bob",
          grantee_username: "bob",
          grantee_display_name: "Bob",
          grantee_avatar_url: "",
          scope: "all_future",
          status: "active",
          note: "",
          plugin_ids: [],
          plugins: [],
          invited_at: "2026-12-11T00:00:00Z",
          expires_at: "2026-12-18T00:00:00Z",
          accepted_at: "2026-12-11T00:00:00Z",
          ended_at: null,
          updated_at: "2026-12-11T00:00:00Z",
        },
      ],
    });
    vi.mocked(context.store.loadDelegatedGrantRepositories).mockResolvedValue({
      items: [],
      has_github_app_installations: false,
    });
    const wrapper = context.mount();
    await flushPromises();

    await wrapper.get('.cdn-options [role="switch"]').trigger("click");
    expect(wrapper.find(".cdn-whitelist-switch").exists()).toBe(true);

    wrapper.findAllComponents(NSelect)[0]!.vm.$emit("update:value", "grant:grant-admin");
    await flushPromises();
    expect(wrapper.find(".cdn-whitelist-switch").exists()).toBe(false);
    wrapper.unmount();
  });
  it("shows the ZIP flow for a verified user with only ZIP permission", async () => {
    const context = setup();
    routeState.query = { mode: "zip" };
    context.authStore.currentUser = {
      id: "zip-user",
      email: "zip@example.com",
      email_verified: true,
      can_submit_plugin: false,
      can_submit_zip_plugin: true,
    } as never;
    const wrapper = context.mount();
    await flushPromises();

    expect(wrapper.text()).toContain("ZIP 插件包预检");
    expect(wrapper.text()).not.toContain("需要开发者登录");
    expect(wrapper.get('.n-tabs-tab.n-tabs-tab--active[data-name="zip"]').text()).toContain(
      "上传 ZIP 发布",
    );
    wrapper.unmount();
  });

  it("links an unverified ZIP publisher to settings without requiring Git OAuth", async () => {
    const context = setup();
    routeState.query = { mode: "zip" };
    context.authStore.currentUser = {
      id: "zip-user",
      email: "zip@example.com",
      email_verified: false,
      can_submit_plugin: false,
      can_submit_zip_plugin: false,
    } as never;
    const wrapper = context.mount();
    await flushPromises();

    expect(wrapper.get('router-link[to="/settings/personal"]').text()).toContain(
      "前往设置验证邮箱",
    );
    expect(wrapper.text()).not.toContain("连接 GitHub");
    wrapper.unmount();
  });
});
