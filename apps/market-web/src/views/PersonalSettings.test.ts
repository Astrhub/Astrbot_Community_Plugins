// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { nextTick } from "vue";
import { createTestingPinia } from "@pinia/testing";
import { disposePinia } from "pinia";
import { createMemoryHistory, createRouter } from "vue-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";

const messageSuccess = vi.fn();
const messageError = vi.fn();
const messageWarning = vi.fn();
const dialogWarning = vi.fn();
const dialogInfo = vi.fn();

vi.mock("naive-ui", async (importOriginal) => {
  const original = await importOriginal<typeof import("naive-ui")>();
  return {
    ...original,
    useDialog: () => ({ warning: dialogWarning, info: dialogInfo }),
    useMessage: () => ({
      success: messageSuccess,
      error: messageError,
      warning: messageWarning,
    }),
  };
});

import PersonalSettings from "./PersonalSettings.vue";
import SessionDeviceManager from "@/components/settings/SessionDeviceManager.vue";
import AccessKeyManager from "@/components/settings/AccessKeyManager.vue";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import type { CreatedApiKey, User, UserSession } from "@/types";

const aliceUser: User = {
  id: "u-alice",
  public_username: "alice",
  github_name: "Alice",
  bio: "A 的简介",
  role: "user",
  is_developer: false,
};

const bobUser: User = {
  ...aliceUser,
  id: "u-bob",
  public_username: "bob",
  github_name: "Bob",
  bio: "B 的简介",
};

function makeSession(id: string, label: string, isCurrent: boolean): UserSession {
  return {
    id,
    trusted: isCurrent,
    device_label: label,
    ip_address: "127.0.0.1",
    created_at: "2026-01-01T00:00:00Z",
    last_seen_at: "2026-01-02T00:00:00Z",
    expires_at: "2027-01-01T00:00:00Z",
    is_current: isCurrent,
  };
}

const aliceSessions = [
  makeSession("alice-current", "Alice 当前设备", true),
  makeSession("alice-other", "Alice 手机", false),
];
const bobSessions = [
  makeSession("bob-current", "Bob 当前设备", true),
  makeSession("bob-other", "Bob 平板", false),
];

function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

interface TestDialogOptions {
  title?: string;
  onPositiveClick?: () => unknown;
  onAfterLeave?: () => void;
}

function warningOptions(index = 0): TestDialogOptions {
  return (dialogWarning.mock.calls[index]?.[0] ?? {}) as TestDialogOptions;
}

const cleanups: Array<() => void> = [];

interface MountSettingsOptions {
  beforeMount?: (store: ReturnType<typeof useAuthStore>) => void;
}

async function mountSettings(user: User | null = aliceUser, options: MountSettingsOptions = {}) {
  const pinia = createTestingPinia({ createSpy: vi.fn });
  const pluginStore = usePluginStore(pinia);
  const store = useAuthStore(pinia);
  if (user) store.currentUser = user;
  vi.mocked(store.loadCurrentUser).mockResolvedValue(undefined);
  vi.mocked(pluginStore.loadMyApiKeys).mockResolvedValue([]);
  vi.mocked(store.loadMySessions).mockResolvedValue([]);
  vi.mocked(store.updateProfile).mockImplementation(async (payload) => {
    const updated = { ...store.currentUser, ...payload } as User;
    store.currentUser = updated;
    return updated;
  });
  options.beforeMount?.(store);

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
  let mounted = true;
  const unmount = () => {
    if (!mounted) return;
    mounted = false;
    wrapper.unmount();
  };
  cleanups.push(() => {
    unmount();
    disposePinia(pinia);
  });
  await flushPromises();
  return { wrapper, store, router, unmount, pluginStore };
}

beforeEach(() => {
  vi.clearAllMocks();
  dialogWarning.mockReset();
});

afterEach(() => {
  while (cleanups.length) cleanups.pop()?.();
  vi.clearAllMocks();
  dialogWarning.mockReset();
});

