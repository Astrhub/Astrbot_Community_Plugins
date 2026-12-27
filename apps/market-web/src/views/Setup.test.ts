// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createTestingPinia } from "@pinia/testing";
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { usePluginStore } from "../stores/plugins";
import { useAuthStore } from "../stores/auth";
import { useSiteStore } from "../stores/site";
import Setup from "./Setup.vue";

const messages = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn() }));
const routerReplace = vi.hoisted(() => vi.fn());

vi.mock("vue-router", () => ({ useRouter: () => ({ replace: routerReplace }) }));
vi.mock("naive-ui", async (original) => ({
  ...(await original<typeof import("naive-ui")>()),
  useMessage: () => messages,
}));

beforeEach(() => {
  localStorage.clear();
  vi.unstubAllGlobals();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function mountSetup(storageMode: "local" | "postgres") {
  messages.success.mockClear();
  messages.error.mockClear();
  routerReplace.mockClear();
  const pinia = createTestingPinia({ createSpy: vi.fn });
  const store = usePluginStore(pinia);
  const authStore = useAuthStore(pinia);
  const siteStore = useSiteStore(pinia);
  const status = {
    required: true,
    missing: storageMode === "local" ? ["core_admin"] : ["database_url", "redis_url"],
    storage_mode: storageMode,
    local_data_path:
      storageMode === "local" ? "/var/lib/astrbot-market/data/market-state.json" : undefined,
    database_configured: false,
    redis_configured: false,
    saved_setup: siteStore.setupStatus.saved_setup,
    restart_required: false,
  };
  siteStore.setupStatus = status;
  vi.mocked(siteStore.loadSetupStatus).mockResolvedValue(status);
  vi.mocked(siteStore.saveSetupConfig).mockResolvedValue({ saved: true, activated: true });
  vi.mocked(store.loadPlugins).mockResolvedValue([] as never);
  vi.mocked(authStore.loadCurrentUser).mockResolvedValue(null as never);
  return {
    store,
    siteStore,
    wrapper: mount(Setup, { global: { plugins: [pinia] } }),
  };
}

describe("Setup wizard modes", () => {
  it("shows only site, admin, and review steps in local mode and submits without postgres or redis", async () => {
    const { siteStore, wrapper } = mountSetup("local");
    await flushPromises();

    expect(wrapper.text()).toContain("本地单进程模式");
    const stepsText = wrapper.get(".setup-steps").text();
    expect(stepsText).toContain("站点");
    expect(stepsText).toContain("管理员");
    expect(stepsText).toContain("确认");
    expect(stepsText).not.toContain("PostgreSQL");
    expect(stepsText).not.toContain("Redis");

    const nextButton = () => wrapper.findAll("button").find((button) => button.text() === "下一步");
    await nextButton()!.trigger("click");
    await flushPromises();

    const passwordInput = wrapper.get('input[type="password"]');
    await passwordInput.setValue("password123");
    await nextButton()!.trigger("click");
    await flushPromises();

    expect(wrapper.text()).toContain("本地单文件持久化");
    const saveButton = wrapper.findAll("button").find((button) => button.text() === "保存并启用");
    await saveButton!.trigger("click");
    await flushPromises();

    expect(siteStore.saveSetupConfig).toHaveBeenCalledWith({
      site: expect.objectContaining({ icon_url: "/logo.webp" }),
      market: {
        review_mode: "manual",
        review_auto_approve_enabled: false,
        plugin_auto_approve_enabled: false,
      },
      admin: { username: "admin", password: "password123" },
    });
    wrapper.unmount();
  });

  it("retains PostgreSQL and Redis steps in standard postgres mode", async () => {
    const { wrapper } = mountSetup("postgres");
    await flushPromises();

    expect(wrapper.text()).toContain("PostgreSQL");
    expect(wrapper.text()).toContain("Redis");
    wrapper.unmount();
  });

  it("shows a retryable error when setup status fails and recovers to unfinished actions", async () => {
    messages.error.mockClear();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: false,
        status: 500,
        json: async () => ({ error: "内部错误" }),
      })
      .mockResolvedValueOnce({
        ok: false,
        status: 500,
        json: async () => ({ error: "内部错误" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          required: true,
          missing: ["core_admin"],
          storage_mode: "local",
          local_data_path: "/var/lib/astrbot-market/data/market-state.json",
          database_configured: false,
          redis_configured: false,
          site: { name: "恢复站点", icon_url: "/logo.webp" },
          saved_setup: { site: { name: "恢复站点", icon_url: "/logo.webp" } },
          restart_required: false,
        }),
      });

    vi.stubGlobal("fetch", fetchMock);
    const pinia = createPinia();
    setActivePinia(pinia);
    const wrapper = mount(Setup, { global: { plugins: [pinia] } });
    await flushPromises();

    expect(routerReplace).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("状态加载失败");
    expect(wrapper.text()).toContain("加载安装状态失败，请稍后重试");
    expect(wrapper.text()).not.toContain("内部错误");

    const refreshButton = wrapper.findAll("button").find((button) => button.text() === "刷新状态");
    await refreshButton!.trigger("click");
    await flushPromises();

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(wrapper.text()).not.toContain("状态加载失败");
    expect(wrapper.text()).toContain("未完成");
    expect((wrapper.get("input").element as HTMLInputElement).value).toBe("恢复站点");
    expect(routerReplace).not.toHaveBeenCalled();
    const nextButton = wrapper.findAll("button").find((button) => button.text() === "下一步");
    expect((nextButton!.element as HTMLButtonElement).disabled).toBe(false);
    await nextButton!.trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("核心管理员");
    wrapper.unmount();
  });

  it("redirects home only after a valid completed setup status", async () => {
    messages.error.mockClear();
    routerReplace.mockClear();
    const pinia = createTestingPinia({ createSpy: vi.fn });
    const siteStore = useSiteStore(pinia);
    const status = {
      required: false,
      missing: [],
      database_configured: true,
      redis_configured: true,
      saved_setup: siteStore.setupStatus.saved_setup,
      restart_required: false,
    };
    vi.mocked(siteStore.loadSetupStatus).mockResolvedValue(status);
    const wrapper = mount(Setup, { global: { plugins: [pinia] } });
    await flushPromises();

    expect(routerReplace).toHaveBeenCalledWith("/");
    wrapper.unmount();
  });

  it("keeps setup incomplete and shows the receipt error when /v1/setup lacks valid flags", async () => {
    messages.success.mockClear();
    messages.error.mockClear();
    routerReplace.mockClear();
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: false,
        status: 500,
        json: async () => ({ error: "站点配置不可用" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          required: true,
          missing: ["core_admin"],
          storage_mode: "local",
          local_data_path: "/var/lib/astrbot-market/data/market-state.json",
          database_configured: false,
          redis_configured: false,
          saved_setup: { site: { name: "未完成站点", icon_url: "/logo.webp" } },
          restart_required: false,
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({ saved: true, activated: "true" }),
      });
    vi.stubGlobal("fetch", fetchMock);
    const pinia = createPinia();
    setActivePinia(pinia);
    const siteStore = useSiteStore();
    const wrapper = mount(Setup, { global: { plugins: [pinia] } });
    await flushPromises();

    const nextButton = () => wrapper.findAll("button").find((button) => button.text() === "下一步");
    await nextButton()!.trigger("click");
    await flushPromises();
    await wrapper.get('input[type="password"]').setValue("password123");
    await nextButton()!.trigger("click");
    await flushPromises();

    const saveButton = wrapper.findAll("button").find((button) => button.text() === "保存并启用");
    await saveButton!.trigger("click");
    await flushPromises();

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[2][1]).toMatchObject({ method: "POST" });
    expect(messages.error).toHaveBeenCalledWith("安装结果无法确认，请刷新页面核对");
    expect(messages.success).not.toHaveBeenCalled();
    expect(siteStore.setupStatus.required).toBe(true);
    expect(siteStore.setupStatus.missing).toEqual(["core_admin"]);
    expect(routerReplace).not.toHaveBeenCalled();
    wrapper.unmount();
  });
});
