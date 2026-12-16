// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createTestingPinia } from "@pinia/testing";
import { createMemoryHistory, createRouter } from "vue-router";
import { NSelect } from "naive-ui";
import { beforeEach, describe, expect, it, vi } from "vite-plus/test";
import PersonalSettings from "@/views/PersonalSettings.vue";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import type { Plugin, PluginManagementGrant, User } from "@/types";
import PluginCollaborationSection from "./PluginCollaborationSection.vue";

const dialogWarning = vi.hoisted(() => vi.fn());
const messages = vi.hoisted(() => ({
  success: vi.fn(),
  info: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
}));

vi.mock("naive-ui", async (importOriginal) => ({
  ...(await importOriginal<typeof import("naive-ui")>()),
  useDialog: () => ({ warning: dialogWarning }),
  useMessage: () => messages,
}));

const ownerPlugin: Plugin = {
  id: "p1",
  name: "astrbot_plugin_demo",
  display_name: "Demo",
  version: "1.0.0",
  logo: "",
  tags: [],
  category: "utility",
  stars: 0,
  likes: 0,
  comments_count: 0,
  list_index: 0,
  status: "listed",
};

function makeGrant(patch: Partial<PluginManagementGrant> = {}): PluginManagementGrant {
  return {
    id: "grant_1",
    owner_user_id: "alice",
    owner_username: "alice",
    owner_display_name: "Alice",
    owner_avatar_url: "",
    grantee_user_id: "bob",
    grantee_username: "bob",
    grantee_display_name: "Bob",
    grantee_avatar_url: "",
    scope: "selected",
    status: "pending",
    note: "协助维护",
    plugin_ids: ["p1"],
    plugins: [
      {
        id: "p1",
        name: "astrbot_plugin_demo",
        display_name: "Demo",
        status: "listed",
        cdn_enabled: true,
      },
    ],
    invited_at: "2026-12-11T00:00:00Z",
    expires_at: "2026-12-18T00:00:00Z",
    accepted_at: null,
    ended_at: null,
    updated_at: "2026-12-11T00:00:00Z",
    ...patch,
  };
}

function mountSection(propsOverride: Record<string, unknown> = {}) {
  const pinia = createTestingPinia({ createSpy: vi.fn });
  const wrapper = mount(PluginCollaborationSection, {
    props: {
      grants: { outgoing: [], incoming: [] },
      ownedPlugins: [ownerPlugin],
      isDeveloper: true,
      ...propsOverride,
    },
    global: {
      plugins: [pinia],
      stubs: {
        teleport: true,
        RouterLink: { props: ["to"], template: '<a :href="to"><slot /></a>' },
      },
    },
  });
  return { wrapper, pinia };
}

describe("PluginCollaborationSection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows pending incoming invitation prominently and emits accept and decline", async () => {
    const grant = makeGrant();
    const { wrapper } = mountSection({ grants: { incoming: [grant], outgoing: [] } });

    expect(wrapper.text()).toContain("你有 1 条待处理的协作邀请");
    expect(wrapper.text()).toContain("协助维护");
    expect(wrapper.text()).toContain("Demo");

    const accept = wrapper.findAll("button").find((btn) => btn.text() === "接受邀请")!;
    await accept.trigger("click");
    const decline = wrapper.findAll("button").find((btn) => btn.text() === "拒绝")!;
    await decline.trigger("click");

    expect(wrapper.emitted("accept")).toEqual([[grant]]);
    expect(wrapper.emitted("decline")).toEqual([[grant]]);
    wrapper.unmount();
  });

  it("emits leave for active incoming grant and router-link for all_future submission", async () => {
    const grant = makeGrant({ status: "active", scope: "all_future", plugin_ids: [], plugins: [] });
    const { wrapper } = mountSection({ grants: { incoming: [grant], outgoing: [] } });

    const submitLink = wrapper.get('a[href="/submit"]');
    expect(submitLink.text()).toContain("代主号提交插件");
    const leave = wrapper.findAll("button").find((btn) => btn.text() === "退出协作")!;
    await leave.trigger("click");
    expect(wrapper.emitted("leave")).toEqual([[grant]]);
    wrapper.unmount();
  });

  it("validates invite plugin selection and emits selected and all_future invites", async () => {
    const { wrapper } = mountSection();
    await wrapper.get('[data-testid="invite-username"] input').setValue("carol");
    await wrapper.find("form.invite-form").trigger("submit");
    expect(messages.warning).toHaveBeenCalledWith(
      "请选择至少一个要授权的插件，或切换为全部插件授权",
    );
    expect(wrapper.emitted("invite")).toBeUndefined();

    const pluginSelect = wrapper
      .findAllComponents(NSelect)
      .find((select) => select.attributes("data-testid") === "invite-plugins")!;
    pluginSelect.vm.$emit("update:value", ["p1"]);
    await wrapper.find("form.invite-form").trigger("submit");
    expect(wrapper.emitted("invite")?.[0]?.[0]).toMatchObject({
      grantee_username: "carol",
      scope: "selected",
      plugin_ids: ["p1"],
    });

    const firstInvite = wrapper.emitted("invite")![0]![0] as { onCompleted: () => void };
    firstInvite.onCompleted();
    await wrapper.get('[data-testid="invite-username"] input').setValue("carol");
    await wrapper.findAll('input[type="radio"]')[1]!.setValue(true);
    await wrapper.find("form.invite-form").trigger("submit");
    const invites = wrapper.emitted("invite")!;
    expect(invites[1]?.[0]).toMatchObject({
      grantee_username: "carol",
      scope: "all_future",
      plugin_ids: [],
    });
    wrapper.unmount();
  });

  it("blocks clearing all plugins in edit modal and emits scope updates and revoke", async () => {
    const grant = makeGrant({ status: "active" });
    const { wrapper } = mountSection({ grants: { incoming: [], outgoing: [grant] } });

    const editButton = wrapper.findAll("button").find((btn) => btn.text() === "编辑范围")!;
    await editButton.trigger("click");
    const editSelect = wrapper
      .findAllComponents(NSelect)
      .find((select) => select.attributes("data-testid") === "edit-plugins")!;
    editSelect.vm.$emit("update:value", []);
    await flushPromises();

    const saveButton = wrapper.findAll("button").find((btn) => btn.text() === "保存范围")!;
    await saveButton.trigger("click");
    expect(messages.warning).toHaveBeenCalledWith(
      "指定插件授权至少需要保留一个插件，如需移除全部权限请直接撤销授权",
    );
    expect(wrapper.emitted("update")).toBeUndefined();

    editSelect.vm.$emit("update:value", ["p1"]);
    await saveButton.trigger("click");
    expect(wrapper.emitted("update")?.[0]?.[0]).toMatchObject({
      grantId: "grant_1",
      scope: "selected",
      plugin_ids: ["p1"],
    });

    const revokeButton = wrapper.findAll("button").find((btn) => btn.text() === "撤销授权")!;
    await revokeButton.trigger("click");
    expect(wrapper.emitted("revoke")).toEqual([[grant]]);
    wrapper.unmount();
  });
});

