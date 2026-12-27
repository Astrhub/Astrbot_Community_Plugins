// @vitest-environment jsdom
import { flushPromises, mount } from "@vue/test-utils";
import { createTestingPinia } from "@pinia/testing";
import { NFormItem, NInput, NInputNumber, NSwitch } from "naive-ui";
import { beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import { useSiteStore } from "@/stores/site";
import type { SetupConfig } from "@/types";
import Settings from "./Settings.vue";

const messages = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
}));

vi.mock("naive-ui", async (importOriginal) => ({
  ...(await importOriginal<typeof import("naive-ui")>()),
  useMessage: () => messages,
}));
vi.mock("vue-router", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

const githubAppSettings = {
  enabled: true,
  app_id: "12345",
  slug: "astrhub-market",
  client_id: "Iv1.client123",
  callback_url: "https://market.example.com/v1/auth/github-app/callback",
  configured: true,
  client_secret_configured: true,
  private_key_configured: false,
  webhook_secret_configured: true,
};

function createAdminSettings(): SetupConfig {
  return {
    site: {
      name: "AstrBot 插件市场",
      icon_url: "/logo.webp",
      web_url: "https://market.example.com",
      subtitle: "",
      description: "",
      contact_email: "",
      docs_url: "",
    },
    admin: { username: "admin", password: "" },
    auth: {
      github_login_enabled: false,
      public_login_enabled: true,
      email_registration_enabled: true,
      email_verification_required: true,
      login_agreement_enabled: false,
      login_agreement_text: "",
      service_terms_enabled: false,
      service_terms_text: "",
      terms_revision: "",
    },
    github: {
      client_id: "",
      client_secret: "",
      callback_url: "",
      scope: "read:user user:email read:org",
      admin_org: "",
    },
    github_app: { ...githubAppSettings },
    market: {
      submissions_enabled: true,
      comments_enabled: true,
      likes_enabled: true,
      review_mode: "manual",
      review_auto_approve_enabled: false,
      max_plugin_tags: 8,
      api_token: "",
      api_token_configured: false,
      api_token_previews: [],
      api_token_statuses: [],
      api_token_remove_indexes: [],
      metadata_sync_enabled: true,
      metadata_sync_interval_seconds: 3600,
    },
    email: {
      provider: "disabled",
      smtp: {
        host: "",
        port: 587,
        username: "",
        password: "",
        from_address: "",
        from_name: "Astrhub Plugins Market",
        ssl: false,
        encryption: "auto",
        auth_method: "auto",
        validate_certs: true,
      },
      cloudflare: {
        account_id: "",
        api_token: "",
        from_address: "",
        from_name: "Astrhub Plugins Market",
      },
      daily_limit: 0,
      verification_daily_limit_per_user: 5,
    },
    postgres: {
      host: "127.0.0.1",
      port: 5432,
      database: "market",
      username: "market",
      password: "",
      ssl: false,
    },
    redis: {
      host: "127.0.0.1",
      port: 6379,
      database: 0,
      username: "",
      password: "",
      ssl: false,
    },
  };
}

async function mountSettings(adminSettings = createAdminSettings()) {
  const pinia = createTestingPinia({ createSpy: vi.fn });
  const store = usePluginStore(pinia);
  const authStore = useAuthStore(pinia);
  const siteStore = useSiteStore(pinia);
  authStore.currentUser = { id: "admin-1", role: "core_admin" } as never;
  vi.mocked(authStore.loadCurrentUser).mockResolvedValue(undefined);
  vi.mocked(siteStore.loadAdminSetupStatus).mockResolvedValue(siteStore.setupStatus);
  vi.mocked(siteStore.loadSystemSettings).mockResolvedValue(adminSettings);
  vi.mocked(store.loadAdminUsers).mockResolvedValue([]);
  vi.mocked(siteStore.saveSystemSettings).mockResolvedValue({ saved: true, settings: {} });

  const wrapper = mount(Settings, {
    global: {
      plugins: [pinia],
      stubs: {
        SiteAnnouncementPanel: true,
        AdminUserManagement: true,
        InfrastructureStoragePanel: true,
      },
    },
  });
  await flushPromises();
  return { wrapper, store, siteStore };
}

describe("Settings GitHub App configuration", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders editable public fields and read-only environment secret statuses", async () => {
    const { wrapper } = await mountSettings();
    await flushPromises();

    const card = wrapper.get(".github-app-settings");
    expect(card.text()).toContain("GitHub App（组织仓库授权）");
    expect(card.text()).toContain("GITHUB_APP_CLIENT_SECRET");
    expect(card.text()).toContain("GITHUB_APP_PRIVATE_KEY");
    expect(card.text()).toContain("GITHUB_APP_WEBHOOK_SECRET");
    expect(card.text()).toContain("已配置");
    expect(card.text()).toContain("未配置");

    const values = card.findAll("input").map((input) => (input.element as HTMLInputElement).value);
    expect(values).toEqual([
      "12345",
      "astrhub-market",
      "Iv1.client123",
      "https://market.example.com/v1/auth/github-app/callback",
    ]);
    expect(card.find('input[type="password"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("saves only writable github_app fields without read-only status flags", async () => {
    const { wrapper, siteStore } = await mountSettings();
    await flushPromises();

    const saveButton = wrapper.findAll("button").find((button) => button.text().trim() === "保存");
    await saveButton!.trigger("click");
    await flushPromises();

    expect(siteStore.saveSystemSettings).toHaveBeenCalledTimes(1);
    const payload = vi.mocked(siteStore.saveSystemSettings).mock.calls[0]![0];
    expect(payload.github_app).toEqual({
      enabled: true,
      app_id: "12345",
      slug: "astrhub-market",
      client_id: "Iv1.client123",
      callback_url: "https://market.example.com/v1/auth/github-app/callback",
    });
    wrapper.unmount();
  });

  it("keeps masked secrets and read-only statuses out of the payload and password inputs", async () => {
    const adminSettings = createAdminSettings();
    adminSettings.auth = {
      ...adminSettings.auth,
      terms_revision: "rev-9",
      oauth_credential_key_configured: true,
    };
    adminSettings.github = {
      ...adminSettings.github,
      client_secret: "********",
      client_secret_configured: true,
    };
    adminSettings.market = {
      ...adminSettings.market,
      api_token: "********",
      api_token_configured: true,
      api_token_previews: ["s***n"],
    };
    adminSettings.email = {
      ...adminSettings.email,
      smtp: { ...adminSettings.email.smtp, password: "********", password_configured: true },
    };
    const { wrapper, siteStore } = await mountSettings(adminSettings);
    await flushPromises();

    const saveButton = wrapper.findAll("button").find((button) => button.text().trim() === "保存");
    await saveButton!.trigger("click");
    await flushPromises();

    const payload = vi.mocked(siteStore.saveSystemSettings).mock.calls[0]![0];
    expect(payload.auth).not.toHaveProperty("terms_revision");
    expect(payload.auth).not.toHaveProperty("oauth_credential_key_configured");
    expect(payload.github).not.toHaveProperty("client_secret");
    expect(payload.market?.api_token).toBe("");
    expect(payload.market).not.toHaveProperty("api_token_previews");
    expect(payload.market).not.toHaveProperty("api_token_statuses");
    expect(payload.market).not.toHaveProperty("api_token_configured");
    expect(payload.email?.smtp.password).toBe("");
    expect(payload.email?.smtp).not.toHaveProperty("password_configured");
    const passwordValues = wrapper
      .findAll('input[type="password"]')
      .map((input) => (input.element as HTMLInputElement).value);
    expect(passwordValues).not.toContain("********");
    wrapper.unmount();
  });

  it("blocks saving when GitHub App is enabled without required non-sensitive fields", async () => {
    const { wrapper, siteStore } = await mountSettings();
    await flushPromises();

    const card = wrapper.get(".github-app-settings");
    const appIdInput = card.findAllComponents(NInput)[0]!;
    appIdInput.vm.$emit("update:value", "");
    await flushPromises();
    expect(card.findComponent(NSwitch).props("value")).toBe(true);

    const saveButton = wrapper.findAll("button").find((button) => button.text().trim() === "保存");
    await saveButton!.trigger("click");
    await flushPromises();

    expect(siteStore.saveSystemSettings).not.toHaveBeenCalled();
    expect(messages.error).toHaveBeenCalledWith("请完善设置项");
    wrapper.unmount();
  });

  it("bounds the tag limit input to 1..50 and saves a cleared value as the default", async () => {
    const { wrapper, siteStore } = await mountSettings();
    await flushPromises();

    const tagLimitItem = wrapper
      .findAllComponents(NFormItem)
      .find((item) => item.props("label") === "最多标签数")!;
    const tagLimitInput = tagLimitItem.findComponent(NInputNumber);
    expect(tagLimitInput.props("min")).toBe(1);
    expect(tagLimitInput.props("max")).toBe(50);

    tagLimitInput.vm.$emit("update:value", null);
    await flushPromises();
    const saveButton = wrapper.findAll("button").find((button) => button.text().trim() === "保存");
    await saveButton!.trigger("click");
    await flushPromises();

    const payload = vi.mocked(siteStore.saveSystemSettings).mock.calls[0]![0];
    expect(payload.market?.max_plugin_tags).toBe(8);
    wrapper.unmount();
  });
  it("shows automatic approval only for external review and normalizes compatibility fields", async () => {
    const external = createAdminSettings();
    external.market.review_mode = "external";
    external.market.review_auto_approve_enabled = true;
    const { wrapper, siteStore } = await mountSettings(external);

    expect(wrapper.text()).toContain("自动过审");
    const saveButton = wrapper.findAll("button").find((button) => button.text().trim() === "保存");
    await saveButton!.trigger("click");
    await flushPromises();

    const payload = vi.mocked(siteStore.saveSystemSettings).mock.calls[0]![0];
    expect(payload.market).toMatchObject({
      review_mode: "external",
      review_auto_approve_enabled: true,
      plugin_auto_approve_enabled: false,
    });
    wrapper.unmount();
  });
});
