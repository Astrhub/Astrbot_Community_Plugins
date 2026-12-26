// @vitest-environment jsdom
import { defineComponent, nextTick } from "vue";
import { flushPromises, mount } from "@vue/test-utils";
import { createPinia, setActivePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { NConfigProvider, NDialogProvider, NMessageProvider, NSelect } from "naive-ui";
import { afterEach, describe, expect, it, vi } from "vite-plus/test";
import AuthorPage from "./AuthorPage.vue";
import { useAuthStore } from "@/stores/auth";
import { useSiteStore } from "@/stores/site";
import type { Plugin, User } from "@/types";

vi.mock("naive-ui", async (importOriginal) => {
  const original = await importOriginal<typeof import("naive-ui")>();
  const { defineComponent: defComp, h } = await import("vue");
  return {
    ...original,
    NModal: defComp({
      name: "NModal",
      props: { show: Boolean },
      setup:
        (props, { slots }) =>
        () =>
          props.show
            ? h("section", { class: "modal-stub", role: "dialog" }, [
                slots.header?.(),
                slots.default?.(),
                slots.footer?.(),
              ])
            : null,
    }),
    NDropdown: defComp({
      name: "NDropdownStub",
      props: {
        options: { type: Array, default: () => [] },
      },
      emits: ["select"],
      setup(props, { slots, emit }) {
        return () =>
          h("div", { class: "dropdown-stub" }, [
            slots.default?.(),
            h(
              "div",
              { class: "dropdown-options-stub" },
              (props.options as Array<{ key: string; label?: string }>).map((opt) =>
                h(
                  "button",
                  {
                    key: opt.key,
                    type: "button",
                    "data-dropdown-key": opt.key,
                    onClick: () => emit("select", opt.key),
                  },
                  opt.label,
                ),
              ),
            ),
          ]);
      },
    }),
  };
});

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

const listedPlugin: Plugin = {
  id: "p1",
  name: "astrbot_plugin_alpha",
  display_name: "Alpha Plugin",
  desc: "Alpha desc",
  version: "1.2.0",
  logo: "",
  author: "Alice",
  owner_username: "Alice",
  repo: "https://github.com/alice/astrbot_plugin_alpha",
  social_link: "https://alice.dev",
  tags: ["tools"],
  category: "utility",
  stars: 10,
  likes: 3,
  comments_count: 1,
  download_count: 50,
  list_index: 0,
  status: "listed",
  cdn_enabled: true,
};

const pendingPlugin: Plugin = {
  ...listedPlugin,
  id: "p2",
  name: "astrbot_plugin_beta",
  display_name: "Beta Plugin",
  social_link: "https://market.example/author/Alice",
  status: "pending",
  cdn_enabled: false,
};

const unlistedPlugin: Plugin = {
  ...listedPlugin,
  id: "p3",
  name: "astrbot_plugin_gamma",
  display_name: "Gamma Plugin",
  social_link: "https://blog.alice.dev",
  status: "unlisted",
  cdn_enabled: false,
};

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.toString();
  return input.url;
}

