// @vitest-environment jsdom
import { createPinia, setActivePinia } from "pinia";
import { beforeEach, describe, expect, it, vi } from "vite-plus/test";
import { SITE_CONFIG_CACHE_KEY } from "@/utils/bootstrapCache";
import { usePluginStore } from "./plugins";

describe("loadSiteConfig setup_required integration", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.unstubAllGlobals();
  });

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
    const store = usePluginStore();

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
    const store = usePluginStore();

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
    const store = usePluginStore();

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
        json: async () => ({ saved: true, settings: {} }),
      });
    vi.stubGlobal("fetch", fetchMock);
    setActivePinia(createPinia());
    const store = usePluginStore();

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
