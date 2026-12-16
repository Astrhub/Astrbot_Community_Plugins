// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createTestingPinia } from "@pinia/testing";
import { beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { usePluginStore } from "./stores/plugins";
import { useSiteStore } from "./stores/site";
import App from "./App.vue";

const routerReplace = vi.hoisted(() => vi.fn());
const routeState = vi.hoisted(() => ({ path: "/", meta: {} as Record<string, unknown> }));

vi.mock("vue-router", () => ({
  useRoute: () => routeState,
  useRouter: () => ({ replace: routerReplace }),
}));
vi.mock("@unhead/vue", () => ({ useHead: vi.fn() }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

describe("App boot initialization", () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.className = "";
    routerReplace.mockClear();
    routeState.path = "/";
  });

  it("keeps the boot error visible with loading feedback during retry and prevents duplicate requests", async () => {
    document.documentElement.classList.add("site-config-loading", "auth-session-loading");
    const pinia = createTestingPinia({ createSpy: vi.fn });
    const store = usePluginStore(pinia);
    const siteStore = useSiteStore(pinia);
    vi.mocked(siteStore.loadSiteConfig).mockResolvedValue({ ...siteStore.siteConfig });
    const retryStatus = deferred<typeof siteStore.setupStatus>();
    vi.mocked(siteStore.loadSetupStatus)
      .mockRejectedValueOnce(new Error("内部异常细节"))
      .mockReturnValueOnce(retryStatus.promise);
    vi.mocked(store.loadCurrentUser).mockResolvedValue(undefined);
    const wrapper = mount(App, {
      global: {
        plugins: [pinia],
        stubs: { RouterView: true, BackToTop: true, IrisMask: true },
      },
    });

    await flushPromises();

    expect(document.documentElement.classList.contains("site-config-loading")).toBe(false);
    expect(document.documentElement.classList.contains("auth-session-loading")).toBe(false);
    expect(routerReplace).not.toHaveBeenCalled();
    expect(wrapper.text()).toContain("加载安装状态失败，请稍后重试");
    expect(wrapper.text()).not.toContain("内部异常细节");
    expect(wrapper.find(".app-boot-error").exists()).toBe(true);

    const retryButton = wrapper.findAll("button").find((button) => button.text() === "重试");
    void retryButton!.trigger("click");
    await retryButton!.trigger("click");
    await flushPromises();

    expect(wrapper.find(".app-boot-error").exists()).toBe(true);
    expect(wrapper.text()).toContain("加载安装状态失败，请稍后重试");
    expect(retryButton!.classes()).toContain("n-button--loading");
    expect(siteStore.loadSetupStatus).toHaveBeenCalledTimes(2);
    expect(store.loadCurrentUser).not.toHaveBeenCalled();

    await retryButton!.trigger("click");
    await flushPromises();
    expect(siteStore.loadSetupStatus).toHaveBeenCalledTimes(2);

    retryStatus.resolve({ ...siteStore.setupStatus, required: false });
    await flushPromises();

    expect(siteStore.loadSetupStatus).toHaveBeenCalledTimes(2);
    expect(store.loadCurrentUser).toHaveBeenCalledTimes(1);
    expect(routerReplace).not.toHaveBeenCalled();
    expect(wrapper.text()).not.toContain("加载安装状态失败");
    expect(wrapper.find(".app-boot-error").exists()).toBe(false);
    expect(document.documentElement.classList.contains("auth-session-loading")).toBe(false);
    wrapper.unmount();
  });

  it("clears the boot error after a successful retry redirects to setup", async () => {
    const pinia = createTestingPinia({ createSpy: vi.fn });
    const store = usePluginStore(pinia);
    const siteStore = useSiteStore(pinia);
    vi.mocked(siteStore.loadSiteConfig).mockResolvedValue({ ...siteStore.siteConfig });
    vi.mocked(siteStore.loadSetupStatus)
      .mockRejectedValueOnce(new Error("首次失败"))
      .mockResolvedValueOnce({ ...siteStore.setupStatus, required: true });
    const wrapper = mount(App, {
      global: {
        plugins: [pinia],
        stubs: { RouterView: true, BackToTop: true, IrisMask: true },
      },
    });

    await flushPromises();
    expect(wrapper.find(".app-boot-error").exists()).toBe(true);

    const retryButton = wrapper.findAll("button").find((button) => button.text() === "重试");
    await retryButton!.trigger("click");
    await flushPromises();

    expect(routerReplace).toHaveBeenCalledWith("/setup");
    expect(store.loadCurrentUser).not.toHaveBeenCalled();
    expect(wrapper.find(".app-boot-error").exists()).toBe(false);
    wrapper.unmount();
  });

  it("falls back to setup status and redirects when setup is required", async () => {
    document.documentElement.classList.add("site-config-loading", "auth-session-loading");
    const pinia = createTestingPinia({ createSpy: vi.fn });
    const store = usePluginStore(pinia);
    const siteStore = useSiteStore(pinia);
    vi.mocked(siteStore.loadSiteConfig).mockResolvedValue({ ...siteStore.siteConfig });
    vi.mocked(siteStore.loadSetupStatus).mockResolvedValue({
      ...siteStore.setupStatus,
      required: true,
    });
    const wrapper = mount(App, {
      global: {
        plugins: [pinia],
        stubs: { RouterView: true, BackToTop: true, IrisMask: true },
      },
    });

    await flushPromises();

    expect(routerReplace).toHaveBeenCalledWith("/setup");
    expect(store.loadCurrentUser).not.toHaveBeenCalled();
    expect(document.documentElement.classList.contains("site-config-loading")).toBe(false);
    expect(document.documentElement.classList.contains("auth-session-loading")).toBe(false);
    wrapper.unmount();
  });

  it("uses a valid setup_required flag from /v1/site without querying setup status", async () => {
    const pinia = createTestingPinia({ createSpy: vi.fn });
    const store = usePluginStore(pinia);
    const siteStore = useSiteStore(pinia);
    vi.mocked(siteStore.loadSiteConfig).mockResolvedValue({
      ...siteStore.siteConfig,
      setup_required: false,
    });
    vi.mocked(siteStore.loadSetupStatus).mockRejectedValue(new Error("should not be called"));
    vi.mocked(store.loadCurrentUser).mockResolvedValue(undefined);
    const wrapper = mount(App, {
      global: {
        plugins: [pinia],
        stubs: { RouterView: true, BackToTop: true, IrisMask: true },
      },
    });

    await flushPromises();

    expect(siteStore.loadSetupStatus).not.toHaveBeenCalled();
    expect(store.loadCurrentUser).toHaveBeenCalledTimes(1);
    expect(routerReplace).not.toHaveBeenCalled();
    expect(wrapper.text()).not.toContain("should not be called");
    wrapper.unmount();
  });
});
