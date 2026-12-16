// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { afterEach, beforeEach, describe, expect, it, vi } from "vite-plus/test";
import type { SetupSubmitPayload } from "@/types";
import { SITE_CONFIG_CACHE_KEY } from "@/utils/bootstrapCache";
import { usePluginStore } from "./plugins";
import { useSiteStore } from "./site";

beforeEach(() => {
  localStorage.clear();
  vi.unstubAllGlobals();
  setActivePinia(createPinia());
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("loadSiteConfig setup_required integration", () => {
  it("propagates setup_required from /v1/site without persisting it to localStorage cache", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          name: "AstrBot 插件市场",
          setup_required: false,
        }),
      }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();

    const loaded = await store.loadSiteConfig();

    expect(loaded.setup_required).toBe(false);
    expect(store.setupStatus.required).toBe(false);
    const cachedRaw = localStorage.getItem(SITE_CONFIG_CACHE_KEY);
    expect(cachedRaw).toBeTruthy();
    expect(cachedRaw).not.toContain("setup_required");
  });

  it("leaves setup_required undefined when /v1/site omits it so callers fall back safely", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          name: "AstrBot 插件市场",
        }),
      }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();

    const loaded = await store.loadSiteConfig();

    expect(loaded.setup_required).toBeUndefined();
  });

  it("merges public GitHub App auth flags and keeps defaults for omitted flags", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          name: "AstrBot 插件市场",
          auth: {
            github_app_enabled: true,
            github_app_configured: true,
            github_app_slug: "astrhub-market",
          },
        }),
      }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();

    const loaded = await store.loadSiteConfig();

    expect(loaded.auth.github_app_enabled).toBe(true);
    expect(loaded.auth.github_app_configured).toBe(true);
    expect(loaded.auth.github_app_slug).toBe("astrhub-market");
    expect(loaded.auth.public_login_enabled).toBe(true);
    expect(store.siteConfig.auth.github_app_slug).toBe("astrhub-market");
  });

  it("merges admin github_app settings with defaults and strips readonly flags on save", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          site: { name: "AstrBot 插件市场", web_url: "https://market.example.com" },
          github_app: {
            enabled: true,
            app_id: "12345",
            slug: "astrhub-market",
            client_secret_configured: true,
          },
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          saved: true,
          settings: {
            auth: { terms_revision: "rev-2" },
            email: { provider: "smtp" },
            market: { api_token: "secret" },
          },
        }),
      });
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    const store = useSiteStore();

    const settings = await store.loadSystemSettings();

    expect(settings.github_app).toMatchObject({
      enabled: true,
      app_id: "12345",
      slug: "astrhub-market",
      client_id: "",
      client_secret_configured: true,
      private_key_configured: false,
      webhook_secret_configured: false,
    });
    expect(settings.github_app.callback_url).toContain("/v1/auth/github-app/callback");

    await store.saveSystemSettings(settings);
    const [, init] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(typeof init.body).toBe("string");
    const payload = JSON.parse(init.body as string);
    expect(payload.github_app).toEqual(settings.github_app);

    expect(store.siteConfig.auth.terms_revision).toBe("rev-2");
    expect(store.siteConfig.auth.email_service_enabled).toBe(true);
    const cached = localStorage.getItem(SITE_CONFIG_CACHE_KEY) ?? "";
    expect(JSON.parse(cached).value.auth.terms_revision).toBe("rev-2");
    expect(cached).not.toContain("api_token");
    expect(cached).not.toContain("client_secret");
    expect(cached).not.toContain("password");
    expect(cached).not.toContain("oauth_credential_key_configured");
  });

  it("rejects malformed admin settings responses and save receipts", async () => {
    for (const json of [async () => "not-an-object", async () => []]) {
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, json }));
      setActivePinia(createPinia());
      const store = useSiteStore();
      await expect(store.loadSystemSettings()).rejects.toThrow("加载设置失败，响应格式异常");
    }

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ saved: "yes" }) }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();
    await expect(store.saveSystemSettings({})).rejects.toThrow("保存结果无法确认，请刷新页面核对");
  });

  it("loads, syncs and unlinks GitHub App installations through session APIs", async () => {
    const installation = {
      installation_id: "17",
      app_id: "12345",
      account_id: "99",
      account_login: "my-org",
      account_type: "Organization",
      repository_selection: "selected",
      status: "active",
    };
    const repo = {
      installation_id: "17",
      repo_external_id: "700",
      normalized_repo: "github.com/my-org/astrbot_plugin_demo",
      repo_url: "https://github.com/my-org/astrbot_plugin_demo",
      full_name: "my-org/astrbot_plugin_demo",
      owner_id: "99",
      owner_login: "my-org",
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ items: [installation], repositories: [repo] }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ installation: { ...installation, status: "suspended" } }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ installation: { ...installation, status: "revoked" } }),
      });
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    const store = usePluginStore();

    await expect(store.loadGithubAppInstallations()).resolves.toEqual({
      items: [installation],
      repositories: [repo],
    });
    await expect(store.syncGithubAppInstallation("17")).resolves.toMatchObject({
      status: "suspended",
    });
    await expect(store.unlinkGithubAppInstallation("17")).resolves.toMatchObject({
      status: "revoked",
    });

    expect(fetchMock.mock.calls.map(([url, init]) => [url, init?.method || "GET"])).toEqual([
      [expect.stringContaining("/v1/me/github-app/installations"), "GET"],
      [expect.stringContaining("/v1/me/github-app/installations/17/sync"), "POST"],
      [expect.stringContaining("/v1/me/github-app/installations/17"), "DELETE"],
    ]);
  });

  it("returns restricted_organizations from GitHub repositories and defaults to an empty list", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          items: [],
          next_page: 2,
          restricted_organizations: ["locked-org"],
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ items: [], next_page: null }),
      });
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    const store = usePluginStore();

    await expect(store.loadGithubRepositories(1)).resolves.toEqual({
      items: [],
      next_page: 2,
      restricted_organizations: ["locked-org"],
    });
    await expect(store.loadGithubRepositories(2)).resolves.toEqual({
      items: [],
      next_page: null,
      restricted_organizations: [],
    });
  });
});

