import { ref } from "vue";
import { defineStore } from "pinia";
import type {
  SetupConfig,
  SetupSavedConfig,
  SetupStatus,
  SetupSubmitPayload,
  SiteConfig,
} from "@/types";
import { readCachedSiteConfig, writeCachedSiteConfig } from "@/utils/bootstrapCache";
import {
  parseAdminSiteSettings,
  parseSetupRequiredFlag,
  parseSetupStatus,
  parseSiteConfig,
  parseSetupReceipt,
  type SetupStatusPayload,
  type SiteConfigPatch,
} from "@/schemas/site";
import { API_BASE_URL, BASE_URL, apiErrorMessage } from "@/utils/apiConfig";

const DEFAULT_SITE_CONFIG: SiteConfig = Object.freeze({
  name: "Astrhub 插件市场",
  icon_url: "/logo.webp",
  web_url: BASE_URL,
  subtitle: "全新社区插件市场",
  description: "发现、评价和提交 AstrBot 插件。",
  contact_email: "",
  docs_url: "https://docs.astrbot.app/dev/star/plugin-new.html",
  auth: {
    github_login_enabled: false,
    gitlab_login_enabled: false,
    gitee_login_enabled: false,
    atomgit_login_enabled: false,
    gitea_login_enabled: false,
    github_app_enabled: false,
    github_app_configured: false,
    github_app_slug: "",
    oauth_providers: [],
    public_login_enabled: true,
    email_registration_enabled: false,
    email_verification_required: true,
    email_service_enabled: false,
    login_agreement_enabled: false,
    login_agreement_text: "",
    service_terms_enabled: false,
    service_terms_text: "",
    terms_revision: "",
  },
  market: {
    submissions_enabled: true,
    comments_enabled: true,
    likes_enabled: true,
    max_plugin_tags: 8,
  },
});

function normalizeSetupSiteFields(value: SiteConfigPatch = {}): SetupSavedConfig["site"] {
  return {
    name: (value.name ?? DEFAULT_SITE_CONFIG.name).trim() || DEFAULT_SITE_CONFIG.name,
    icon_url:
      (value.icon_url ?? DEFAULT_SITE_CONFIG.icon_url).trim() || DEFAULT_SITE_CONFIG.icon_url,
    web_url: (value.web_url ?? DEFAULT_SITE_CONFIG.web_url).trim() || DEFAULT_SITE_CONFIG.web_url,
    subtitle: (value.subtitle ?? DEFAULT_SITE_CONFIG.subtitle).trim(),
    description: (value.description ?? DEFAULT_SITE_CONFIG.description).trim(),
    contact_email: (value.contact_email ?? "").trim(),
    docs_url: (value.docs_url ?? DEFAULT_SITE_CONFIG.docs_url).trim(),
  };
}

function normalizeSiteConfig(value: SiteConfigPatch = {}): SiteConfig {
  return {
    ...normalizeSetupSiteFields(value),
    ...(value.storage_mode === "local" ? { storage_mode: "local" as const } : {}),
    auth: { ...DEFAULT_SITE_CONFIG.auth, ...value.auth },
    market: { ...DEFAULT_SITE_CONFIG.market, ...value.market },
  };
}

const OAUTH_LOGIN_FLAGS = [
  { provider: "github", field: "github_login_enabled" },
  { provider: "gitlab", field: "gitlab_login_enabled" },
  { provider: "gitee", field: "gitee_login_enabled" },
  { provider: "atomgit", field: "atomgit_login_enabled" },
  { provider: "gitea", field: "gitea_login_enabled" },
] as const;

function oauthLoginFlagsChanged(current: SiteConfig["auth"], next: SiteConfig["auth"]): boolean {
  return OAUTH_LOGIN_FLAGS.some(({ field }) => Boolean(current[field]) !== Boolean(next[field]));
}

function oauthProvidersMatchLoginFlags(
  providers: SiteConfig["auth"]["oauth_providers"],
  auth: SiteConfig["auth"],
): boolean {
  return OAUTH_LOGIN_FLAGS.every(({ provider, field }) => {
    const enabled = Boolean(auth[field]);
    const listed = providers?.find((item) => item.provider === provider);
    return listed ? listed.enabled === enabled : !enabled;
  });
}

