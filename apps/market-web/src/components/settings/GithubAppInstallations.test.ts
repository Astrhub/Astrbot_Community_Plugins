// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createTestingPinia } from "@pinia/testing";
import { beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import GithubAppInstallations from "./GithubAppInstallations.vue";

const dialogWarning = vi.hoisted(() => vi.fn());
const messages = vi.hoisted(() => ({
  success: vi.fn(),
  info: vi.fn(),
  error: vi.fn(),
  warning: vi.fn(),
}));
const confirmExternalOpen = vi.hoisted(() => vi.fn());
const routeState = vi.hoisted(() => ({ query: {} as Record<string, string> }));
const routerReplace = vi.hoisted(() => vi.fn());

vi.mock("naive-ui", async (importOriginal) => ({
  ...(await importOriginal<typeof import("naive-ui")>()),
  useDialog: () => ({ warning: dialogWarning }),
  useMessage: () => messages,
}));
vi.mock("@/composables/useExternalOpenConfirm", () => ({
  useExternalOpenConfirm: () => ({ confirmExternalOpen }),
}));
vi.mock("vue-router", () => ({
  useRoute: () => ({ query: routeState.query }),
  useRouter: () => ({ replace: routerReplace }),
}));

const enabledAuth = {
  github_app_enabled: true,
  github_app_configured: true,
  github_app_slug: "astrhub-market",
};

const orgInstallation = {
  installation_id: "101",
  app_id: "12345",
  account_id: "99",
  account_login: "my-org",
  account_type: "Organization" as const,
  installed_by_github_login: "alice",
  repository_selection: "selected" as const,
  status: "active" as const,
};

const suspendedInstallation = {
  installation_id: "102",
  app_id: "12345",
  account_id: "55",
  account_login: "bob",
  account_type: "User" as const,
  repository_selection: "all" as const,
  status: "suspended" as const,
};

function makeRepo(id: string, fullName: string) {
  const [owner] = fullName.split("/");
  return {
    installation_id: "101",
    repo_external_id: id,
    normalized_repo: `github.com/${fullName.toLowerCase()}`,
    repo_url: `https://github.com/${fullName}`,
    full_name: fullName,
    owner_id: "99",
    owner_login: owner || "my-org",
  };
}

function mountCard(
  options: { authConfig?: Record<string, unknown>; hasInstallation?: boolean } = {},
) {
  const pinia = createTestingPinia({ createSpy: vi.fn });
  const store = usePluginStore(pinia);
  const authStore = useAuthStore(pinia);
  vi.mocked(store.loadGithubAppInstallations).mockResolvedValue({
    items: [orgInstallation, suspendedInstallation],
    repositories: [
      makeRepo("700", "my-org/astrbot_plugin_alpha"),
      makeRepo("701", "my-org/astrbot_plugin_beta"),
    ],
  });
  vi.mocked(authStore.loadCurrentUser).mockResolvedValue(undefined);
  const wrapper = mount(GithubAppInstallations, {
    props: {
      authConfig: options.authConfig ?? enabledAuth,
      hasInstallation: options.hasInstallation ?? false,
    },
    global: { plugins: [pinia] },
  });
  return { wrapper, store, authStore };
}

describe("GithubAppInstallations", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    routeState.query = {};
    routerReplace.mockResolvedValue(undefined);
  });

  it("stays hidden and skips loading when GitHub App is not configured or installed", async () => {
    const { wrapper, store } = mountCard({ authConfig: {} });
    await flushPromises();

    expect(wrapper.find(".github-app-section").exists()).toBe(false);
    expect(store.loadGithubAppInstallations).not.toHaveBeenCalled();
    wrapper.unmount();
  });

  it("renders installations, repository previews and opens the safe GitHub manage URL", async () => {
    const { wrapper } = mountCard();
    await flushPromises();

    expect(wrapper.text()).toContain("@my-org");
    expect(wrapper.text()).toContain("Organization");
    expect(wrapper.text()).toContain("User");
    expect(wrapper.text()).toContain("已挂起");
    expect(wrapper.text()).toContain("已授权 2 个公开插件仓库");
    expect(wrapper.text()).toContain("my-org/astrbot_plugin_alpha");
    expect(wrapper.find('[data-status="suspended"]').exists()).toBe(true);

    const manageButton = wrapper
      .findAll("button")
      .find((button) => button.text().includes("管理仓库范围"));
    await manageButton!.trigger("click");
    expect(confirmExternalOpen).toHaveBeenCalledWith(
      "https://github.com/organizations/my-org/settings/installations/101",
    );
    wrapper.unmount();
  });

  it("syncs an installation and unlinks only after confirmation", async () => {
    const { wrapper, store } = mountCard();
    vi.mocked(store.syncGithubAppInstallation).mockResolvedValue(orgInstallation);
    vi.mocked(store.unlinkGithubAppInstallation).mockResolvedValue({
      ...orgInstallation,
      status: "revoked",
    });
    await flushPromises();

    const syncButton = wrapper
      .findAll("button")
      .find((button) => button.text().includes("同步仓库"));
    await syncButton!.trigger("click");
    await flushPromises();
    expect(store.syncGithubAppInstallation).toHaveBeenCalledWith("101");
    expect(messages.success).toHaveBeenCalledWith("已同步 @my-org 的授权仓库");

    const unlinkButton = wrapper
      .findAll("button")
      .find((button) => button.text().includes("解除绑定"));
    await unlinkButton!.trigger("click");
    expect(dialogWarning).toHaveBeenCalledTimes(1);
    expect(store.unlinkGithubAppInstallation).not.toHaveBeenCalled();

    const options = dialogWarning.mock.calls[0]![0] as {
      onPositiveClick: () => Promise<void>;
    };
    await options.onPositiveClick();
    expect(store.unlinkGithubAppInstallation).toHaveBeenCalledWith("101");
    expect(messages.success).toHaveBeenCalledWith("已解除 GitHub App 绑定");
    expect(store.loadGithubAppInstallations).toHaveBeenCalledTimes(3);
    wrapper.unmount();
  });

  it("starts the install flow with the personal settings return path", async () => {
    const { wrapper, store } = mountCard();
    await flushPromises();

    const installButton = wrapper
      .findAll("button")
      .find((button) => button.text().includes("新增组织授权"));
    await installButton!.trigger("click");
    expect(store.installGithubApp).toHaveBeenCalledWith("/settings/personal");
    wrapper.unmount();
  });

  it("handles connected and pending_approval callbacks once and removes the query flag", async () => {
    routeState.query = { github_app_status: "connected", tab: "account" };
    const connected = mountCard();
    await flushPromises();

    expect(messages.success).toHaveBeenCalledWith("GitHub App 安装授权已连接");
    expect(connected.authStore.loadCurrentUser).toHaveBeenCalledWith({ force: true });
    expect(routerReplace).toHaveBeenCalledWith({ query: { tab: "account" } });
    connected.wrapper.unmount();

    vi.clearAllMocks();
    routeState.query = { github_app_status: "pending_approval" };
    const pending = mountCard();
    await flushPromises();

    expect(messages.info).toHaveBeenCalledWith(
      "GitHub App 安装申请已提交，待组织管理员审批通过后生效",
    );
    expect(pending.authStore.loadCurrentUser).not.toHaveBeenCalledWith({ force: true });
    expect(routerReplace).toHaveBeenCalledWith({ query: {} });
    pending.wrapper.unmount();
  });
});
