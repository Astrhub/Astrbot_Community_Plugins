import { describe, expect, expectTypeOf, it, vi } from "vite-plus/test";
import type { SetupSavedConfig, SiteConfig } from "@/types";
import {
  createDefaultSetupConfig,
  parseAdminSettingsResponse,
  parseAdminSiteSettings,
  parseSaveSystemSettingsResponse,
  parseSendTestEmailResponse,
  parseSetupRequiredFlag,
  parseSetupStatus,
  parseSetupReceipt,
  parseSiteConfig,
  parseVerifyGithubTokenResponse,
  resolveMaxPluginTags,
  type SiteFieldsPatch,
} from "./site";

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

describe("site schemas", () => {
  it("accepts valid partial configs, empty strings, relative icons and local mode", () => {
    expect(parseSiteConfig({ name: "Market" })).toEqual({ name: "Market" });
    expect(parseSiteConfig({ auth: { github_login_enabled: true } })).toEqual({
      auth: { github_login_enabled: true },
    });
    expect(
      parseSiteConfig({
        icon_url: "/logo.webp",
        subtitle: "",
        contact_email: "",
        docs_url: "",
      }),
    ).toEqual({
      icon_url: "/logo.webp",
      subtitle: "",
      contact_email: "",
      docs_url: "",
    });
    expect(parseSiteConfig({ name: "Local", storage_mode: "local" })).toEqual({
      name: "Local",
      storage_mode: "local",
    });
  });

  it("keeps public optional fields, GitHub App flags, five OAuth platforms and zero tags", () => {
    expect(
      parseSiteConfig({
        name: "Market",
        extra: "ignored",
        auth: {
          github_app_enabled: true,
          github_app_configured: true,
          github_app_slug: "astrhub-market",
          oauth_providers: oauthProviders,
          terms_revision: "rev-1",
          email_service_enabled: true,
          oauth_credential_key_configured: true,
        },
        market: {
          max_plugin_tags: 1,
          plugin_auto_approve_enabled: true,
          api_token: "ignored",
        },
      }),
    ).toEqual({
      name: "Market",
      auth: {
        github_app_enabled: true,
        github_app_configured: true,
        github_app_slug: "astrhub-market",
        oauth_providers: oauthProviders,
        terms_revision: "rev-1",
        email_service_enabled: true,
      },
      market: {
        max_plugin_tags: 1,
        plugin_auto_approve_enabled: true,
      },
    });
  });

  it("rejects empty shells, wrong types and coercion attempts", () => {
    expect(parseSiteConfig({})).toBeNull();
    expect(parseSiteConfig({ setup_required: false })).toBeNull();
    expect(parseSiteConfig({ auth: {} })).toBeNull();
    expect(parseSiteConfig({ market: { unknown: true } })).toBeNull();
    expect(parseSiteConfig(null)).toBeNull();
    expect(parseSiteConfig([])).toBeNull();
    expect(parseSiteConfig({ name: 1 })).toBeNull();
    expect(parseSiteConfig({ auth: { github_login_enabled: "true" } })).toBeNull();
    expect(parseSiteConfig({ market: { max_plugin_tags: "8" } })).toBeNull();
    expect(parseSiteConfig({ market: { max_plugin_tags: -1 } })).toBeNull();
    expect(parseSiteConfig({ market: { max_plugin_tags: 1.5 } })).toBeNull();
  });

  it("accepts max_plugin_tags from 1 to 50 and resolves the effective tag limit", () => {
    expect(
      parseSiteConfig({ market: { max_plugin_tags: 1, plugin_auto_approve_enabled: true } }),
    ).toEqual({ market: { max_plugin_tags: 1, plugin_auto_approve_enabled: true } });
    expect(
      parseSiteConfig({ market: { review_mode: "external", review_auto_approve_enabled: true } }),
    ).toEqual({ market: { review_mode: "external", review_auto_approve_enabled: true } });
    expect(parseSiteConfig({ market: { review_mode: "unknown" } })).toBeNull();
    expect(parseSiteConfig({ market: { max_plugin_tags: 50 } })).toEqual({
      market: { max_plugin_tags: 50 },
    });
    expect(parseSiteConfig({ market: { max_plugin_tags: 0 } })).toBeNull();
    expect(parseSiteConfig({ market: { max_plugin_tags: 51 } })).toBeNull();
    expect(parseSiteConfig({ market: { plugin_auto_approve_enabled: "true" } })).toBeNull();

    expect(resolveMaxPluginTags(undefined)).toBe(8);
    expect(resolveMaxPluginTags({})).toBe(8);
    expect(resolveMaxPluginTags({ max_plugin_tags: 1 })).toBe(1);
  });

  it("parses only boolean setup_required flags", () => {
    expect(parseSetupRequiredFlag({ setup_required: true })).toBe(true);
    expect(parseSetupRequiredFlag({ setup_required: false })).toBe(false);
    expect(parseSetupRequiredFlag({ setup_required: "false" })).toBeUndefined();
    expect(parseSetupRequiredFlag({})).toBeUndefined();
    expect(parseSetupRequiredFlag(null)).toBeUndefined();
  });

  it("validates setup status responses strictly", () => {
    const status = {
      required: false,
      missing: [],
      storage_mode: "local",
      local_data_path: "/var/lib/astrbot-market/market-state.json",
      database_configured: true,
      redis_configured: true,
      saved_setup: {},
      restart_required: false,
    };
    expect(parseSetupStatus(status)).toEqual(status);
    expect(parseSetupStatus({ required: true })).toEqual({ required: true });
    expect(parseSetupStatus({})).toBeNull();
    expect(parseSetupStatus({ required: "false" })).toBeNull();
    expect(parseSetupStatus({ required: false, database_configured: "yes" })).toBeNull();
    expect(parseSetupStatus({ required: false, missing: "core_admin" })).toBeNull();
    expect(parseSetupStatus({ required: false, saved_setup: [] })).toBeNull();
  });

  it("projects supported saved_setup fields and strips passwords and unrelated settings", () => {
    expect(
      parseSetupStatus({
        required: true,
        site: { name: "顶层站点", icon_url: "/top.webp", contact_email: "ops@example.org" },
        saved_setup: {
          site: { name: "已保存站点", icon_url: "/saved.webp", extra: "ignored" },
          postgres: {
            host: "db.internal",
            port: 5433,
            database: "market",
            username: "market",
            password: "pg-secret",
            ssl: true,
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
          market: { plugin_auto_approve_enabled: true },
          email: { smtp: { password: "mail-secret" } },
        },
      }),
    ).toEqual({
      required: true,
      site: { name: "顶层站点", icon_url: "/top.webp", contact_email: "ops@example.org" },
      saved_setup: {
        site: { name: "已保存站点", icon_url: "/saved.webp" },
        postgres: {
          host: "db.internal",
          port: 5433,
          database: "market",
          username: "market",
          ssl: true,
        },
        redis: { host: "redis.internal", port: 6380, database: 2, ssl: false },
        admin: { username: "root" },
      },
    });
  });

  it("drops malformed saved_setup sections without accepting malicious values", () => {
    const parsed = parseSetupStatus({
      required: true,
      site: { name: 123 },
      saved_setup: {
        site: { name: 123, icon_url: ["bad"] },
        postgres: { host: "db", port: "5432", password: "pg-secret", ssl: "yes" },
        redis: { host: "redis", port: 6379, database: -1 },
        admin: { username: { name: "root" }, password: "admin-secret" },
      },
    });
    expect(parsed).toEqual({ required: true, saved_setup: {} });
    expect(
      parseSetupStatus({ required: true, saved_setup: { admin: { password: "secret" } } }),
    ).toEqual({ required: true, saved_setup: {} });
    expect(JSON.stringify(parsed)).not.toContain("secret");
  });

  it("fills defaults for admin settings responses and falls back per malformed block", () => {
    const response = {
      site: { name: "Admin" },
      auth: {
        github_login_enabled: true,
        oauth_credential_key_configured: true,
        terms_revision: "rev-3",
      },
      github: { client_id: "client-id", client_secret: "********", client_secret_configured: true },
      github_app: {
        enabled: true,
        app_id: "12345",
        slug: "astrhub-market",
        client_id: "Iv1.client123",
        callback_url: "https://market.example.com/v1/auth/github-app/callback",
        configured: true,
        client_secret_configured: true,
        private_key_configured: true,
        webhook_secret_configured: true,
      },
      gitlab: {
        client_id: "gitlab-id",
        client_secret: "********",
        client_secret_configured: true,
        callback_url: "https://market.example.com/v1/auth/oauth/gitlab/callback",
        scope: "read_user",
      },
      atomgit: { client_id: "atomgit-id", api_base_url: "https://gitcode.com/api" },
      market: {
        max_plugin_tags: 3,
        api_token: "********",
        api_token_configured: true,
        api_token_previews: ["s***n"],
        api_token_statuses: [
          {
            token: "s***n",
            disabled: true,
            status: "rate_limited",
            error_code: 403,
            error_message: "rate limited",
            retry_after_seconds: 60,
            reset_at: "2026-01-01T00:00:00Z",
            checked_at: "2026-01-01T00:00:00Z",
          },
        ],
        metadata_sync_enabled: false,
        metadata_sync_interval_seconds: 600,
        api_token_remove_indexes: [0],
      },
      email: {
        provider: "smtp",
        daily_limit: 20,
        verification_daily_limit_per_user: 2,
        smtp: {
          host: "smtp.example.com",
          port: 465,
          username: "user",
          password: "********",
          password_configured: true,
          from_address: "noreply@example.com",
          ssl: true,
          encryption: "ssl_tls",
          auth_method: "login",
          validate_certs: false,
        },
        cloudflare: {
          account_id: "cf-account",
          api_token: "********",
          api_token_configured: true,
          api_token_previews: ["c***d"],
          from_address: "noreply@example.com",
        },
      },
      postgres: { host: "ignored" },
    };
    const defaults = createDefaultSetupConfig();
    const settings = parseAdminSettingsResponse(response)!;
    expect(settings.admin).toEqual(defaults.admin);
    expect(settings.postgres).toEqual(defaults.postgres);
    expect(settings.site).toMatchObject({ name: "Admin", docs_url: defaults.site.docs_url });
    expect(settings.auth).toMatchObject({
      github_login_enabled: true,
      public_login_enabled: true,
      oauth_credential_key_configured: true,
      terms_revision: "rev-3",
    });
    expect(settings.github).toMatchObject({
      client_id: "client-id",
      client_secret: "********",
      client_secret_configured: true,
      callback_url: defaults.github.callback_url,
    });
    expect(settings.github_app).toMatchObject({
      enabled: true,
      configured: true,
      webhook_secret_configured: true,
    });
    expect(settings.gitlab).toMatchObject({
      client_id: "gitlab-id",
      client_secret_configured: true,
      callback_url: "https://market.example.com/v1/auth/oauth/gitlab/callback",
      scope: "read_user",
    });
    expect(settings.gitee).toEqual(defaults.gitee);
    expect(settings.atomgit).toMatchObject({
      client_id: "atomgit-id",
      api_base_url: "https://gitcode.com/api",
    });
    expect(settings.market).toMatchObject({
      max_plugin_tags: 3,
      api_token_configured: true,
      api_token_previews: ["s***n"],
      api_token_statuses: [{ token: "s***n", status: "rate_limited", error_code: 403 }],
      metadata_sync_interval_seconds: 600,
      api_token_remove_indexes: [],
    });
    expect(settings.email).toMatchObject({
      provider: "smtp",
      daily_limit: 20,
      smtp: { host: "smtp.example.com", port: 465, password_configured: true },
      cloudflare: { api_token_configured: true, api_token_previews: ["c***d"] },
    });

    const partial = parseAdminSettingsResponse({
      site: { name: "Admin" },
      auth: { github_login_enabled: "yes" },
      github_app: [],
      market: { max_plugin_tags: "8" },
      email: {
        provider: "smtp",
        smtp: { port: "465" },
        cloudflare: { api_token_configured: true },
      },
    })!;
    expect(partial.site.name).toBe("Admin");
    expect(partial.auth).toEqual(defaults.auth);
    expect(partial.github).toEqual(defaults.github);
    expect(partial.github_app).toEqual(defaults.github_app);
    expect(partial.market).toEqual(defaults.market);
    expect(partial.email).toMatchObject({
      provider: "smtp",
      smtp: { port: 587 },
      cloudflare: { api_token_configured: true },
    });
    expect(parseAdminSettingsResponse("not-an-object")).toBeNull();
    expect(parseAdminSettingsResponse([])).toBeNull();
    expect(parseAdminSettingsResponse(null)).toBeNull();

    // 公开配置解析只保留白名单字段，管理端凭据不会进入 SiteConfigPatch。
    expect(parseSiteConfig(response)).toEqual({
      auth: { github_login_enabled: true, terms_revision: "rev-3" },
      market: { max_plugin_tags: 3 },
    });
    expect(JSON.stringify(parseSiteConfig(response))).not.toMatch(
      /client_secret|api_token|password/,
    );
  });

  it("validates the save, token verify and test email receipts", () => {
    expect(
      parseSaveSystemSettingsResponse({ saved: true, restart_required: false, settings: {} }),
    ).toEqual({ saved: true, restart_required: false, settings: {} });
    expect(parseSaveSystemSettingsResponse({ saved: "yes" })).toBeNull();
    expect(parseSaveSystemSettingsResponse({ saved: true, restart_required: "no" })).toBeNull();
    expect(parseSaveSystemSettingsResponse({ saved: true, settings: [] })).toBeNull();

    expect(
      parseVerifyGithubTokenResponse({ api_token: "********", api_token_previews: ["s***n"] }),
    ).toMatchObject({
      api_token: "********",
      api_token_previews: ["s***n"],
      api_token_configured: false,
      api_token_remove_indexes: [],
    });
    expect(
      parseVerifyGithubTokenResponse({ api_token: "********", max_plugin_tags: "8" }),
    ).toBeNull();
    expect(parseVerifyGithubTokenResponse("not-an-object")).toBeNull();

    expect(parseSendTestEmailResponse({ sent: true })).toEqual({ sent: true });
    expect(parseSendTestEmailResponse({ sent: "true" })).toBeNull();
    expect(parseSendTestEmailResponse({})).toBeNull();
    expect(parseSendTestEmailResponse(null)).toBeNull();
  });

  it("projects only validated public fields from admin settings responses", () => {
    const adminSettings = parseAdminSiteSettings({
      site: {
        name: "Admin",
        icon_url: "/icon.webp",
        storage_mode: "local",
      },
      auth: {
        github_login_enabled: false,
        oauth_providers: oauthProviders,
        terms_revision: "rev-2",
        github_app_enabled: true,
        oauth_credential_key_configured: true,
      },
      market: {
        max_plugin_tags: 1,
        plugin_auto_approve_enabled: true,
        api_token: "secret",
      },
      github_app: { enabled: true },
    });
    expect(adminSettings).toEqual({
      name: "Admin",
      icon_url: "/icon.webp",
      auth: { github_login_enabled: false, terms_revision: "rev-2", github_app_enabled: true },
      market: { max_plugin_tags: 1, plugin_auto_approve_enabled: true },
    });
    expect(adminSettings?.auth).not.toHaveProperty("oauth_credential_key_configured");
    expect(adminSettings?.auth).not.toHaveProperty("oauth_providers");
    expect(adminSettings?.market).not.toHaveProperty("api_token");
    expect(parseAdminSiteSettings({ market: { plugin_auto_approve_enabled: false } })).toEqual({
      market: { plugin_auto_approve_enabled: false },
    });
    expect(parseAdminSiteSettings({ market: { max_plugin_tags: 1 } })).toEqual({
      market: { max_plugin_tags: 1 },
    });
    expect(parseAdminSiteSettings({ market: { plugin_auto_approve_enabled: "true" } })).toBeNull();
    expect(parseAdminSiteSettings({ site: { name: 1 } })).toBeNull();
    expect(parseAdminSiteSettings({ site: {}, auth: {}, market: {} })).toBeNull();
    expect(parseAdminSiteSettings({})).toBeNull();
    expect(parseAdminSiteSettings(null)).toBeNull();
  });

  it("maps admin email provider and GitHub App fields into auth display flags", () => {
    expect(parseAdminSiteSettings({ email: { provider: "disabled" } })).toEqual({
      auth: { email_service_enabled: false },
    });
    expect(parseAdminSiteSettings({ email: { provider: "smtp" } })).toEqual({
      auth: { email_service_enabled: true },
    });
    expect(parseAdminSiteSettings({ email: { provider: "cloudflare" } })).toEqual({
      auth: { email_service_enabled: true },
    });
    expect(
      parseAdminSiteSettings({
        auth: {
          email_service_enabled: false,
          github_app_enabled: false,
          github_app_configured: false,
          github_app_slug: "forged-slug",
          terms_revision: "forged-rev",
          oauth_providers: oauthProviders,
        },
        email: { provider: "smtp", smtp: { password: "secret-smtp" } },
        github_app: {
          enabled: true,
          configured: true,
          slug: "astrhub-market",
          app_id: "app-id-secret",
          client_secret_configured: true,
        },
      }),
    ).toEqual({
      auth: {
        email_service_enabled: true,
        github_app_enabled: true,
        github_app_configured: true,
        github_app_slug: "astrhub-market",
        terms_revision: "forged-rev",
      },
    });
    const projected = parseAdminSiteSettings({
      email: { provider: "cloudflare", cloudflare: { api_token: "secret-token" } },
      github_app: { enabled: false, app_id: "app-secret", private_key_configured: true },
    });
    expect(projected).toEqual({
      auth: { email_service_enabled: true, github_app_enabled: false },
    });
    expect(projected).not.toHaveProperty("email");
    expect(projected).not.toHaveProperty("github_app");
    expect(projected?.auth).not.toHaveProperty("oauth_providers");
    expect(projected?.auth).not.toHaveProperty("terms_revision");
    expect(JSON.stringify(projected)).not.toContain("secret");
  });

  it("applies partial admin display fields and rejects missing or wrong-typed values", () => {
    expect(parseAdminSiteSettings({ site: { name: "Only site" } })).toEqual({
      name: "Only site",
    });
    expect(parseAdminSiteSettings({ name: "Only root" })).toBeNull();
    expect(parseAdminSiteSettings({ name: "Only root", site: { name: "Only site" } })).toEqual({
      name: "Only site",
    });
    expect(parseAdminSiteSettings({ email: {}, github_app: { extra: true } })).toBeNull();
    expect(
      parseAdminSiteSettings({
        auth: { github_login_enabled: true },
        github_app: { enabled: false },
      }),
    ).toEqual({ auth: { github_login_enabled: true, github_app_enabled: false } });
    expect(parseAdminSiteSettings({ github_app: { configured: false, slug: "" } })).toEqual({
      auth: { github_app_configured: false, github_app_slug: "" },
    });
    expect(parseAdminSiteSettings({ email: { provider: "sendgrid" } })).toEqual({
      auth: { email_service_enabled: true },
    });
    expect(parseAdminSiteSettings({ email: { provider: true } })).toBeNull();
    expect(parseAdminSiteSettings({ email: { provider: "   " } })).toBeNull();
    expect(parseAdminSiteSettings({ email: { provider: " smtp " } })).toEqual({
      auth: { email_service_enabled: true },
    });
    expect(parseAdminSiteSettings({ email: [] })).toBeNull();
    expect(parseAdminSiteSettings({ github_app: { enabled: "true" } })).toBeNull();
    expect(parseAdminSiteSettings({ github_app: { configured: 1 } })).toBeNull();
    expect(parseAdminSiteSettings({ github_app: { slug: 123 } })).toBeNull();
    expect(
      parseAdminSiteSettings({ site: { name: "Admin" }, email: { provider: "invalid" } }),
    ).toEqual({ name: "Admin", auth: { email_service_enabled: true } });
  });

  it("drops unknown OAuth providers and keeps the rest of the site config", () => {
    expect(
      parseSiteConfig({
        name: "Market",
        auth: {
          github_login_enabled: true,
          oauth_providers: [
            oauthProviders[0],
            { ...oauthProviders[1], provider: "bitbucket" },
            { ...oauthProviders[2], label: 1 },
            oauthProviders[3],
          ],
        },
        market: { max_plugin_tags: 3 },
      }),
    ).toEqual({
      name: "Market",
      auth: {
        github_login_enabled: true,
        oauth_providers: [oauthProviders[0], oauthProviders[3]],
      },
      market: { max_plugin_tags: 3 },
    });
    expect(parseSiteConfig({ auth: { oauth_providers: [{ provider: "bitbucket" }] } })).toEqual({
      auth: { oauth_providers: [] },
    });
    expect(parseSiteConfig({ name: "Market", auth: { oauth_providers: "github" } })).toEqual({
      name: "Market",
    });
  });

  it("keeps valid chunks when another chunk is malformed", () => {
    expect(
      parseSiteConfig({
        name: "Market",
        storage_mode: "sqlite",
        auth: { github_login_enabled: "true" },
        market: { max_plugin_tags: "8" },
      }),
    ).toEqual({ name: "Market" });
    expect(
      parseSiteConfig({
        storage_mode: "local",
        auth: { login_agreement_enabled: true, login_agreement_text: 5 },
      }),
    ).toEqual({ storage_mode: "local" });
    expect(
      parseSiteConfig({
        auth: { oauth_providers: [{ ...oauthProviders[0], enabled: 1 }] },
      }),
    ).toEqual({ auth: { oauth_providers: [] } });
    expect(
      parseAdminSiteSettings({
        site: { name: "Admin" },
        auth: { github_login_enabled: "yes" },
        email: { provider: "sendgrid" },
        github_app: { enabled: "true" },
      }),
    ).toEqual({ name: "Admin", auth: { email_service_enabled: true } });
  });

  it("warns in development about ignored chunks instead of failing silently", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      vi.stubEnv("DEV", true);
      expect(parseSiteConfig({ name: "Market", market: { max_plugin_tags: "8" } })).toEqual({
        name: "Market",
      });
      expect(warn).toHaveBeenCalledTimes(1);
      expect(warn.mock.calls[0][0]).toBe("[site] 已忽略无法识别的 /v1/site market");
      expect(warn.mock.calls[0][1]).toEqual([
        expect.objectContaining({ path: ["max_plugin_tags"] }),
      ]);

      vi.stubEnv("DEV", false);
      expect(parseSiteConfig({ name: "Market", market: { max_plugin_tags: "8" } })).toEqual({
        name: "Market",
      });
      expect(warn).toHaveBeenCalledTimes(1);
    } finally {
      vi.unstubAllEnvs();
      warn.mockRestore();
    }
  });

  it("accepts only setup receipts where saved and activated are both true", () => {
    expect(parseSetupReceipt({ saved: true, activated: true, restart_required: false })).toEqual({
      saved: true,
      activated: true,
    });
    expect(parseSetupReceipt({ saved: true, activated: false })).toBeNull();
    expect(parseSetupReceipt({ activated: true })).toBeNull();
    expect(parseSetupReceipt({ saved: "true", activated: true })).toBeNull();
    expect(parseSetupReceipt(null)).toBeNull();
  });

  it("derives the normalized site config types from the schema patch types", () => {
    // 归一化配置把 schema 的站点字段全部补成必填，除此之外只多出这四个键。
    expectTypeOf<Pick<SiteConfig, keyof SiteFieldsPatch>>().toEqualTypeOf<
      Required<SiteFieldsPatch>
    >();
    expectTypeOf<Exclude<keyof SiteConfig, keyof SiteFieldsPatch>>().toEqualTypeOf<
      "setup_required" | "storage_mode" | "auth" | "market"
    >();
    expectTypeOf<SetupSavedConfig["site"]>().toEqualTypeOf<Required<SiteFieldsPatch>>();
  });
});