const createDefaultSetupConfig = (): SetupConfig => ({
  site: {
    name: DEFAULT_SITE_CONFIG.name,
    icon_url: DEFAULT_SITE_CONFIG.icon_url,
    web_url: DEFAULT_SITE_CONFIG.web_url,
    subtitle: DEFAULT_SITE_CONFIG.subtitle,
    description: DEFAULT_SITE_CONFIG.description,
    contact_email: DEFAULT_SITE_CONFIG.contact_email,
    docs_url: DEFAULT_SITE_CONFIG.docs_url,
  },
  admin: {
    username: "admin",
    password: "",
  },
  auth: { ...DEFAULT_SITE_CONFIG.auth },
  github: {
    client_id: "",
    client_secret: "",
    callback_url: `${BASE_URL}/v1/auth/github/callback`,
    scope: "read:user user:email read:org",
    admin_org: "",
  },
  github_app: {
    enabled: false,
    app_id: "",
    slug: "",
    client_id: "",
    callback_url: `${BASE_URL}/v1/auth/github-app/callback`,
    configured: false,
    client_secret_configured: false,
    private_key_configured: false,
    webhook_secret_configured: false,
  },
  gitlab: {
    client_id: "",
    client_secret: "",
    client_secret_configured: false,
    callback_url: `${BASE_URL}/v1/auth/oauth/gitlab/callback`,
    scope: "read_user read_api",
  },
  gitee: {
    client_id: "",
    client_secret: "",
    client_secret_configured: false,
    callback_url: `${BASE_URL}/v1/auth/oauth/gitee/callback`,
    scope: "user_info projects",
  },
  atomgit: {
    client_id: "",
    client_secret: "",
    client_secret_configured: false,
    callback_url: `${BASE_URL}/v1/auth/oauth/atomgit/callback`,
    scope: "read_user read_repository",
    api_base_url: "https://api.atomgit.com",
  },
  gitea: {
    client_id: "",
    client_secret: "",
    client_secret_configured: false,
    callback_url: `${BASE_URL}/v1/auth/oauth/gitea/callback`,
    scope: "read:user read:repository read:organization",
  },
  market: {
    submissions_enabled: true,
    comments_enabled: true,
    likes_enabled: true,
    plugin_auto_approve_enabled: false,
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
    database: "",
    username: "",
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
});

const createDefaultSavedSetupConfig = (): SetupSavedConfig => ({
  site: normalizeSetupSiteFields(),
  admin: { username: "admin", password: "" },
  postgres: {
    host: "127.0.0.1",
    port: 5432,
    database: "",
    username: "",
    password: "",
    ssl: false,
  },
  redis: {
    host: "127.0.0.1",
    port: 6379,
    database: 0,
    password: "",
    ssl: false,
  },
});

export const useSiteStore = defineStore("site", () => {
  const setupStatus = ref<SetupStatus>({
    required: false,
    missing: [],
    database_configured: true,
    redis_configured: true,
    saved_setup: createDefaultSavedSetupConfig(),
    restart_required: false,
  });
  const siteConfig = ref<SiteConfig>(normalizeSiteConfig(readCachedSiteConfig() || {}));

  function applySiteConfig(value: SiteConfigPatch): SiteConfig {
    const config = normalizeSiteConfig(value);
    siteConfig.value = config;
    return config;
  }

  function applySetupRequiredFlag(required: boolean): void {
    setupStatus.value = {
      ...setupStatus.value,
      required,
      ...(required ? {} : { missing: [], saved_setup: createDefaultSavedSetupConfig() }),
    };
  }

  function buildSavedSetupConfig(payload: SetupStatusPayload): SetupSavedConfig {
    const defaults = createDefaultSavedSetupConfig();
    const saved = payload.saved_setup;
    const site = saved?.site ?? payload.site;
    return {
      site: normalizeSetupSiteFields(site ?? {}),
      admin: {
        username: saved?.admin?.username || defaults.admin.username,
        password: "",
      },
      postgres: {
        host: saved?.postgres?.host ?? defaults.postgres.host,
        port: saved?.postgres?.port ?? defaults.postgres.port,
        database: saved?.postgres?.database ?? defaults.postgres.database,
        username: saved?.postgres?.username ?? defaults.postgres.username,
        password: "",
        ssl: saved?.postgres?.ssl ?? defaults.postgres.ssl,
      },
      redis: {
        host: saved?.redis?.host ?? defaults.redis.host,
        port: saved?.redis?.port ?? defaults.redis.port,
        database: saved?.redis?.database ?? defaults.redis.database,
        password: "",
        ssl: saved?.redis?.ssl ?? defaults.redis.ssl,
      },
    };
  }

  async function loadSetupStatus(path = "/v1/setup/status"): Promise<SetupStatus> {
    const isPublicStatus = path === "/v1/setup/status";
    let response: Response;
    try {
      response = await fetch(`${API_BASE_URL}${path}`, {
        credentials: "include",
        cache: "no-store",
      });
    } catch {
      throw new Error("加载安装状态失败，请稍后重试");
    }
    if (!response.ok) {
      if (response.status === 404 && isPublicStatus) {
        setupStatus.value = {
          ...setupStatus.value,
          required: false,
          missing: [],
          saved_setup: createDefaultSavedSetupConfig(),
        };
        return setupStatus.value;
      }
      throw new Error("加载安装状态失败，请稍后重试");
    }
    const data = await response.json().catch(() => null);
    const parsed = parseSetupStatus(data);
    if (!parsed) throw new Error("加载安装状态失败，请稍后重试");
    const setupConfig = buildSavedSetupConfig(parsed);
    setupStatus.value = {
      required: parsed.required,
      missing: parsed.missing ?? [],
      storage_mode: parsed.storage_mode === "local" ? "local" : "postgres",
      ...(parsed.local_data_path ? { local_data_path: parsed.local_data_path } : {}),
      database_configured: parsed.database_configured ?? false,
      redis_configured: parsed.redis_configured ?? false,
      saved_setup: setupConfig,
      restart_required: parsed.restart_required ?? false,
    };
    return setupStatus.value;
  }

  function loadAdminSetupStatus(): Promise<SetupStatus> {
    return loadSetupStatus("/v1/admin/setup/status");
  }

  async function loadSiteConfig(): Promise<SiteConfig> {
    let data: unknown;
    try {
      const response = await fetch(`${API_BASE_URL}/v1/site`, { cache: "no-store" });
      if (!response.ok) return siteConfig.value;
      data = await response.json().catch(() => null);
    } catch {
      return siteConfig.value;
    }
    const setupRequired = parseSetupRequiredFlag(data);
    const configPatch = parseSiteConfig(data);
    let loaded = siteConfig.value;
    if (configPatch) {
      // 分块校验会丢弃无法识别的分块，应用前先与当前配置按分块合并，避免缺省分块回退为默认值。
      loaded = applySiteConfig({
        ...siteConfig.value,
        ...configPatch,
        auth: { ...siteConfig.value.auth, ...configPatch.auth },
        market: { ...siteConfig.value.market, ...configPatch.market },
      });
      writeCachedSiteConfig(loaded);
    }
    if (typeof setupRequired === "boolean") {
      applySetupRequiredFlag(setupRequired);
      return { ...loaded, setup_required: setupRequired };
    }
    return loaded;
  }

  function mergeSetupConfig(value: Partial<SetupConfig> = {}, siteOverride?: unknown): SetupConfig {
    const defaults = createDefaultSetupConfig();
    const savedSite = parseSiteConfig(value.site) ?? {};
    const overrideSite = parseSiteConfig(siteOverride) ?? {};
    return {
      site: normalizeSiteConfig({ ...savedSite, ...overrideSite }),
      admin: { ...defaults.admin, ...value.admin },
      auth: { ...defaults.auth, ...value.auth },
      github: { ...defaults.github, ...value.github },
      github_app: { ...defaults.github_app, ...value.github_app },
      gitlab: { ...defaults.gitlab!, ...value.gitlab },
      gitee: { ...defaults.gitee!, ...value.gitee },
      atomgit: { ...defaults.atomgit!, ...value.atomgit },
      gitea: { ...defaults.gitea!, ...value.gitea },
      market: { ...defaults.market, ...value.market } as SetupConfig["market"],
      email: {
        ...defaults.email,
        ...value.email,
        smtp: { ...defaults.email.smtp, ...value.email?.smtp },
        cloudflare: { ...defaults.email.cloudflare, ...value.email?.cloudflare },
      },
      postgres: { ...defaults.postgres, ...value.postgres },
      redis: { ...defaults.redis, ...value.redis },
    };
  }

  async function saveSetupConfig(
    payload: SetupConfig | SetupSubmitPayload,
  ): Promise<Record<string, unknown>> {
    const response = await fetch(`${API_BASE_URL}/v1/setup`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "保存失败");
    if (!parseSetupReceipt(data)) {
      throw new Error("安装结果无法确认，请刷新页面核对");
    }
    applySetupRequiredFlag(false);
    return data;
  }

  async function loadSystemSettings(): Promise<SetupConfig> {
    const response = await fetch(`${API_BASE_URL}/v1/admin/settings`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载设置失败");
    return mergeSetupConfig(data, data.site);
  }

  async function saveSystemSettings(
    payload: Partial<SetupConfig>,
  ): Promise<Record<string, unknown>> {
    const response = await fetch(`${API_BASE_URL}/v1/admin/settings`, {
      method: "PUT",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "保存设置失败"));
    const adminSiteSettings = parseAdminSiteSettings(data.settings);
    if (adminSiteSettings) {
      const currentAuth = siteConfig.value.auth;
      const nextAuth = { ...currentAuth, ...adminSiteSettings.auth };
      if (
        oauthLoginFlagsChanged(currentAuth, nextAuth) &&
        !oauthProvidersMatchLoginFlags(currentAuth.oauth_providers, nextAuth)
      ) {
        nextAuth.oauth_providers = [];
      }
      applySiteConfig({
        ...siteConfig.value,
        ...adminSiteSettings,
        auth: nextAuth,
        market: { ...siteConfig.value.market, ...adminSiteSettings.market },
      });
    }
    return data;
  }

  async function verifySystemGithubToken(index: number): Promise<SetupConfig["market"]> {
    const response = await fetch(`${API_BASE_URL}/v1/admin/settings/github-tokens/verify`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ index }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "验证 GitHub Token 失败"));
    return data as SetupConfig["market"];
  }

  async function sendTestEmail(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
    const response = await fetch(`${API_BASE_URL}/v1/admin/settings/email/test`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "测试邮件发送失败"));
    return data;
  }

  return {
    siteConfig,
    setupStatus,
    loadSiteConfig,
    loadSetupStatus,
    loadAdminSetupStatus,
    saveSetupConfig,
    loadSystemSettings,
    saveSystemSettings,
    verifySystemGithubToken,
    sendTestEmail,
  };
});
