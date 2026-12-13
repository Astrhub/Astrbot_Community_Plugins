// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createTestingPinia } from "@pinia/testing";
import { createMemoryHistory, createRouter } from "vue-router";
import { describe, expect, it, vi } from "vite-plus/test";

const messageSuccess = vi.fn();
const messageError = vi.fn();
const messageWarning = vi.fn();

vi.mock("naive-ui", async (importOriginal) => {
  const original = await importOriginal<typeof import("naive-ui")>();
  return {
    ...original,
    useDialog: () => ({ warning: vi.fn(), info: vi.fn() }),
    useMessage: () => ({
      success: messageSuccess,
      error: messageError,
      warning: messageWarning,
    }),
  };
});

import PersonalSettings from "./PersonalSettings.vue";
import { usePluginStore } from "@/stores/plugins";
import type { User } from "@/types";

describe("PersonalSettings profile bio save flow", () => {
  async function mountSettings(user: User) {
    const pinia = createTestingPinia({ createSpy: vi.fn });
    const store = usePluginStore(pinia);
    store.currentUser = user;
    vi.mocked(store.loadCurrentUser).mockResolvedValue(undefined);
    vi.mocked(store.loadMyApiKeys).mockResolvedValue([]);
    vi.mocked(store.loadMySessions).mockResolvedValue([]);
    vi.mocked(store.updateProfile).mockImplementation(async (payload) => {
      const updated = { ...store.currentUser, ...payload } as User;
      store.currentUser = updated;
      return updated;
    });

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: "/", component: { template: "<div />" } },
        { path: "/settings/personal", component: { template: "<div />" } },
      ],
    });
    await router.push("/settings/personal");
    await router.isReady();

    const wrapper = mount(PersonalSettings, {
      global: {
        plugins: [pinia, router],
        stubs: { teleport: true },
      },
    });
    await flushPromises();
    return { wrapper, store };
  }

  it("loads current bio, submits normalized bio when edited, and allows explicit clear", async () => {
    const user: User = {
      id: "u1",
      public_username: "alice",
      github_name: "Alice",
      bio: "原有简介",
      role: "user",
      is_developer: false,
    };
    const { wrapper, store } = await mountSettings(user);

    const textarea = wrapper.get("#profile-bio textarea");
    expect((textarea.element as HTMLTextAreaElement).value).toBe("原有简介");

    await textarea.setValue("  维护 **AstrBot** 插件\r\n[主页](https://alice.dev)  ");
    const saveButton = wrapper.findAll("button").find((btn) => btn.text().trim() === "保存资料");
    expect(saveButton).toBeDefined();
    await saveButton!.trigger("click");
    await flushPromises();

    expect(store.updateProfile).toHaveBeenCalledWith({
      github_name: "Alice",
      bio: "维护 **AstrBot** 插件\n[主页](https://alice.dev)",
      github_refresh_interval_seconds: 3600,
    });
    expect(messageSuccess).toHaveBeenCalledWith("个人资料已保存");

    await textarea.setValue("   ");
    await saveButton!.trigger("click");
    await flushPromises();

    expect(store.updateProfile).toHaveBeenLastCalledWith({
      github_name: "Alice",
      bio: "",
      github_refresh_interval_seconds: 3600,
    });
    wrapper.unmount();
  });

  it("omits bio from updateProfile payload when bio was not modified", async () => {
    const user: User = {
      id: "u1",
      public_username: "alice",
      github_name: "Alice",
      bio: "旧标签页快照",
      role: "user",
      is_developer: false,
    };
    const { wrapper, store } = await mountSettings(user);

    // 模拟其它标签页已清空简介并刷新了当前用户信息，但本页未修改简介。
    store.currentUser = { ...user, bio: "" };

    const displayNameInput = wrapper.get('input[placeholder="你的显示名称"]');
    await displayNameInput.setValue("Alice Updated");
    const saveButton = wrapper.findAll("button").find((btn) => btn.text().trim() === "保存资料");
    expect(saveButton).toBeDefined();
    await saveButton!.trigger("click");
    await flushPromises();

    expect(store.updateProfile).toHaveBeenCalledWith({
      github_name: "Alice Updated",
      github_refresh_interval_seconds: 3600,
    });
    wrapper.unmount();
  });
});