function oauthProvider(
  provider: "github" | "gitlab" | "gitee" | "atomgit" | "gitea",
  label: string,
  enabled = false,
) {
  return {
    provider,
    label,
    host: `${provider}.com`,
    instance_url: `https://${provider}.com`,
    enabled,
    configured: enabled,
    login_path:
      provider === "github" ? "/v1/auth/github/login" : `/v1/auth/oauth/${provider}/login`,
  };
}

const oauthProviders = [
  oauthProvider("github", "GitHub", true),
  oauthProvider("gitlab", "GitLab"),
  oauthProvider("gitee", "Gitee"),
  oauthProvider("atomgit", "AtomGit"),
  oauthProvider("gitea", "Gitea"),
];

describe("loadSiteConfig validation and admin projection", () => {
  it("keeps memory and cache when /v1/site fails or returns invalid data", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          name: "初始站点",
          icon_url: "/logo.webp",
          auth: {
            github_login_enabled: true,
            github_app_enabled: true,
            oauth_providers: oauthProviders,
            terms_revision: "rev-1",
          },
          market: { max_plugin_tags: 1 },
          setup_required: false,
        }),
      }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();
    const loaded = await store.loadSiteConfig();
    expect(loaded.name).toBe("初始站点");
    expect(loaded.auth.oauth_providers).toHaveLength(5);
    expect(loaded.auth.terms_revision).toBe("rev-1");
    expect(loaded.market.max_plugin_tags).toBe(1);
    const initialConfig = JSON.parse(JSON.stringify(store.siteConfig));
    const cachedRaw = localStorage.getItem(SITE_CONFIG_CACHE_KEY);
    expect(cachedRaw).toBeTruthy();

    const badResponses = [
      vi.fn().mockResolvedValue({ ok: false, status: 500, json: async () => ({ name: "错误" }) }),
      vi.fn().mockRejectedValue(new Error("network error")),
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => {
          throw new SyntaxError("bad json");
        },
      }),
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ name: 123, auth: { github_login_enabled: "true" } }),
      }),
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }),
      vi.fn().mockResolvedValue({ ok: true, json: async () => [] }),
    ];
    for (const fetchMock of badResponses) {
      vi.stubGlobal("fetch", fetchMock);
      const result = await store.loadSiteConfig();
      expect(result.setup_required).toBeUndefined();
      expect(JSON.parse(JSON.stringify(store.siteConfig))).toEqual(initialConfig);
      expect(localStorage.getItem(SITE_CONFIG_CACHE_KEY)).toBe(cachedRaw);
    }
  });

  it("keeps cached chunks that /v1/site leaves invalid instead of resetting them to defaults", async () => {
    localStorage.setItem(
      SITE_CONFIG_CACHE_KEY,
      JSON.stringify({
        version: 1,
        savedAt: Date.now(),
        value: {
          name: "缓存站点",
          storage_mode: "local",
          auth: {
            github_login_enabled: true,
            public_login_enabled: false,
            oauth_providers: oauthProviders.slice(0, 1),
          },
          market: { max_plugin_tags: 1, comments_enabled: false },
        },
      }),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          name: "新站点",
          auth: { github_login_enabled: "true" },
          market: { comments_enabled: true, max_plugin_tags: 5 },
        }),
      }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();

    const firstLoad = await store.loadSiteConfig();

    expect(firstLoad.name).toBe("新站点");
    expect(firstLoad.storage_mode).toBe("local");
    expect(firstLoad.auth).toMatchObject({
      github_login_enabled: true,
      public_login_enabled: false,
      oauth_providers: oauthProviders.slice(0, 1),
    });
    expect(firstLoad.market).toMatchObject({ comments_enabled: true, max_plugin_tags: 5 });
    const cachedAfterFirstLoad = JSON.parse(localStorage.getItem(SITE_CONFIG_CACHE_KEY) || "{}");
    expect(cachedAfterFirstLoad.value).toMatchObject({
      name: "新站点",
      storage_mode: "local",
      auth: { github_login_enabled: true, public_login_enabled: false },
      market: { comments_enabled: true, max_plugin_tags: 5 },
    });

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          storage_mode: "postgres",
          auth: { email_registration_enabled: true },
          market: { max_plugin_tags: "8" },
        }),
      }),
    );
    const secondLoad = await store.loadSiteConfig();

    expect(secondLoad.storage_mode).toBeUndefined();
    expect(secondLoad.name).toBe("新站点");
    expect(secondLoad.auth).toMatchObject({
      github_login_enabled: true,
      public_login_enabled: false,
      email_registration_enabled: true,
    });
    expect(secondLoad.market).toMatchObject({ comments_enabled: true, max_plugin_tags: 5 });
    const cachedAfterSecondLoad = JSON.parse(localStorage.getItem(SITE_CONFIG_CACHE_KEY) || "{}");
    expect(cachedAfterSecondLoad.value).toMatchObject({
      auth: {
        github_login_enabled: true,
        public_login_enabled: false,
        email_registration_enabled: true,
      },
      market: { comments_enabled: true, max_plugin_tags: 5 },
    });
    expect(cachedAfterSecondLoad.value.storage_mode).toBeUndefined();
  });

  it("lets explicit false, zero, empty string and empty list in valid chunks override cached values", async () => {
    localStorage.setItem(
      SITE_CONFIG_CACHE_KEY,
      JSON.stringify({
        version: 1,
        savedAt: Date.now(),
        value: {
          name: "缓存站点",
          auth: {
            github_app_slug: "old-slug",
            public_login_enabled: true,
            oauth_providers: oauthProviders,
          },
          market: { max_plugin_tags: 5 },
        },
      }),
    );
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          auth: { github_app_slug: "", public_login_enabled: false, oauth_providers: [] },
          market: { max_plugin_tags: 1 },
        }),
      }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();

    const loaded = await store.loadSiteConfig();

    expect(loaded.name).toBe("缓存站点");
    expect(loaded.auth).toMatchObject({
      github_app_slug: "",
      public_login_enabled: false,
      oauth_providers: [],
    });
    expect(loaded.market.max_plugin_tags).toBe(1);
    const cached = JSON.parse(localStorage.getItem(SITE_CONFIG_CACHE_KEY) || "{}");
    expect(cached.value).toMatchObject({
      auth: { github_app_slug: "", public_login_enabled: false, oauth_providers: [] },
      market: { max_plugin_tags: 1 },
    });
  });

  it("loads a valid legacy cache without setup_required and preserves it on failure", async () => {
    localStorage.setItem(
      SITE_CONFIG_CACHE_KEY,
      JSON.stringify({
        version: 1,
        savedAt: Date.now(),
        value: {
          name: "缓存站点",
          icon_url: "/logo.webp",
          auth: { github_login_enabled: true },
          market: { max_plugin_tags: 1 },
        },
      }),
    );
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
    setActivePinia(createPinia());
    const store = useSiteStore();

    expect(store.siteConfig.name).toBe("缓存站点");
    expect(store.siteConfig.auth.github_login_enabled).toBe(true);
    expect(store.siteConfig.market.max_plugin_tags).toBe(1);
    expect(store.siteConfig.setup_required).toBeUndefined();
    const cachedRaw = localStorage.getItem(SITE_CONFIG_CACHE_KEY);

    const loaded = await store.loadSiteConfig();
    expect(loaded.name).toBe("缓存站点");
    expect(store.siteConfig.name).toBe("缓存站点");
    expect(localStorage.getItem(SITE_CONFIG_CACHE_KEY)).toBe(cachedRaw);
  });

  it("uses a valid setup_required flag independently from invalid site config", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ setup_required: true, name: 123 }),
      }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();
    const loaded = await store.loadSiteConfig();
    expect(loaded.setup_required).toBe(true);
    expect(store.setupStatus.required).toBe(true);
    expect(store.siteConfig.name).toBe("Astrhub 插件市场");
    expect(localStorage.getItem(SITE_CONFIG_CACHE_KEY)).toBeNull();
  });

  it("ignores non-boolean setup_required values", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ name: "站点", setup_required: "false" }),
      }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();
    const loaded = await store.loadSiteConfig();
    expect(loaded.setup_required).toBeUndefined();
    expect(store.setupStatus.required).toBe(false);
    expect(store.siteConfig.name).toBe("站点");
  });

  it("projects only validated public fields from admin settings responses", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          name: "旧站点",
          icon_url: "/old.webp",
          web_url: "https://old.example.com",
          subtitle: "old",
          description: "old",
          contact_email: "old@example.com",
          docs_url: "https://docs.example.com",
          storage_mode: "local",
          setup_required: false,
          auth: {
            github_login_enabled: true,
            public_login_enabled: true,
            email_service_enabled: true,
            github_app_enabled: true,
            github_app_configured: true,
            github_app_slug: "app-slug",
            oauth_providers: oauthProviders,
            terms_revision: "rev-1",
          },
          market: { max_plugin_tags: 8, plugin_auto_approve_enabled: true },
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          saved: true,
          restart_required: false,
          settings: {
            site: {
              name: "新站点",
              icon_url: "/new.webp",
              docs_url: "",
              storage_mode: "local",
            },
            auth: {
              github_login_enabled: false,
              public_login_enabled: false,
              github_app_enabled: false,
              github_app_slug: "bad-slug",
              oauth_providers: oauthProviders.slice(0, 1),
              terms_revision: "changed",
              oauth_credential_key_configured: true,
              email_service_enabled: false,
            },
            market: {
              submissions_enabled: false,
              max_plugin_tags: 1,
              plugin_auto_approve_enabled: false,
              api_token: "secret-token",
              api_token_configured: true,
            },
            github: { client_secret: "secret-github" },
            email: { smtp: { password: "secret-smtp" } },
          },
        }),
      });
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    const store = useSiteStore();
    await store.loadSiteConfig();

    await store.saveSystemSettings({});

    expect(store.siteConfig.name).toBe("新站点");
    expect(store.siteConfig.icon_url).toBe("/new.webp");
    expect(store.siteConfig.contact_email).toBe("old@example.com");
    expect(store.siteConfig.docs_url).toBe("");
    expect(store.siteConfig.storage_mode).toBe("local");
    expect(store.siteConfig.auth.github_login_enabled).toBe(false);
    expect(store.siteConfig.auth.public_login_enabled).toBe(false);
    expect(store.siteConfig.auth.github_app_enabled).toBe(true);
    expect(store.siteConfig.auth.github_app_configured).toBe(true);
    expect(store.siteConfig.auth.github_app_slug).toBe("app-slug");
    expect(store.siteConfig.auth.oauth_providers).toEqual([]);
    expect(store.siteConfig.auth.terms_revision).toBe("changed");
    expect(store.siteConfig.auth.email_service_enabled).toBe(true);
    expect(store.siteConfig.auth).not.toHaveProperty("oauth_credential_key_configured");
    expect(store.siteConfig.market.submissions_enabled).toBe(false);
    expect(store.siteConfig.market.max_plugin_tags).toBe(1);
    expect(store.siteConfig.market.plugin_auto_approve_enabled).toBe(false);
    expect(store.siteConfig.market).not.toHaveProperty("api_token");
    expect(store.siteConfig.market).not.toHaveProperty("api_token_configured");
    expect(store.siteConfig).not.toHaveProperty("github");
    expect(store.siteConfig).not.toHaveProperty("email");
    expect(JSON.stringify(store.siteConfig)).not.toContain("secret");
    const cachedAfterSave = localStorage.getItem(SITE_CONFIG_CACHE_KEY) ?? "";
    expect(JSON.parse(cachedAfterSave).value).toMatchObject({
      name: "新站点",
      auth: { terms_revision: "changed" },
    });
    expect(cachedAfterSave).not.toContain("secret");
    expect(cachedAfterSave).not.toContain("oauth_credential_key_configured");
    expect(cachedAfterSave).not.toContain("api_token");
  });

  it("leaves site state unchanged when admin settings response is malformed", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ name: "旧站点", icon_url: "/old.webp" }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({
          saved: true,
          settings: { site: { name: 123 }, auth: { oauth_providers: [] } },
        }),
      });
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    const store = useSiteStore();
    await store.loadSiteConfig();
    const before = JSON.parse(JSON.stringify(store.siteConfig));
    await store.saveSystemSettings({});
    expect(JSON.parse(JSON.stringify(store.siteConfig))).toEqual(before);
  });

  const oauthLoginFlags = {
    github_login_enabled: true,
    gitlab_login_enabled: false,
    gitee_login_enabled: false,
    atomgit_login_enabled: false,
    gitea_login_enabled: false,
  };

  const baseAdminAuth = {
    ...oauthLoginFlags,
    public_login_enabled: true,
    email_registration_enabled: false,
    email_verification_required: true,
    email_service_enabled: false,
    github_app_enabled: false,
    github_app_configured: false,
    github_app_slug: "old-slug",
    oauth_providers: oauthProviders,
    terms_revision: "rev-1",
  };

  const sitePayload = (auth: Partial<typeof baseAdminAuth> = {}) => ({
    name: "旧站点",
    icon_url: "/old.webp",
    storage_mode: "local",
    auth: { ...baseAdminAuth, ...auth },
    market: { max_plugin_tags: 8, plugin_auto_approve_enabled: true },
  });

  const saved = (settings: unknown) => ({ saved: true, settings });

  // 读取缓存条目的 value，便于断言保存后的同步结果。
  const cachedSiteValue = () =>
    JSON.parse(localStorage.getItem(SITE_CONFIG_CACHE_KEY) || "{}").value;

  function createAdminSaveStore(...responses: unknown[]) {
    const queue = [...responses];
    const fetchMock = vi.fn(async () => {
      const payload = queue.shift();
      if (payload === undefined) throw new Error("unexpected fetch");
      return { ok: true, json: async () => payload };
    });
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    return { store: useSiteStore(), fetchMock };
  }

  it("syncs admin email and GitHub App display states and refreshes the cache", async () => {
    const loginFlags = { ...oauthLoginFlags, public_login_enabled: true };
    const { store, fetchMock } = createAdminSaveStore(
      sitePayload(),
      saved({
        auth: loginFlags,
        github_app: {
          enabled: true,
          configured: true,
          slug: "new-slug",
          app_id: "app-id-secret",
          client_secret_configured: true,
        },
        email: {
          provider: "cloudflare",
          smtp: { password: "secret-smtp" },
          cloudflare: { api_token: "secret-cloudflare" },
        },
      }),
      saved({
        auth: loginFlags,
        github_app: { enabled: false, configured: false, slug: "" },
        email: { provider: "disabled" },
      }),
    );
    await store.loadSiteConfig();

    await store.saveSystemSettings({});
    expect(store.siteConfig.name).toBe("旧站点");
    expect(store.siteConfig.storage_mode).toBe("local");
    expect(store.siteConfig.auth.github_app_enabled).toBe(true);
    expect(store.siteConfig.auth.github_app_configured).toBe(true);
    expect(store.siteConfig.auth.github_app_slug).toBe("new-slug");
    expect(store.siteConfig.auth.email_service_enabled).toBe(true);
    expect(store.siteConfig.auth.oauth_providers).toEqual(oauthProviders);
    expect(store.siteConfig.auth.terms_revision).toBe("rev-1");
    expect(store.siteConfig).not.toHaveProperty("email");
    expect(store.siteConfig).not.toHaveProperty("github_app");
    expect(JSON.stringify(store.siteConfig)).not.toContain("secret");
    expect(cachedSiteValue()).toMatchObject({
      name: "旧站点",
      storage_mode: "local",
      auth: {
        github_app_enabled: true,
        github_app_configured: true,
        github_app_slug: "new-slug",
        email_service_enabled: true,
        oauth_providers: oauthProviders,
        terms_revision: "rev-1",
      },
    });
    expect(localStorage.getItem(SITE_CONFIG_CACHE_KEY) ?? "").not.toContain("secret");

    await store.saveSystemSettings({});
    expect(store.siteConfig.auth.github_app_enabled).toBe(false);
    expect(store.siteConfig.auth.github_app_configured).toBe(false);
    expect(store.siteConfig.auth.github_app_slug).toBe("");
    expect(store.siteConfig.auth.email_service_enabled).toBe(false);
    expect(store.siteConfig.auth.oauth_providers).toEqual(oauthProviders);
    expect(cachedSiteValue().auth).toMatchObject({
      github_app_enabled: false,
      github_app_configured: false,
      github_app_slug: "",
      email_service_enabled: false,
      oauth_providers: oauthProviders,
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("applies partial admin responses and keeps omitted display fields", async () => {
    const { store, fetchMock } = createAdminSaveStore(
      sitePayload({
        email_service_enabled: true,
        github_app_enabled: true,
        github_app_configured: true,
        github_app_slug: "old-slug",
      }),
      saved({ auth: oauthLoginFlags, github_app: { enabled: false } }),
      saved({ site: { name: "部分更新站点" } }),
    );
    await store.loadSiteConfig();

    await store.saveSystemSettings({});
    expect(store.siteConfig.name).toBe("旧站点");
    expect(store.siteConfig.auth.github_app_enabled).toBe(false);
    expect(store.siteConfig.auth.github_app_configured).toBe(true);
    expect(store.siteConfig.auth.github_app_slug).toBe("old-slug");
    expect(store.siteConfig.auth.email_service_enabled).toBe(true);
    expect(store.siteConfig.auth.oauth_providers).toEqual(oauthProviders);
    expect(cachedSiteValue()).toMatchObject({
      name: "旧站点",
      auth: {
        github_app_enabled: false,
        github_app_configured: true,
        github_app_slug: "old-slug",
        email_service_enabled: true,
        oauth_providers: oauthProviders,
      },
    });

    await store.saveSystemSettings({});
    expect(store.siteConfig.name).toBe("部分更新站点");
    expect(store.siteConfig.auth.github_app_enabled).toBe(false);
    expect(store.siteConfig.auth.github_app_configured).toBe(true);
    expect(store.siteConfig.auth.github_app_slug).toBe("old-slug");
    expect(store.siteConfig.auth.email_service_enabled).toBe(true);
    expect(store.siteConfig.auth.oauth_providers).toEqual(oauthProviders);
    expect(store.siteConfig.market.max_plugin_tags).toBe(8);
    expect(cachedSiteValue()).toMatchObject({
      name: "部分更新站点",
      auth: { github_app_enabled: false, github_app_slug: "old-slug", email_service_enabled: true },
      market: { max_plugin_tags: 8 },
    });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it.each([
    { email: { provider: "" } },
    { email: { provider: 1 } },
    { email: [] },
    { github_app: { enabled: "false" } },
    { github_app: { configured: 1 } },
    { github_app: { slug: 123 } },
    { site: { name: 123 }, email: { provider: "" }, github_app: [] },
  ])("keeps site state and cache for invalid admin display fields", async (settings) => {
    const { store, fetchMock } = createAdminSaveStore(
      sitePayload({
        email_service_enabled: true,
        github_app_enabled: true,
        github_app_configured: true,
        github_app_slug: "old-slug",
      }),
      saved(settings),
    );
    await store.loadSiteConfig();
    const before = JSON.parse(JSON.stringify(store.siteConfig));
    const cached = localStorage.getItem(SITE_CONFIG_CACHE_KEY);

    await store.saveSystemSettings({});

    expect(JSON.parse(JSON.stringify(store.siteConfig))).toEqual(before);
    expect(localStorage.getItem(SITE_CONFIG_CACHE_KEY)).toBe(cached);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it.each([
    {
      name: "clears stale full OAuth list when a login switch is disabled",
      initial: sitePayload(),
      next: { ...oauthLoginFlags, github_login_enabled: false },
      expected: { github_login_enabled: false, gitlab_login_enabled: false },
    },
    {
      name: "clears partial OAuth list when a newly enabled provider is missing",
      initial: sitePayload({ oauth_providers: oauthProviders.slice(0, 1) }),
      next: { ...oauthLoginFlags, gitlab_login_enabled: true },
      expected: { github_login_enabled: true, gitlab_login_enabled: true },
    },
  ])("$name", async ({ initial, next, expected }) => {
    const { store, fetchMock } = createAdminSaveStore(initial, saved({ auth: next }));
    await store.loadSiteConfig();

    await store.saveSystemSettings({});

    expect(store.siteConfig.auth).toMatchObject({
      ...expected,
      oauth_providers: [],
      terms_revision: "rev-1",
    });
    expect(cachedSiteValue().auth).toMatchObject({
      ...expected,
      oauth_providers: [],
      terms_revision: "rev-1",
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("loadSetupStatus validation", () => {
  it("parses strict setup status and local mode fields", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          required: true,
          missing: ["core_admin"],
          storage_mode: "local",
          local_data_path: "/data/market-state.json",
          database_configured: false,
          redis_configured: false,
          saved_setup: { site: { name: "已保存站点", icon_url: "/logo.webp" } },
          restart_required: true,
        }),
      }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();
    const status = await store.loadSetupStatus();
    expect(status.required).toBe(true);
    expect(status.missing).toEqual(["core_admin"]);
    expect(status.storage_mode).toBe("local");
    expect(status.local_data_path).toBe("/data/market-state.json");
    expect(status.database_configured).toBe(false);
    expect(status.redis_configured).toBe(false);
    expect(status.restart_required).toBe(true);
    expect(status.saved_setup.site.name).toBe("已保存站点");
  });

  it("accepts a minimal valid setup status without coercing missing fields", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ required: false }) }),
    );
    setActivePinia(createPinia());
    const store = useSiteStore();
    const status = await store.loadSetupStatus();
    expect(status.required).toBe(false);
    expect(status.missing).toEqual([]);
    expect(status.storage_mode).toBe("postgres");
    expect(status.database_configured).toBe(false);
  });

  it("rejects malformed setup status responses without marking setup complete", async () => {
    setActivePinia(createPinia());
    const store = useSiteStore();
    store.setupStatus = {
      ...store.setupStatus,
      required: true,
      missing: ["core_admin"],
    };
    const malformed = [
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }),
      vi.fn().mockResolvedValue({ ok: true, json: async () => ({ required: "false" }) }),
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ required: false, database_configured: "yes" }),
      }),
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => {
          throw new SyntaxError("bad json");
        },
      }),
      vi.fn().mockResolvedValue({
        ok: false,
        status: 500,
        json: async () => ({ required: false }),
      }),
      vi.fn().mockRejectedValue(new TypeError("Failed to fetch")),
    ];
    for (const fetchMock of malformed) {
      vi.stubGlobal("fetch", fetchMock);
      await expect(store.loadSetupStatus()).rejects.toThrow("加载安装状态失败，请稍后重试");
      expect(store.setupStatus.required).toBe(true);
      expect(store.setupStatus.missing).toEqual(["core_admin"]);
    }
  });

  it("treats only the public setup status 404 as completed", async () => {
    setActivePinia(createPinia());
    const store = useSiteStore();
    store.setupStatus = { ...store.setupStatus, required: true, missing: ["core_admin"] };

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({}) }),
    );
    const status = await store.loadSetupStatus();
    expect(status.required).toBe(false);
    expect(store.setupStatus.missing).toEqual([]);

    store.setupStatus = { ...store.setupStatus, required: true, missing: ["core_admin"] };
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({}) }),
    );
    await expect(store.loadAdminSetupStatus()).rejects.toThrow("加载安装状态失败，请稍后重试");
    expect(store.setupStatus.required).toBe(true);
    expect(store.setupStatus.missing).toEqual(["core_admin"]);
  });

  it("restores top-level site fallback and drops passwords and unsupported saved_setup fields", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          required: true,
          site: { name: "顶层站点", icon_url: "/top.webp" },
          saved_setup: {
            postgres: {
              host: "db.internal",
              port: 5433,
              database: "market",
              username: "market",
              password: "pg-secret",
              ssl: true,
              extra: "ignored",
            },
            redis: {
              host: "redis.internal",
              port: 6380,
              database: 2,
              password: "redis-secret",
              ssl: false,
            },
            admin: { username: "root", password: "admin-secret" },
            auth: { github_login_enabled: true },
            email: { smtp: { password: "mail-secret" } },
          },
        }),
      }),
    );
    const store = useSiteStore();
    const status = await store.loadSetupStatus();

    expect(status.saved_setup.site.name).toBe("顶层站点");
    expect(status.saved_setup.site.icon_url).toBe("/top.webp");
    expect(status.saved_setup.admin).toEqual({ username: "root", password: "" });
    expect(status.saved_setup.postgres).toEqual({
      host: "db.internal",
      port: 5433,
      database: "market",
      username: "market",
      password: "",
      ssl: true,
    });
    expect(status.saved_setup.redis).toMatchObject({
      host: "redis.internal",
      port: 6380,
      database: 2,
      password: "",
      ssl: false,
    });
    expect(Object.keys(status.saved_setup).sort()).toEqual(["admin", "postgres", "redis", "site"]);
    expect(Object.keys(status.saved_setup.site).sort()).toEqual([
      "contact_email",
      "description",
      "docs_url",
      "icon_url",
      "name",
      "subtitle",
      "web_url",
    ]);
    expect(status.saved_setup.admin.password).toBe("");
    expect(status.saved_setup.postgres.password).toBe("");
    expect(status.saved_setup.redis.password).toBe("");
    expect(JSON.stringify(status.saved_setup)).not.toContain("secret");
  });

  it("falls back to top-level site and ignores malformed saved_setup sections", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({
          required: true,
          site: { name: "顶层站点", icon_url: "/top.webp" },
          saved_setup: {
            site: { name: 123 },
            postgres: { host: "db", port: "not-a-port", password: "pg-secret", ssl: "yes" },
            redis: [],
            admin: { username: { name: "root" }, password: "admin-secret" },
          },
        }),
      }),
    );
    const store = useSiteStore();
    const status = await store.loadSetupStatus();

    expect(status.saved_setup.site.name).toBe("顶层站点");
    expect(status.saved_setup.site.icon_url).toBe("/top.webp");
    expect(status.saved_setup.postgres).toMatchObject({
      host: "127.0.0.1",
      port: 5432,
      database: "",
      username: "",
      password: "",
      ssl: false,
    });
    expect(status.saved_setup.redis).toMatchObject({
      host: "127.0.0.1",
      port: 6379,
      database: 0,
      password: "",
      ssl: false,
    });
    expect(status.saved_setup.admin).toEqual({ username: "admin", password: "" });
    expect(Object.keys(status.saved_setup).sort()).toEqual(["admin", "postgres", "redis", "site"]);
    expect(status.saved_setup.postgres.password).toBe("");
    expect(status.saved_setup.redis.password).toBe("");
    expect(JSON.stringify(status.saved_setup)).not.toContain("secret");
  });
});