async function mountAuthorPage(options: {
  username?: string;
  currentUser?: User | null;
  authorPayload?: Record<string, unknown>;
  authorStatus?: number;
  myPlugins?: Plugin[];
  delegatedPlugins?: Plugin[];
  patchResponse?: { ok: boolean; body: Record<string, unknown> };
}) {
  confirmExternalOpenMock.mockReset();
  const username = options.username || "Alice";
  const authorPayload = options.authorPayload || {
    username: "Alice",
    display_name: "Alice Dev",
    bio: "",
    avatar_url: "",
    github_url: "https://github.com/alice",
    oauth_profiles: [{ provider: "github", login: "alice", url: "https://github.com/alice" }],
    items: [listedPlugin],
  };

  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = requestUrl(input);
    if (url.endsWith("/v1/me")) {
      return options.currentUser
        ? new Response(JSON.stringify(options.currentUser), { status: 200 })
        : new Response("{}", { status: 401 });
    }
    if (url.includes(`/v1/authors/${encodeURIComponent(username)}/plugins`)) {
      return new Response(JSON.stringify(authorPayload), { status: options.authorStatus ?? 200 });
    }
    if (url.endsWith("/v1/me/plugins")) {
      return new Response(
        JSON.stringify({
          items: options.myPlugins || [],
          delegated_items: options.delegatedPlugins || [],
        }),
        { status: 200 },
      );
    }
    if (url.includes("/v1/plugins/") && init?.method === "PATCH") {
      const res = options.patchResponse || {
        ok: true,
        body: { ...listedPlugin, display_name: "Alpha Renamed" },
      };
      return new Response(JSON.stringify(res.body), { status: res.ok ? 200 : 400 });
    }
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fetchMock);

  const pinia = createPinia();
  setActivePinia(pinia);
  const store = useAuthStore();
  const siteStore = useSiteStore();
  siteStore.siteConfig.web_url = "https://market.example";

  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: "/", name: "Home", component: { template: "<div />" } },
      { path: "/author/:username", name: "AuthorPage", component: { template: "<div />" } },
      {
        path: "/plugin/:username/:name",
        name: "PluginDetails",
        component: { template: "<div />" },
      },
      { path: "/submit", name: "SubmitPlugin", component: { template: "<div />" } },
      { path: "/settings/personal", name: "PersonalSettings", component: { template: "<div />" } },
    ],
  });
  await router.push(`/author/${username}`);
  await router.isReady();

  const Host = defineComponent({
    components: { NConfigProvider, NDialogProvider, NMessageProvider, AuthorPage },
    template: `
      <n-config-provider>
        <n-message-provider>
          <n-dialog-provider>
            <author-page />
          </n-dialog-provider>
        </n-message-provider>
      </n-config-provider>
    `,
  });

  const wrapper = mount(Host, {
    global: {
      plugins: [pinia, router],
      stubs: {
        AppHeader: { template: "<header />" },
        AppFooter: { template: "<footer />" },
      },
    },
  });

  await flushPromises();
  await nextTick();
  return { wrapper, fetchMock, store, siteStore, router };
}