describe("PersonalSettings one-time access key", () => {
  it("keeps the key out of the list and clears the notice on account change", async () => {
    const { wrapper, store, pluginStore } = await mountSettings();
    const manager = wrapper.getComponent(AccessKeyManager);
    const metadata = {
      id: "key-1",
      name: "Demo",
      scopes: ["market:read"],
      created_at: "2026-12-11",
    };
    vi.mocked(pluginStore.createMyApiKey).mockResolvedValueOnce({ ...metadata, key: "test-key" });
    manager.vm.$emit("create", { name: metadata.name, scopes: metadata.scopes });
    await flushPromises();

    expect(manager.props("newKey")).toBe("test-key");
    expect(manager.props("keys")).toEqual([metadata]);
    store.currentUser = bobUser;
    await nextTick();
    expect(manager.props("newKey")).toBe("");
  });

  it.each(["account switch", "unmount"])("ignores a key received after %s", async (event) => {
    const { wrapper, store, pluginStore, unmount } = await mountSettings();
    const manager = wrapper.getComponent(AccessKeyManager);
    const pending = deferred<CreatedApiKey>();
    vi.mocked(pluginStore.createMyApiKey).mockReturnValueOnce(pending.promise);
    manager.vm.$emit("create", { name: "Demo", scopes: ["market:read"] });
    if (event === "account switch") store.currentUser = bobUser;
    else unmount();

    pending.resolve({
      id: "key-1",
      name: "Demo",
      scopes: ["market:read"],
      created_at: "2026-12-11",
      key: "test-key",
    });
    await flushPromises();
    expect(messageSuccess).not.toHaveBeenCalled();
    if (event === "account switch") {
      expect(manager.props("newKey")).toBe("");
      expect(manager.props("keys")).toEqual([]);
    }
  });
});

describe("PersonalSettings profile bio save flow", () => {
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
  });
});