describe("saveSetupConfig receipt handling", () => {
  const setupPayloads: ["local" | "postgres", SetupSubmitPayload][] = [
    [
      "local",
      {
        site: { name: "本地站点", icon_url: "/logo.webp" },
        admin: { username: "admin", password: "password123" },
      },
    ],
    [
      "postgres",
      {
        site: { name: "完整站点", icon_url: "/logo.webp" },
        admin: { username: "admin", password: "password123" },
        postgres: {
          host: "db.internal",
          port: 5432,
          database: "market",
          username: "market",
          password: "pg-secret",
          ssl: false,
        },
        redis: {
          host: "redis.internal",
          port: 6379,
          database: 0,
          password: "redis-secret",
          ssl: false,
        },
      },
    ],
  ];

  it.each(setupPayloads)(
    "completes %s setup after one POST with a valid saved and activated receipt",
    async (mode, payload) => {
      const fetchMock = vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ saved: true, activated: true, restart_required: false }),
      });
      vi.stubGlobal("fetch", fetchMock);
      setActivePinia(createPinia());
      const store = useSiteStore();
      store.setupStatus = {
        ...store.setupStatus,
        required: true,
        missing: ["core_admin"],
        storage_mode: mode,
        saved_setup: {
          ...store.setupStatus.saved_setup,
          site: { ...store.setupStatus.saved_setup.site, name: "待完成站点" },
          admin: { username: "pending", password: "" },
        },
      };

      await expect(store.saveSetupConfig(payload)).resolves.toMatchObject({
        saved: true,
        activated: true,
      });

      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toContain("/v1/setup");
      expect(init.method).toBe("POST");
      expect(init.body).toBe(JSON.stringify(payload));
      expect(store.setupStatus.required).toBe(false);
      expect(store.setupStatus.missing).toEqual([]);
      expect(store.setupStatus.saved_setup.site.name).toBe("Astrhub 插件市场");
      expect(store.setupStatus.saved_setup.admin).toEqual({ username: "admin", password: "" });
    },
  );

  it("keeps pending setup state and business error when /v1/setup returns an error", async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 400,
      json: async () => ({ error: "核心管理员密码至少 8 位" }),
    });
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    const store = useSiteStore();
    store.setupStatus = {
      ...store.setupStatus,
      required: true,
      missing: ["core_admin"],
      saved_setup: {
        ...store.setupStatus.saved_setup,
        site: { ...store.setupStatus.saved_setup.site, name: "未完成站点" },
      },
    };
    const before = JSON.parse(JSON.stringify(store.setupStatus));

    await expect(store.saveSetupConfig(setupPayloads[0][1])).rejects.toThrow(
      "核心管理员密码至少 8 位",
    );

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(JSON.parse(JSON.stringify(store.setupStatus))).toEqual(before);
  });

  const invalidReceipts: [string, () => Promise<unknown>][] = [
    [
      "an HTML response",
      async () => {
        throw new SyntaxError("Unexpected token <");
      },
    ],
    ["an empty object", async () => ({})],
    ["string boolean flags", async () => ({ saved: "true", activated: "true" })],
    ["a missing activation flag", async () => ({ saved: true })],
  ];

  it.each(invalidReceipts)("rejects %s without changing setup state", async (_label, json) => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json });
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    const store = useSiteStore();
    store.setupStatus = {
      ...store.setupStatus,
      required: true,
      missing: ["core_admin"],
      saved_setup: {
        ...store.setupStatus.saved_setup,
        site: { ...store.setupStatus.saved_setup.site, name: "未完成站点" },
      },
    };
    const before = JSON.parse(JSON.stringify(store.setupStatus));

    await expect(store.saveSetupConfig(setupPayloads[0][1])).rejects.toThrow(
      "安装结果无法确认，请刷新页面核对",
    );

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(JSON.parse(JSON.stringify(store.setupStatus))).toEqual(before);
  });
});