describe("AuthorPage visitor vs owner views and external link aggregation", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([
    [200, "加载失败"],
    [404, "作者不存在"],
  ] as const)(
    "keeps malformed HTTP %i author data out of the page",
    async (authorStatus, heading) => {
      const { wrapper } = await mountAuthorPage({
        authorStatus,
        authorPayload: { username: "wrong-author", items: [listedPlugin] },
      });
      try {
        expect(wrapper.text()).toContain(heading);
        expect(wrapper.get("h1").text()).toBe("Alice");
        expect(wrapper.text()).not.toContain(listedPlugin.display_name);
      } finally {
        wrapper.unmount();
      }
    },
  );
  it("renders visitor view with aggregated top links and external open confirmation", async () => {
    const { wrapper, fetchMock } = await mountAuthorPage({
      currentUser: null,
      authorPayload: {
        username: "Alice",
        display_name: "Alice Dev",
        bio: "",
        avatar_url: "",
        github_url: "https://github.com/alice",
        oauth_profiles: [
          { provider: "github", login: "alice", url: "https://github.com/alice" },
          { provider: "gitlab", login: "alice_gl", url: "https://gitlab.com/alice_gl" },
        ],
        items: [listedPlugin],
      },
    });

    expect(wrapper.find(".owner-badge").exists()).toBe(false);
    expect(wrapper.text()).toContain("已上架插件");
    expect(wrapper.find(".status-filters").exists()).toBe(false);
    expect(wrapper.find(".author-profile-action").exists()).toBe(false);
    expect(fetchMock).not.toHaveBeenCalledWith(
      expect.stringContaining("/v1/me/plugins"),
      expect.anything(),
    );

    // Multiple bound Git profiles are aggregated into a single dropdown button.
    expect(wrapper.text()).toContain("Git 主页");
    await wrapper.get('[data-dropdown-key="https://gitlab.com/alice_gl"]').trigger("click");
    expect(confirmExternalOpenMock).toHaveBeenCalledWith("https://gitlab.com/alice_gl");

    // Distinct plugin social_link is aggregated into the top 作者主页 button with external confirmation.
    const socialLinkAnchor = wrapper
      .findAll("a.header-action-btn")
      .find((item) => item.text().includes("作者主页"));
    expect(socialLinkAnchor).toBeTruthy();
    await socialLinkAnchor!.trigger("click");
    expect(confirmExternalOpenMock).toHaveBeenCalledWith("https://alice.dev/");
    wrapper.unmount();
  });

  it("uses a direct top button with external confirmation when only one Git profile is bound", async () => {
    const { wrapper } = await mountAuthorPage({
      currentUser: null,
      authorPayload: {
        username: "Alice",
        display_name: "Alice Dev",
        bio: "",
        avatar_url: "",
        github_url: "https://github.com/alice",
        oauth_profiles: [{ provider: "github", login: "alice", url: "https://github.com/alice" }],
        items: [{ ...listedPlugin, social_link: "https://github.com/alice" }],
      },
    });

    const topLinks = wrapper.findAll("a.header-action-btn");
    expect(topLinks).toHaveLength(1);
    expect(topLinks[0]!.text()).toContain("GitHub 主页");
    await topLinks[0]!.trigger("click");
    expect(confirmExternalOpenMock).toHaveBeenCalledWith("https://github.com/alice");
    wrapper.unmount();
  });

  it("renders owner workspace with status filters and modal editing when viewing own page", async () => {
    const { wrapper, fetchMock } = await mountAuthorPage({
      currentUser: {
        id: "u1",
        public_username: "Alice",
        github_login: "alice",
        role: "user",
        is_developer: true,
      },
      myPlugins: [listedPlugin, pendingPlugin, unlistedPlugin],
    });

    expect(wrapper.get(".owner-badge").text()).toBe("本人主页");
    expect(wrapper.text()).toContain("我的插件");
    expect(wrapper.text()).toContain("Alpha Plugin");
    expect(wrapper.text()).toContain("Beta Plugin");
    expect(wrapper.text()).toContain("Gamma Plugin");

    // Pending and unlisted plugins should not render broken detail links.
    expect(wrapper.findAll(".plugin-card__detail-link")).toHaveLength(1);

    // Filter to unlisted only.
    const unlistedTab = wrapper
      .findAll(".status-filter-btn")
      .find((btn) => btn.text().includes("已下架"));
    await unlistedTab!.trigger("click");
    expect(wrapper.text()).toContain("Gamma Plugin");
    expect(wrapper.text()).not.toContain("Alpha Plugin");

    // Switch back to all and open edit modal for Alpha Plugin.
    await wrapper.findAll(".status-filter-btn")[0]!.trigger("click");
    const editBtn = wrapper.findAll("button").find((btn) => btn.text().trim() === "编辑");
    expect(editBtn).toBeTruthy();
    await editBtn!.trigger("click");
    await vi.dynamicImportSettled();
    await flushPromises();
    await nextTick();

    expect(wrapper.find(".modal-stub").exists()).toBe(true);
    await wrapper.get("input#edit-display-name-p1").setValue("Alpha Renamed");
    const saveBtn = wrapper.findAll("button").find((btn) => btn.text().includes("保存修改"));
    await saveBtn!.trigger("click");
    await flushPromises();
    await nextTick();

    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/v1/plugins/p1"),
      expect.objectContaining({ method: "PATCH" }),
    );
    expect(wrapper.find(".modal-stub").exists()).toBe(false);
    expect(wrapper.text()).toContain("Alpha Renamed");
    wrapper.unmount();
  });

  it("skips /v1/me/plugins for non-developer owners and returns OAuth bind to author page", async () => {
    const { wrapper, fetchMock, store, siteStore } = await mountAuthorPage({
      currentUser: {
        id: "u2",
        public_username: "Alice",
        role: "user",
        is_developer: false,
      },
      authorPayload: {
        username: "Alice",
        display_name: "Alice",
        bio: "",
        avatar_url: "",
        github_url: "",
        oauth_profiles: [],
        items: [],
      },
    });
    siteStore.siteConfig.auth.github_login_enabled = true;
    const oauthSpy = vi.spyOn(store, "loginWithOAuth").mockImplementation(() => undefined);
    await nextTick();

    expect(wrapper.get(".owner-badge").text()).toBe("本人主页");
    expect(wrapper.text()).toContain("验证邮箱后即可上传 ZIP 发布插件");
    expect(fetchMock).not.toHaveBeenCalledWith(
      expect.stringContaining("/v1/me/plugins"),
      expect.anything(),
    );

    const bindBtn = wrapper.findAll("button").find((btn) => btn.text().includes("绑定 GitHub"));
    expect(bindBtn).toBeTruthy();
    await bindBtn!.trigger("click");
    expect(oauthSpy).toHaveBeenCalledWith("github", "/author/Alice");
    wrapper.unmount();
  });

  it("renders public author page without waiting for slow /v1/me and allows retry on 5xx", async () => {
    let resolveMe: (value: Response) => void = () => undefined;
    let meCalls = 0;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = requestUrl(input);
      if (url.endsWith("/v1/me")) {
        meCalls += 1;
        if (meCalls === 1) {
          return new Promise<Response>((resolve) => {
            resolveMe = resolve;
          });
        }
        return new Response(
          JSON.stringify({
            id: "u1",
            public_username: "Alice",
            role: "user",
            is_developer: true,
          }),
          { status: 200 },
        );
      }
      if (url.includes("/v1/authors/Alice/plugins")) {
        return new Response(
          JSON.stringify({
            username: "Alice",
            display_name: "Alice Dev",
            bio: "",
            avatar_url: "",
            github_url: "",
            oauth_profiles: [],
            items: [listedPlugin],
          }),
          { status: 200 },
        );
      }
      if (url.endsWith("/v1/me/plugins")) {
        return new Response(JSON.stringify({ items: [listedPlugin, pendingPlugin] }), {
          status: 200,
        });
      }
      return new Response("{}", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const pinia = createPinia();
    setActivePinia(pinia);
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", name: "Home", component: { template: "<div />" } },
        { path: "/author/:username", name: "AuthorPage", component: { template: "<div />" } },
        {
          path: "/plugin/:username/:name",
          name: "PluginDetails",
          component: { template: "<div />" },
        },
        { path: "/submit", name: "SubmitPlugin", component: { template: "<div />" } },
        {
          path: "/settings/personal",
          name: "PersonalSettings",
          component: { template: "<div />" },
        },
      ],
    });
    await router.push("/author/Alice");
    await router.isReady();

    const Host = defineComponent({
      components: { NConfigProvider, NDialogProvider, NMessageProvider, AuthorPage },
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <author-page />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });
    const wrapper = mount(Host, {
      global: {
        plugins: [pinia, router],
        stubs: { AppHeader: { template: "<header />" }, AppFooter: { template: "<footer />" } },
      },
    });
    await flushPromises();
    await nextTick();

    // Public author page renders immediately while /v1/me is still pending.
    expect(wrapper.text()).toContain("Alice Dev");
    expect(wrapper.text()).toContain("Alpha Plugin");

    // Transient 500 surfaces retry alert instead of silently hiding auth failure.
    resolveMe(new Response("{}", { status: 500 }));
    await flushPromises();
    await nextTick();
    expect(wrapper.text()).toContain("重试验证");

    const retryBtn = wrapper.findAll("button").find((btn) => btn.text().includes("重试验证"));
    await retryBtn!.trigger("click");
    await flushPromises();
    await nextTick();

    expect(wrapper.get(".owner-badge").text()).toBe("本人主页");
    expect(wrapper.text()).toContain("Beta Plugin");
    wrapper.unmount();
  });

  it("keeps the confirmed whitelist through stale refreshes, double clicks and failed saves", async () => {
    const { wrapper, fetchMock } = await mountAuthorPage({
      currentUser: { id: "u1", public_username: "Alice", role: "admin", is_developer: true },
      myPlugins: [listedPlugin],
    });
    await wrapper
      .findAll("button")
      .find((b) => b.text() === "编辑")!
      .trigger("click");
    await vi.dynamicImportSettled();
    await flushPromises();
    const control = wrapper.get('[aria-labelledby="modal-cdn-wl-label-p1"]');
    const state = wrapper.get("#modal-cdn-wl-state-p1");
    expect(control.attributes("aria-checked")).toBe("false");

    const refresh = Promise.withResolvers<Response>();
    const patch = Promise.withResolvers<Response>();
    fetchMock.mockReturnValueOnce(refresh.promise).mockReturnValueOnce(patch.promise);
    await wrapper.get('button[aria-label="刷新插件列表"]').trigger("click");
    await control.trigger("click");
    await control.trigger("click");
    const patches = () => fetchMock.mock.calls.filter(([, init]) => init?.method === "PATCH");
    const patchBody = (index: number): unknown => {
      const body = patches()[index]?.[1]?.body;
      if (typeof body !== "string") throw new TypeError("Expected a JSON string in the PATCH body");
      return JSON.parse(body);
    };
    expect(patches()).toHaveLength(1);
    expect(patchBody(0)).toEqual({ enabled: true, whitelist: true });
    expect(state.text()).toBe("保存中…");
    expect(control.attributes("aria-checked")).toBe("false");

    patch.resolve(Response.json({ ...listedPlugin, cdn_whitelist: true }));
    await flushPromises();
    refresh.resolve(Response.json({ items: [listedPlugin] }));
    await flushPromises();
    expect(control.attributes("aria-checked")).toBe("true");
    expect(state.text()).toBe("已开启");

    fetchMock.mockResolvedValueOnce(Response.json({ error: "保存失败" }, { status: 409 }));
    await control.trigger("click");
    await flushPromises();
    expect(patchBody(1)).toEqual({ enabled: true, whitelist: false });
    expect(control.attributes("aria-checked")).toBe("true");
    expect(state.text()).toBe("已开启");
    expect(wrapper.get(".owner-card-meta").text()).toContain("白名单直发已开启");
    wrapper.unmount();
  });

  it("ignores stale refresh results that started before a plugin mutation", async () => {
    let resolveDelayedRefresh: (value: Response) => void = () => undefined;
    let myPluginsCall = 0;

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = requestUrl(input);
      if (url.endsWith("/v1/me")) {
        return new Response(
          JSON.stringify({
            id: "u1",
            public_username: "Alice",
            role: "user",
            is_developer: true,
          }),
          { status: 200 },
        );
      }
      if (url.includes("/v1/authors/Alice/plugins")) {
        return new Response(
          JSON.stringify({
            username: "Alice",
            display_name: "Alice Dev",
            bio: "",
            avatar_url: "",
            github_url: "",
            oauth_profiles: [],
            items: [listedPlugin],
          }),
          { status: 200 },
        );
      }
      if (url.endsWith("/v1/me/plugins")) {
        myPluginsCall += 1;
        if (myPluginsCall === 1) {
          return new Response(JSON.stringify({ items: [listedPlugin] }), { status: 200 });
        }
        return new Promise<Response>((resolve) => {
          resolveDelayedRefresh = resolve;
        });
      }
      if (url.includes("/v1/plugins/p1") && init?.method === "PATCH") {
        return new Response(JSON.stringify({ ...listedPlugin, display_name: "Mutated Name" }), {
          status: 200,
        });
      }
      return new Response("{}", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const pinia = createPinia();
    setActivePinia(pinia);
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", name: "Home", component: { template: "<div />" } },
        { path: "/author/:username", name: "AuthorPage", component: { template: "<div />" } },
        {
          path: "/plugin/:username/:name",
          name: "PluginDetails",
          component: { template: "<div />" },
        },
        { path: "/submit", name: "SubmitPlugin", component: { template: "<div />" } },
        {
          path: "/settings/personal",
          name: "PersonalSettings",
          component: { template: "<div />" },
        },
      ],
    });
    await router.push("/author/Alice");
    await router.isReady();

    const Host = defineComponent({
      components: { NConfigProvider, NDialogProvider, NMessageProvider, AuthorPage },
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <author-page />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });
    const wrapper = mount(Host, {
      global: {
        plugins: [pinia, router],
        stubs: { AppHeader: { template: "<header />" }, AppFooter: { template: "<footer />" } },
      },
    });
    await flushPromises();
    await nextTick();

    // Start a slow refresh BEFORE editing.
    await wrapper.get('button[aria-label="刷新插件列表"]').trigger("click");
    const editBtn = wrapper.findAll("button").find((btn) => btn.text().trim() === "编辑");
    await editBtn!.trigger("click");
    await vi.dynamicImportSettled();
    await flushPromises();
    await nextTick();

    await wrapper.get("input#edit-display-name-p1").setValue("Mutated Name");
    const saveBtn = wrapper.findAll("button").find((btn) => btn.text().includes("保存修改"));
    await saveBtn!.trigger("click");
    await flushPromises();
    await nextTick();
    expect(wrapper.text()).toContain("Mutated Name");

    // Stale refresh returns older data afterward and must NOT revert the saved name.
    resolveDelayedRefresh(new Response(JSON.stringify({ items: [listedPlugin] }), { status: 200 }));
    await flushPromises();
    await nextTick();
    expect(wrapper.text()).toContain("Mutated Name");
    expect(wrapper.text()).not.toContain("Alpha Plugin");
    wrapper.unmount();
  });

  it("does not leak an in-flight mutation onto another author page after navigation", async () => {
    let resolvePatch: (value: Response) => void = () => undefined;
    const bobPlugin: Plugin = {
      ...listedPlugin,
      id: "bob-1",
      name: "astrbot_plugin_bob",
      display_name: "Bob Plugin",
      author: "Bob",
      owner_username: "Bob",
    };

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = requestUrl(input);
      if (url.endsWith("/v1/me")) {
        return new Response(
          JSON.stringify({
            id: "u1",
            public_username: "Alice",
            role: "user",
            is_developer: true,
          }),
          { status: 200 },
        );
      }
      if (url.includes("/v1/authors/Alice/plugins")) {
        return new Response(
          JSON.stringify({
            username: "Alice",
            display_name: "Alice Dev",
            bio: "",
            avatar_url: "",
            github_url: "",
            oauth_profiles: [],
            items: [listedPlugin],
          }),
          { status: 200 },
        );
      }
      if (url.includes("/v1/authors/Bob/plugins")) {
        return new Response(
          JSON.stringify({
            username: "Bob",
            display_name: "Bob Dev",
            bio: "",
            avatar_url: "",
            github_url: "",
            oauth_profiles: [],
            items: [bobPlugin],
          }),
          { status: 200 },
        );
      }
      if (url.endsWith("/v1/me/plugins")) {
        return new Response(JSON.stringify({ items: [listedPlugin] }), { status: 200 });
      }
      if (url.includes("/v1/plugins/p1") && init?.method === "PATCH") {
        return new Promise<Response>((resolve) => {
          resolvePatch = resolve;
        });
      }
      return new Response("{}", { status: 404 });
    });
    vi.stubGlobal("fetch", fetchMock);

    const pinia = createPinia();
    setActivePinia(pinia);
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", name: "Home", component: { template: "<div />" } },
        { path: "/author/:username", name: "AuthorPage", component: { template: "<div />" } },
        {
          path: "/plugin/:username/:name",
          name: "PluginDetails",
          component: { template: "<div />" },
        },
        { path: "/submit", name: "SubmitPlugin", component: { template: "<div />" } },
        {
          path: "/settings/personal",
          name: "PersonalSettings",
          component: { template: "<div />" },
        },
      ],
    });
    await router.push("/author/Alice");
    await router.isReady();

    const Host = defineComponent({
      components: { NConfigProvider, NDialogProvider, NMessageProvider, AuthorPage },
      template: `
        <n-config-provider>
          <n-message-provider>
            <n-dialog-provider>
              <author-page />
            </n-dialog-provider>
          </n-message-provider>
        </n-config-provider>
      `,
    });
    const wrapper = mount(Host, {
      global: {
        plugins: [pinia, router],
        stubs: { AppHeader: { template: "<header />" }, AppFooter: { template: "<footer />" } },
      },
    });
    await flushPromises();
    await nextTick();

    const editBtn = wrapper.findAll("button").find((btn) => btn.text().trim() === "编辑");
    await editBtn!.trigger("click");
    await vi.dynamicImportSettled();
    await flushPromises();
    await nextTick();
    await wrapper.get("input#edit-display-name-p1").setValue("Alice Late Save");
    const saveBtn = wrapper.findAll("button").find((btn) => btn.text().includes("保存修改"));
    await saveBtn!.trigger("click");

    // Navigate to Bob while Alice's PATCH is still pending.
    await router.push("/author/Bob");
    await flushPromises();
    await nextTick();
    expect(wrapper.text()).toContain("Bob Plugin");

    resolvePatch(
      new Response(JSON.stringify({ ...listedPlugin, display_name: "Alice Late Save" }), {
        status: 200,
      }),
    );
    await flushPromises();
    await nextTick();

    expect(wrapper.text()).toContain("Bob Plugin");
    expect(wrapper.text()).not.toContain("Alice Late Save");
    wrapper.unmount();
  });

  it("allows owner to switch official category directly on own author page and hides it for visitors", async () => {
    const { wrapper: visitorWrapper } = await mountAuthorPage({
      currentUser: null,
      authorPayload: {
        username: "Alice",
        display_name: "Alice Dev",
        bio: "",
        avatar_url: "",
        github_url: "",
        oauth_profiles: [],
        items: [listedPlugin],
      },
    });
    expect(visitorWrapper.find(".owner-card-category-row").exists()).toBe(false);
    visitorWrapper.unmount();

    const { wrapper, fetchMock } = await mountAuthorPage({
      currentUser: {
        id: "u1",
        public_username: "Alice",
        github_login: "alice",
        role: "user",
        is_developer: true,
      },
      myPlugins: [listedPlugin],
      patchResponse: {
        ok: true,
        body: { ...listedPlugin, category: "media" },
      },
    });

    expect(wrapper.find(".owner-card-category-row").exists()).toBe(true);
    expect(wrapper.text()).toContain("官方分类");
    const categorySelect = wrapper.findComponent(NSelect);
    expect(categorySelect.exists()).toBe(true);
    expect(categorySelect.props("value")).toBe("utility");

    categorySelect.vm.$emit("update:value", "media");
    await flushPromises();
    await nextTick();

    const patchCall = fetchMock.mock.calls.find(
      ([input, init]) => requestUrl(input).includes("/v1/plugins/p1") && init?.method === "PATCH",
    );
    expect(patchCall).toBeTruthy();
    const rawBody = patchCall?.[1]?.body;
    expect(typeof rawBody).toBe("string");
    expect(JSON.parse(rawBody as string)).toEqual({ category: "media" });
    expect(categorySelect.props("value")).toBe("media");
    wrapper.unmount();
  });

  it("loads delegated plugins for pure email collaborator with owner badge and no whitelist chip", async () => {
    const delegatedPlugin: Plugin = {
      ...listedPlugin,
      id: "p9",
      name: "astrbot_plugin_delegated",
      display_name: "Delegated Plugin",
      owner_username: "Bob",
      management_role: "collaborator",
      delegated_grant_id: "grant_9",
      delegated_scope: "selected",
      delegated_owner_user_id: "u-bob",
      delegated_owner_username: "Bob",
      delegated_owner_display_name: "Bob Dev",
      cdn_enabled: true,
      cdn_whitelist: true,
      cdn_state: "blocked",
      last_error_code: "git_binding_changed",
    };
    const { wrapper, fetchMock } = await mountAuthorPage({
      currentUser: {
        id: "u2",
        public_username: "Alice",
        role: "user",
        is_developer: false,
        has_delegated_plugins: true,
        can_submit_plugin: false,
      },
      authorPayload: {
        username: "Alice",
        display_name: "Alice",
        bio: "",
        avatar_url: "",
        github_url: "",
        oauth_profiles: [],
        items: [],
      },
      delegatedPlugins: [delegatedPlugin],
    });

    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining("/v1/me/plugins"),
      expect.anything(),
    );
    expect(wrapper.text()).toContain("协助管理的插件");
    expect(wrapper.text()).toContain("Delegated Plugin");
    expect(wrapper.get(".delegated-plugins .cdn-blocked-notice").text()).toContain(
      "git_binding_changed",
    );
    expect(wrapper.get(".delegated-owner-badge").text()).toBe("由 @Bob 授权");
    expect(wrapper.get('a[href="/settings/personal?section=collaboration"]').text()).toContain(
      "管理协作授权",
    );
    expect(wrapper.find(".cdn-chip--whitelist").exists()).toBe(false);
    expect(wrapper.text()).not.toContain("白名单直发");
    expect(wrapper.find('button[aria-label="刷新插件列表"]').exists()).toBe(true);

    const editButton = wrapper
      .findAll(".delegated-plugins button")
      .find((btn) => btn.text().trim() === "编辑")!;
    await editButton.trigger("click");
    await vi.dynamicImportSettled();
    await flushPromises();
    expect(wrapper.get(".collaborator-note").text()).toContain("由 @Bob 授权");
    expect(wrapper.find('[aria-labelledby="modal-cdn-wl-label-p9"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("still skips /v1/me/plugins for non-developer without delegated plugins", async () => {
    const { wrapper, fetchMock } = await mountAuthorPage({
      currentUser: {
        id: "u3",
        public_username: "Alice",
        role: "user",
        is_developer: false,
        has_delegated_plugins: false,
      },
      authorPayload: {
        username: "Alice",
        display_name: "Alice",
        bio: "",
        avatar_url: "",
        github_url: "",
        oauth_profiles: [],
        items: [],
      },
    });

    expect(fetchMock).not.toHaveBeenCalledWith(
      expect.stringContaining("/v1/me/plugins"),
      expect.anything(),
    );
    expect(wrapper.find(".delegated-plugins").exists()).toBe(false);
    expect(wrapper.find('button[aria-label="刷新插件列表"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("renders author Markdown bio, intercepts external links, and allows mailto/modifier clicks", async () => {
    const { wrapper } = await mountAuthorPage({
      currentUser: null,
      authorPayload: {
        username: "Alice",
        display_name: "Alice Dev",
        avatar_url: "",
        github_url: "",
        bio: "维护 **AstrBot** 插件，查看 [我的站点](https://alice.dev) 或 [发邮件](mailto:alice@example.com) ![图](https://evil.example/x.png)",
        oauth_profiles: [],
        items: [listedPlugin],
      },
    });

    const bioRoot = wrapper.find(".author-bio-content");
    expect(bioRoot.exists()).toBe(true);
    expect(bioRoot.find("strong").text()).toBe("AstrBot");
    expect(bioRoot.find("img").exists()).toBe(false);
    expect(wrapper.findAll("h1")).toHaveLength(1);
    expect(wrapper.find(".author-bio-edit-link").exists()).toBe(false);

    const externalLink = bioRoot.get('a[href="https://alice.dev/"]');
    await externalLink.trigger("click", { button: 0 });
    expect(confirmExternalOpenMock).toHaveBeenCalledTimes(1);
    expect(confirmExternalOpenMock).toHaveBeenCalledWith("https://alice.dev/");

    await externalLink.trigger("click", { button: 0, ctrlKey: true });
    expect(confirmExternalOpenMock).toHaveBeenCalledTimes(1);

    const mailtoLink = bioRoot.get('a[href="mailto:alice@example.com"]');
    await mailtoLink.trigger("click", { button: 0 });
    expect(confirmExternalOpenMock).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it("shows bio quick-edit link on own profile for both empty and populated bio", async () => {
    const emptyMount = await mountAuthorPage({
      currentUser: {
        id: "u1",
        public_username: "Alice",
        github_name: "Alice Dev",
        bio: "",
        role: "user",
        is_developer: false,
      },
      authorPayload: {
        username: "Alice",
        display_name: "Alice Dev",
        avatar_url: "",
        github_url: "",
        bio: "",
        oauth_profiles: [],
        items: [],
      },
    });

    const addLink = emptyMount.wrapper.find(".author-bio-placeholder");
    expect(addLink.exists()).toBe(true);
    expect(addLink.attributes("href")).toBe("/settings/personal#profile-bio");
    emptyMount.wrapper.unmount();

    const filledMount = await mountAuthorPage({
      currentUser: {
        id: "u1",
        public_username: "Alice",
        github_name: "Alice Dev",
        bio: "这是来自实时账号状态的 *个人简介*",
        role: "user",
        is_developer: false,
      },
      authorPayload: {
        username: "Alice",
        display_name: "Alice Dev",
        avatar_url: "",
        github_url: "",
        bio: "旧简介",
        oauth_profiles: [],
        items: [],
      },
    });

    expect(filledMount.wrapper.find(".author-bio-content em").text()).toBe("个人简介");
    const editLink = filledMount.wrapper.find(".author-bio-edit-link");
    expect(editLink.exists()).toBe(true);
    expect(editLink.attributes("href")).toBe("/settings/personal#profile-bio");
    filledMount.wrapper.unmount();
  });

  it("clears the blocked notice after disabling CDN", async () => {
    const { wrapper } = await mountAuthorPage({
      currentUser: { id: "u1", public_username: "Alice", role: "user", is_developer: true },
      myPlugins: [
        {
          ...pendingPlugin,
          cdn_enabled: true,
          cdn_state: "blocked",
          last_error_code: "plugin_name_invalid",
        },
        { ...listedPlugin, cdn_state: "queued" },
      ],
      patchResponse: { ok: true, body: { ...pendingPlugin, cdn_enabled: false } },
    });
    try {
      expect(wrapper.findAll(".cdn-blocked-notice")).toHaveLength(1);
      expect(wrapper.text()).toContain("CDN 送审受阻");
      expect(wrapper.text()).toContain("plugin_name_invalid");
      expect(wrapper.text()).toContain("允许大小写混用");
      const card = wrapper.get(".cdn-chip--blocked").element.closest(".owner-card-toolbar")!;
      expect(card.textContent).not.toContain("审查中");
      card.querySelector("button")!.click();
      await vi.dynamicImportSettled();
      await flushPromises();
      await wrapper.get('[aria-labelledby="modal-cdn-label-p2"]').trigger("click");
      await flushPromises();
      expect(wrapper.text()).toContain("CDN 未开启");
      expect(wrapper.find(".cdn-blocked-notice").exists()).toBe(false);
    } finally {
      wrapper.unmount();
    }
  });

  it.each([false, true])(
    "routes ZIP-only publishers to ZIP (developer: %s)",
    async (isDeveloper) => {
      const { wrapper } = await mountAuthorPage({
        currentUser: {
          id: "u-zip",
          public_username: "Alice",
          role: "user",
          is_developer: isDeveloper,
          email: "zip@example.com",
          email_verified: true,
          can_submit_plugin: false,
          can_submit_zip_plugin: true,
        },
      });

      const zipLink = wrapper.findAll('a[href="/submit?mode=zip"]');
      expect(zipLink.length).toBeGreaterThan(0);
      expect(wrapper.find('a[href="/submit?mode=git"]').exists()).toBe(false);
      expect(wrapper.text()).toContain("上传 ZIP 发布");
      if (!isDeveloper) {
        expect(wrapper.text()).toContain("当前账号已验证邮箱，可直接上传 ZIP 发布插件");
        expect(wrapper.text()).not.toContain("验证邮箱后即可上传 ZIP 发布插件");
      }
      wrapper.unmount();
    },
  );
});