describe("PersonalSettings device identity handoff", () => {
  it("loads sessions once on mount and keeps drafts during same-account updates", async () => {
    const { wrapper, store } = await mountSettings(null, {
      beforeMount: (store) => {
        vi.mocked(store.loadCurrentUser).mockImplementation(async () => {
          store.currentUser = aliceUser;
        });
        vi.mocked(store.loadMySessions).mockResolvedValue(aliceSessions);
      },
    });

    expect(store.loadMySessions).toHaveBeenCalledTimes(1);
    expect(wrapper.text()).toContain("Alice 手机");

    const textarea = wrapper.get("#profile-bio textarea");
    await textarea.setValue("未保存草稿");
    store.currentUser = { ...aliceUser, bio: "其他标签页更新" };
    await nextTick();
    await flushPromises();

    expect(store.loadMySessions).toHaveBeenCalledTimes(1);
    expect((textarea.element as HTMLTextAreaElement).value).toBe("未保存草稿");
    expect(wrapper.text()).toContain("Alice 手机");
  });

  it("destroys both device dialogs and drops stale confirmations on account switch", async () => {
    const singleDialog = { destroy: vi.fn() };
    const batchDialog = { destroy: vi.fn() };
    dialogWarning.mockReturnValueOnce(singleDialog).mockReturnValueOnce(batchDialog);
    const { wrapper, store } = await mountSettings(aliceUser, {
      beforeMount: (store) => {
        vi.mocked(store.loadMySessions).mockResolvedValue(aliceSessions);
      },
    });

    const manager = wrapper.findComponent(SessionDeviceManager);
    manager.vm.$emit("revoke", aliceSessions[1]);
    manager.vm.$emit("revoke-others");
    await nextTick();
    expect(dialogWarning).toHaveBeenCalledTimes(2);
    const singleOptions = warningOptions(0);
    const batchOptions = warningOptions(1);

    vi.mocked(store.loadMySessions).mockResolvedValue(bobSessions);
    store.currentUser = bobUser;
    await flushPromises();

    expect(singleDialog.destroy).toHaveBeenCalledTimes(1);
    expect(batchDialog.destroy).toHaveBeenCalledTimes(1);
    expect(store.loadMySessions).toHaveBeenCalledTimes(2);
    expect(wrapper.text()).toContain("Bob 当前设备");

    await singleOptions.onPositiveClick?.();
    await batchOptions.onPositiveClick?.();
    expect(store.revokeMySession).not.toHaveBeenCalled();
    expect(store.revokeOtherSessions).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("Bob 平板");
  });

  it.each(["resolve", "reject"] as const)(
    "ignores a late device list that settles with %s after A→B→A",
    async (outcome) => {
      const lateList = deferred<UserSession[]>();
      let loadCalls = 0;
      const { wrapper, store } = await mountSettings(aliceUser, {
        beforeMount: (store) => {
          vi.mocked(store.loadMySessions).mockImplementation(() => {
            loadCalls += 1;
            if (loadCalls === 1) return Promise.resolve(aliceSessions);
            if (loadCalls === 2) return lateList.promise;
            if (loadCalls === 3) return Promise.resolve(bobSessions);
            return Promise.resolve(aliceSessions);
          });
        },
      });
      const manager = wrapper.findComponent(SessionDeviceManager);
      manager.vm.$emit("refresh");
      await nextTick();

      store.currentUser = bobUser;
      await flushPromises();
      expect(wrapper.text()).toContain("Bob 当前设备");

      store.currentUser = aliceUser;
      await flushPromises();
      expect(wrapper.text()).toContain("Alice 当前设备");

      if (outcome === "resolve") {
        lateList.resolve(bobSessions);
      } else {
        lateList.reject(new Error("旧列表失败"));
      }
      await flushPromises();

      expect(wrapper.text()).toContain("Alice 当前设备");
      expect(wrapper.text()).not.toContain("Bob 当前设备");
      expect(messageError).not.toHaveBeenCalled();
      expect(manager.props("loading")).toBe(false);
    },
  );

  it.each(["resolve", "reject"] as const)(
    "ignores late single and batch revoke results that settle with %s after switch",
    async (outcome) => {
      const singleResult = deferred<{ revoked: boolean; is_current: boolean } | null>();
      const batchResult = deferred<{ revoked_count: number } | null>();
      const singleDialog = { destroy: vi.fn() };
      const batchDialog = { destroy: vi.fn() };
      dialogWarning.mockReturnValueOnce(singleDialog).mockReturnValueOnce(batchDialog);
      const { wrapper, store, router } = await mountSettings(aliceUser, {
        beforeMount: (store) => {
          vi.mocked(store.loadMySessions).mockResolvedValue(aliceSessions);
          vi.mocked(store.revokeMySession).mockReturnValue(singleResult.promise);
          vi.mocked(store.revokeOtherSessions).mockReturnValue(batchResult.promise);
        },
      });

      const manager = wrapper.findComponent(SessionDeviceManager);
      manager.vm.$emit("revoke", aliceSessions[1]);
      manager.vm.$emit("revoke-others");
      await nextTick();
      const singlePending = warningOptions(0).onPositiveClick?.();
      const batchPending = warningOptions(1).onPositiveClick?.();

      vi.mocked(store.loadMySessions).mockResolvedValue(bobSessions);
      store.currentUser = bobUser;
      await flushPromises();

      if (outcome === "resolve") {
        singleResult.resolve({ revoked: true, is_current: false });
        batchResult.resolve({ revoked_count: 2 });
      } else {
        singleResult.reject(new Error("旧撤销失败"));
        batchResult.reject(new Error("旧批量撤销失败"));
      }
      await Promise.all([singlePending, batchPending]);
      await flushPromises();

      if (outcome === "resolve") {
        expect(messageSuccess).not.toHaveBeenCalled();
      } else {
        expect(messageError).not.toHaveBeenCalled();
      }
      expect(router.currentRoute.value.path).toBe("/settings/personal");
      expect(wrapper.text()).toContain("Bob 当前设备");
      expect(wrapper.text()).toContain("Bob 平板");
      expect(manager.props("busyIds")).toEqual({});
      expect(manager.props("revokingOthers")).toBe(false);
    },
  );

  it("does not redirect or toast for a stale current-device revoke result", async () => {
    const currentResult = deferred<{ revoked: boolean; is_current: boolean } | null>();
    dialogWarning.mockReturnValue({ destroy: vi.fn() });
    const { wrapper, store, router } = await mountSettings(aliceUser, {
      beforeMount: (store) => {
        vi.mocked(store.loadMySessions).mockResolvedValue(aliceSessions);
        vi.mocked(store.revokeMySession).mockReturnValue(currentResult.promise);
      },
    });

    const manager = wrapper.findComponent(SessionDeviceManager);
    manager.vm.$emit("revoke", aliceSessions[0]);
    await nextTick();
    const pending = warningOptions(0).onPositiveClick?.();

    vi.mocked(store.loadMySessions).mockResolvedValue(bobSessions);
    store.currentUser = bobUser;
    await flushPromises();
    currentResult.resolve({ revoked: true, is_current: true });
    await pending;
    await flushPromises();

    expect(messageSuccess).not.toHaveBeenCalled();
    expect(messageWarning).not.toHaveBeenCalled();
    expect(store.currentUser?.id).toBe("u-bob");
    expect(router.currentRoute.value.path).toBe("/settings/personal");
    expect(wrapper.text()).toContain("Bob 当前设备");
  });

  it("shows the current-device logout confirmation and returns home after store clears the user", async () => {
    const dialog = { destroy: vi.fn() };
    dialogWarning.mockReturnValue(dialog);
    const { wrapper, router } = await mountSettings(aliceUser, {
      beforeMount: (store) => {
        vi.mocked(store.loadMySessions).mockResolvedValue(aliceSessions);
        vi.mocked(store.revokeMySession).mockImplementation(async () => {
          store.currentUser = null;
          return { revoked: true, is_current: true };
        });
      },
    });

    const manager = wrapper.findComponent(SessionDeviceManager);
    manager.vm.$emit("revoke", aliceSessions[0]);
    await nextTick();
    await warningOptions(0).onPositiveClick?.();
    await flushPromises();

    expect(dialog.destroy).toHaveBeenCalledTimes(1);
    expect(messageSuccess).toHaveBeenCalledWith("已退出当前设备");
    expect(router.currentRoute.value.path).toBe("/");
  });

  it("drops pending device dialogs and late results when unmounted", async () => {
    const dialog = { destroy: vi.fn() };
    dialogWarning.mockReturnValue(dialog);
    const lateList = deferred<UserSession[]>();
    const lateRevoke = deferred<{ revoked: boolean; is_current: boolean } | null>();
    const { wrapper, store, unmount } = await mountSettings(aliceUser, {
      beforeMount: (store) => {
        vi.mocked(store.loadMySessions).mockResolvedValue(aliceSessions);
        vi.mocked(store.revokeMySession).mockReturnValue(lateRevoke.promise);
      },
    });

    const manager = wrapper.findComponent(SessionDeviceManager);
    vi.mocked(store.loadMySessions).mockReturnValueOnce(lateList.promise);
    manager.vm.$emit("refresh");
    manager.vm.$emit("revoke", aliceSessions[1]);
    await nextTick();
    const pending = warningOptions(0).onPositiveClick?.();

    unmount();
    expect(dialog.destroy).toHaveBeenCalledTimes(1);
    lateRevoke.resolve({ revoked: true, is_current: false });
    lateList.reject(new Error("卸载后的旧列表失败"));
    await pending;
    await flushPromises();

    expect(messageSuccess).not.toHaveBeenCalled();
    expect(messageError).not.toHaveBeenCalled();
  });

  it("forgets a device dialog after it leaves so a later account switch does not destroy it again", async () => {
    const dialog = { destroy: vi.fn() };
    dialogWarning.mockReturnValue(dialog);
    const { wrapper, store } = await mountSettings(aliceUser, {
      beforeMount: (store) => {
        vi.mocked(store.loadMySessions).mockResolvedValue(aliceSessions);
      },
    });

    const manager = wrapper.findComponent(SessionDeviceManager);
    manager.vm.$emit("revoke", aliceSessions[1]);
    await nextTick();
    expect(warningOptions(0).onAfterLeave).toBeTypeOf("function");
    warningOptions(0).onAfterLeave?.();

    vi.mocked(store.loadMySessions).mockResolvedValue(bobSessions);
    store.currentUser = bobUser;
    await flushPromises();

    expect(dialog.destroy).not.toHaveBeenCalled();
    expect(store.loadMySessions).toHaveBeenCalledTimes(2);
  });
});