describe("PersonalSettings collaboration deep link", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("activates collaboration tab from ?section=collaboration and refreshes current user after accept", async () => {
    const grant = makeGrant();
    const user: User = {
      id: "bob",
      public_username: "bob",
      role: "user",
      is_developer: false,
      has_delegated_plugins: false,
    };
    const pinia = createTestingPinia({ createSpy: vi.fn });
    const store = usePluginStore(pinia);
    const authStore = useAuthStore(pinia);
    authStore.currentUser = user;
    vi.mocked(authStore.loadCurrentUser).mockResolvedValue(undefined);
    vi.mocked(store.loadMyApiKeys).mockResolvedValue([]);
    vi.mocked(authStore.loadMySessions).mockResolvedValue([]);
    vi.mocked(store.loadMyPluginGrants).mockResolvedValue({ outgoing: [], incoming: [grant] });
    vi.mocked(store.acceptPluginGrant).mockResolvedValue({ ...grant, status: "active" });

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<div />" } },
        { path: "/settings/personal", component: { template: "<div />" } },
      ],
    });
    await router.push("/settings/personal?section=collaboration");
    await router.isReady();

    const wrapper = mount(PersonalSettings, {
      global: {
        plugins: [pinia, router],
        stubs: { teleport: true },
      },
    });
    await flushPromises();

    expect(store.loadMyPluginGrants).toHaveBeenCalled();
    expect(wrapper.text()).toContain("协同管理");
    expect(wrapper.text()).toContain("收到的协作邀请与授权（1）");

    const accept = wrapper.findAll("button").find((btn) => btn.text() === "接受邀请")!;
    await accept.trigger("click");
    await flushPromises();

    expect(store.acceptPluginGrant).toHaveBeenCalledWith("grant_1");
    expect(authStore.loadCurrentUser).toHaveBeenCalledWith({ force: true });
    wrapper.unmount();
  });

  it("confirms leave dialog before calling leavePluginGrant", async () => {
    const grant = makeGrant({ status: "active" });
    const pinia = createTestingPinia({ createSpy: vi.fn });
    const store = usePluginStore(pinia);
    const authStore = useAuthStore(pinia);
    authStore.currentUser = {
      id: "bob",
      public_username: "bob",
      role: "user",
      is_developer: false,
    };
    vi.mocked(authStore.loadCurrentUser).mockResolvedValue(undefined);
    vi.mocked(store.loadMyApiKeys).mockResolvedValue([]);
    vi.mocked(authStore.loadMySessions).mockResolvedValue([]);
    vi.mocked(store.loadMyPluginGrants).mockResolvedValue({ outgoing: [], incoming: [grant] });
    vi.mocked(store.leavePluginGrant).mockResolvedValue({ ...grant, status: "left" });

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<div />" } },
        { path: "/settings/personal", component: { template: "<div />" } },
      ],
    });
    await router.push("/settings/personal?section=collaboration");
    await router.isReady();

    const wrapper = mount(PersonalSettings, {
      global: { plugins: [pinia, router], stubs: { teleport: true } },
    });
    await flushPromises();

    const leave = wrapper.findAll("button").find((btn) => btn.text() === "退出协作")!;
    await leave.trigger("click");
    expect(dialogWarning).toHaveBeenCalledTimes(1);
    const options = dialogWarning.mock.calls[0]![0] as { onPositiveClick: () => Promise<void> };
    await options.onPositiveClick();
    await flushPromises();

    expect(store.leavePluginGrant).toHaveBeenCalledWith("grant_1");
    expect(authStore.loadCurrentUser).toHaveBeenCalledWith({ force: true });
    wrapper.unmount();
  });
});
