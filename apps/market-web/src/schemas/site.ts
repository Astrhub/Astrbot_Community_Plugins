import { z } from "zod";
import type { SetupConfig, SiteConfig } from "@/types";
import { BASE_URL } from "@/utils/apiConfig";

const siteFieldsSchema = z.object({
  name: z.string().optional(),
  icon_url: z.string().optional(),
  web_url: z.string().optional(),
  subtitle: z.string().optional(),
  description: z.string().optional(),
  contact_email: z.string().optional(),
  docs_url: z.string().optional(),
});

/** 站点基础字段，`/v1/site` 与安装状态里全部可缺省。 */
export type SiteFieldsPatch = z.output<typeof siteFieldsSchema>;

const authSettingsSchema = z.object({
  github_login_enabled: z.boolean().optional(),
  gitlab_login_enabled: z.boolean().optional(),
  gitee_login_enabled: z.boolean().optional(),
  atomgit_login_enabled: z.boolean().optional(),
  gitea_login_enabled: z.boolean().optional(),
  public_login_enabled: z.boolean().optional(),
  email_registration_enabled: z.boolean().optional(),
  email_verification_required: z.boolean().optional(),
  login_agreement_enabled: z.boolean().optional(),
  login_agreement_text: z.string().optional(),
  service_terms_enabled: z.boolean().optional(),
  service_terms_text: z.string().optional(),
});

export const oauthProviderKeySchema = z.enum(["github", "gitlab", "gitee", "atomgit", "gitea"]);

/** 受支持的 Git OAuth 平台标识。 */
export type OAuthProviderKey = z.output<typeof oauthProviderKeySchema>;

const oauthProviderSchema = z.object({
  provider: oauthProviderKeySchema,
  label: z.string(),
  host: z.string(),
  instance_url: z.string(),
  enabled: z.boolean(),
  configured: z.boolean(),
  login_path: z.string(),
});

/** 公开站点配置返回的 OAuth 平台元信息。 */
export type PublicOAuthProviderInfo = z.output<typeof oauthProviderSchema>;

// 后端新增登录平台时，无法识别的条目会被丢弃，其余站点配置照常生效。
const oauthProvidersSchema = z.array(z.unknown()).transform((items) =>
  items.flatMap((item) => {
    const parsed = oauthProviderSchema.safeParse(item);
    if (parsed.success) return [parsed.data];
    warnIgnoredParse("/v1/site auth.oauth_providers 条目", parsed.error);
    return [];
  }),
);

const publicAuthSchema = authSettingsSchema.extend({
  github_app_enabled: z.boolean().optional(),
  github_app_configured: z.boolean().optional(),
  github_app_slug: z.string().optional(),
  oauth_providers: oauthProvidersSchema.optional(),
  email_service_enabled: z.boolean().optional(),
  terms_revision: z.string().optional(),
});

/** 公开站点配置的 `auth` 区块，字段全部可缺省。 */
export type AuthConfigPatch = z.output<typeof publicAuthSchema>;

export const reviewModeSchema = z.enum(["off", "manual", "external"]);
export type ReviewMode = z.output<typeof reviewModeSchema>;

const publicMarketSchema = z.object({
  submissions_enabled: z.boolean().optional(),
  comments_enabled: z.boolean().optional(),
  likes_enabled: z.boolean().optional(),
  max_plugin_tags: z.number().int().min(1).max(50).optional(),
  review_mode: reviewModeSchema.optional(),
  review_auto_approve_enabled: z.boolean().optional(),
  // 旧后端兼容字段；新界面不再把它作为独立开关展示。
  plugin_auto_approve_enabled: z.boolean().optional(),
});

/** 公开站点配置的 `market` 区块，字段全部可缺省。 */
export type MarketConfigPatch = z.output<typeof publicMarketSchema>;

export const DEFAULT_MAX_PLUGIN_TAGS = 8;

/** 标签数量上限的生效值，`/v1/site` 没有返回该字段时取默认值 8。 */
export function resolveMaxPluginTags(market: MarketConfigPatch | undefined): number {
  return market?.max_plugin_tags ?? DEFAULT_MAX_PLUGIN_TAGS;
}

const storageModeSchema = z.enum(["local", "postgres"]);

const publicSiteSchema = siteFieldsSchema.extend({
  storage_mode: storageModeSchema.optional(),
  auth: publicAuthSchema.optional(),
  market: publicMarketSchema.optional(),
});

export type SiteConfigPatch = z.output<typeof publicSiteSchema>;

export const DEFAULT_SITE_CONFIG: SiteConfig = Object.freeze({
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
    review_mode: "manual" as const,
    review_auto_approve_enabled: false,
  },
});

export const createDefaultSetupConfig = (): SetupConfig => ({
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
    review_mode: "manual",
    review_auto_approve_enabled: false,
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

const adminEmailSettingsSchema = z.object({
  provider: z.string().trim().min(1).optional(),
});

// 管理端设置投影到公开配置时，`auth` 只比可提交字段多透传条款摘要。
const adminAuthProjectionSchema = authSettingsSchema.extend({
  terms_revision: z.string().optional(),
});

const adminGithubAppSettingsSchema = z.object({
  enabled: z.boolean().optional(),
  configured: z.boolean().optional(),
  slug: z.string().optional(),
});

const savedPostgresSchema = z.object({
  host: z.string().optional(),
  port: z.number().int().min(1).max(65535).optional(),
  database: z.string().optional(),
  username: z.string().optional(),
  ssl: z.boolean().optional(),
});

const savedRedisSchema = z.object({
  host: z.string().optional(),
  port: z.number().int().min(1).max(65535).optional(),
  database: z.number().int().min(0).optional(),
  ssl: z.boolean().optional(),
});

const savedAdminSchema = z.object({
  username: z.string().optional(),
});

const savedSetupSchema = z.object({
  site: siteFieldsSchema.optional(),
  postgres: savedPostgresSchema.optional(),
  redis: savedRedisSchema.optional(),
  admin: savedAdminSchema.optional(),
});

type SavedSetupConfig = z.infer<typeof savedSetupSchema>;

const setupStatusSchema = z.object({
  required: z.boolean(),
  missing: z.array(z.string()).optional(),
  storage_mode: storageModeSchema.optional(),
  local_data_path: z.string().optional(),
  database_configured: z.boolean().optional(),
  redis_configured: z.boolean().optional(),
  site: z.unknown().optional(),
  saved_setup: z.record(z.string(), z.unknown()).optional(),
  restart_required: z.boolean().optional(),
});

// /v1/setup 的回执只有 saved 和 activated 都为 true 才表示安装已完成。
const setupReceiptSchema = z.object({
  saved: z.literal(true),
  activated: z.literal(true),
});

export interface SetupStatusPayload {
  required: boolean;
  missing?: string[];
  storage_mode?: "local" | "postgres";
  local_data_path?: string;
  database_configured?: boolean;
  redis_configured?: boolean;
  site?: SiteFieldsPatch;
  saved_setup?: SavedSetupConfig;
  restart_required?: boolean;
}

function hasDefinedFields(value: object): boolean {
  return Object.values(value).some((item) => item !== undefined);
}

function asRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as Record<string, unknown>;
}

// 开发环境下把被忽略的校验失败打到控制台，避免后端字段变化被静默吞掉。
function warnIgnoredParse(context: string, error: z.ZodError): void {
  if (!import.meta.env.DEV) return;
  console.warn(`[site] 已忽略无法识别的 ${context}`, error.issues);
}

function parseWith<T>(schema: z.ZodType<T>, value: unknown, context: string): T | undefined {
  if (value === undefined) return undefined;
  const parsed = schema.safeParse(value);
  if (parsed.success) return parsed.data;
  warnIgnoredParse(context, parsed.error);
  return undefined;
}

function parseSavedSetup(raw: Record<string, unknown>): SavedSetupConfig {
  const saved: SavedSetupConfig = {};
  const site = parseWith(siteFieldsSchema, raw.site, "saved_setup.site");
  if (site && hasDefinedFields(site)) saved.site = site;
  const postgres = parseWith(savedPostgresSchema, raw.postgres, "saved_setup.postgres");
  if (postgres && hasDefinedFields(postgres)) saved.postgres = postgres;
  const redis = parseWith(savedRedisSchema, raw.redis, "saved_setup.redis");
  if (redis && hasDefinedFields(redis)) saved.redis = redis;
  const admin = parseWith(savedAdminSchema, raw.admin, "saved_setup.admin");
  if (admin?.username) saved.admin = { username: admin.username };
  return saved;
}

export function parseSiteConfig(raw: unknown): SiteConfigPatch | null {
  const record = asRecord(raw);
  if (!record) return null;
  const patch: SiteConfigPatch = {};
  const site = parseWith(siteFieldsSchema, record, "/v1/site 站点字段");
  if (site && hasDefinedFields(site)) Object.assign(patch, site);
  const storageMode = parseWith(storageModeSchema, record.storage_mode, "/v1/site storage_mode");
  if (storageMode !== undefined) patch.storage_mode = storageMode;
  const auth = parseWith(publicAuthSchema, record.auth, "/v1/site auth");
  if (auth && hasDefinedFields(auth)) patch.auth = auth;
  const market = parseWith(publicMarketSchema, record.market, "/v1/site market");
  if (market && hasDefinedFields(market)) patch.market = market;
  return hasDefinedFields(patch) ? patch : null;
}

export function parseAdminSiteSettings(raw: unknown): SiteConfigPatch | null {
  const record = asRecord(raw);
  if (!record) return null;
  const patch: SiteConfigPatch = {};
  const site = parseWith(siteFieldsSchema, record.site, "admin settings site");
  if (site && hasDefinedFields(site)) Object.assign(patch, site);
  const auth: NonNullable<SiteConfigPatch["auth"]> = {};
  const authSettings = parseWith(adminAuthProjectionSchema, record.auth, "admin settings auth");
  if (authSettings) Object.assign(auth, authSettings);
  const email = parseWith(adminEmailSettingsSchema, record.email, "admin settings email");
  if (email?.provider !== undefined) {
    auth.email_service_enabled = email.provider !== "disabled";
  }
  const githubApp = parseWith(
    adminGithubAppSettingsSchema,
    record.github_app,
    "admin settings github_app",
  );
  if (githubApp?.enabled !== undefined) {
    auth.github_app_enabled = githubApp.enabled;
  }
  if (githubApp?.configured !== undefined) {
    auth.github_app_configured = githubApp.configured;
  }
  if (githubApp?.slug !== undefined) {
    auth.github_app_slug = githubApp.slug;
  }
  if (hasDefinedFields(auth)) {
    patch.auth = auth;
  }
  const market = parseWith(publicMarketSchema, record.market, "admin settings market");
  if (market && hasDefinedFields(market)) {
    patch.market = market;
  }
  return hasDefinedFields(patch) ? patch : null;
}

export function parseSetupRequiredFlag(raw: unknown): boolean | undefined {
  const record = asRecord(raw);
  if (!record) return undefined;
  const parsed = z.boolean().safeParse(record.setup_required);
  if (parsed.success) return parsed.data;
  if (record.setup_required !== undefined) warnIgnoredParse("setup_required", parsed.error);
  return undefined;
}

export function parseSetupStatus(raw: unknown): SetupStatusPayload | null {
  const parsed = setupStatusSchema.safeParse(raw);
  if (!parsed.success) {
    warnIgnoredParse("/v1/setup/status", parsed.error);
    return null;
  }
  const { site: rawSite, saved_setup: rawSavedSetup, ...rest } = parsed.data;
  const payload: SetupStatusPayload = { ...rest };
  if (rawSite !== undefined) {
    const site = parseWith(siteFieldsSchema, rawSite, "/v1/setup/status site");
    if (site && hasDefinedFields(site)) payload.site = site;
  }
  if (rawSavedSetup !== undefined) {
    payload.saved_setup = parseSavedSetup(rawSavedSetup);
  }
  return payload;
}

export function parseSetupReceipt(raw: unknown): z.infer<typeof setupReceiptSchema> | null {
  const parsed = setupReceiptSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

// 管理端设置响应的 `auth` 区块，只读的密钥状态与条款摘要不会被提交。
const adminAuthSettingsSchema = authSettingsSchema.extend({
  oauth_credential_key_configured: z.boolean().optional(),
  terms_revision: z.string().optional(),
});

/** `authSettingsSchema` 的键名，提交系统设置时 `auth` 只保留这些字段。 */
export const AUTH_SETTINGS_KEYS: readonly (keyof z.output<typeof authSettingsSchema>)[] =
  Object.freeze(authSettingsSchema.keyof().options);

const adminTokenStatusSchema = z.object({
  token: z.string(),
  disabled: z.boolean(),
  status: z.string(),
  error_code: z.number().int().nullable().optional(),
  error_message: z.string().optional(),
  retry_after_seconds: z.number().int().optional(),
  reset_at: z.string().optional(),
  checked_at: z.string().optional(),
});

// 管理端 `market` 区块，带脱敏后的 GitHub Token 池状态。
const adminMarketSettingsSchema = publicMarketSchema.extend({
  api_token: z.string().optional(),
  api_token_status: z.string().optional(),
  api_token_configured: z.boolean().optional(),
  api_token_previews: z.array(z.string()).optional(),
  api_token_statuses: z.array(adminTokenStatusSchema).optional(),
  metadata_sync_enabled: z.boolean().optional(),
  metadata_sync_interval_seconds: z.number().int().optional(),
});

const adminOAuthProviderSettingsSchema = z.object({
  client_id: z.string().optional(),
  client_secret: z.string().optional(),
  client_secret_configured: z.boolean().optional(),
  callback_url: z.string().optional(),
  scope: z.string().optional(),
});

// `Settings.vue` 仍从 `github` 区块读取 Token 与元数据同步的历史字段，解析时继续保留。
const adminGithubSettingsSchema = adminOAuthProviderSettingsSchema.extend({
  admin_org: z.string().optional(),
  api_token: z.string().optional(),
  api_token_configured: z.boolean().optional(),
  metadata_sync_enabled: z.boolean().optional(),
  metadata_sync_interval_seconds: z.number().int().optional(),
});

const adminAtomgitSettingsSchema = adminOAuthProviderSettingsSchema.extend({
  api_base_url: z.string().optional(),
});

const adminGithubAppConfigSchema = z.object({
  enabled: z.boolean().optional(),
  app_id: z.string().optional(),
  slug: z.string().optional(),
  client_id: z.string().optional(),
  callback_url: z.string().optional(),
  configured: z.boolean().optional(),
  client_secret_configured: z.boolean().optional(),
  private_key_configured: z.boolean().optional(),
  webhook_secret_configured: z.boolean().optional(),
});

const adminSmtpSettingsSchema = z.object({
  host: z.string().optional(),
  port: z.number().int().optional(),
  username: z.string().optional(),
  password: z.string().optional(),
  password_configured: z.boolean().optional(),
  from_address: z.string().optional(),
  from_name: z.string().optional(),
  ssl: z.boolean().optional(),
  encryption: z.string().optional(),
  auth_method: z.string().optional(),
  validate_certs: z.boolean().optional(),
});

const adminCloudflareEmailSettingsSchema = z.object({
  account_id: z.string().optional(),
  api_token: z.string().optional(),
  api_token_configured: z.boolean().optional(),
  api_token_previews: z.array(z.string()).optional(),
  from_address: z.string().optional(),
  from_name: z.string().optional(),
});

const adminEmailBlockSchema = adminEmailSettingsSchema.extend({
  daily_limit: z.number().int().optional(),
  verification_daily_limit_per_user: z.number().int().optional(),
});

const saveSystemSettingsReceiptSchema = z.object({
  saved: z.literal(true),
  restart_required: z.boolean().optional(),
  settings: z.record(z.string(), z.unknown()).optional(),
});

const sendTestEmailReceiptSchema = z.object({ sent: z.literal(true) });

// 管理端 `market` 区块按缺省值补齐；`api_token_remove_indexes` 是前端专属字段，缺省值固定为空数组。
function parseAdminMarketBlock(raw: unknown, context: string): SetupConfig["market"] | undefined {
  const parsed = parseWith(adminMarketSettingsSchema, raw, context);
  if (!parsed) return undefined;
  return { ...createDefaultSetupConfig().market, ...parsed };
}

/** `PUT /v1/admin/settings` 的回执。 */
export type SaveSystemSettingsReceipt = z.output<typeof saveSystemSettingsReceiptSchema>;

/** `POST /v1/admin/settings/email/test` 的回执。 */
export type SendTestEmailReceipt = z.output<typeof sendTestEmailReceiptSchema>;

// 管理端设置按分块校验，非法或缺失的分块保留缺省值，不影响其他分块。
export function parseAdminSettingsResponse(raw: unknown): SetupConfig | null {
  const record = asRecord(raw);
  if (!record) return null;
  const defaults = createDefaultSetupConfig();
  const emailRecord = asRecord(record.email);
  return {
    ...defaults,
    site: {
      ...defaults.site,
      ...parseWith(siteFieldsSchema, record.site, "admin settings site"),
    },
    auth: {
      ...defaults.auth,
      ...parseWith(adminAuthSettingsSchema, record.auth, "admin settings auth"),
    },
    github: {
      ...defaults.github,
      ...parseWith(adminGithubSettingsSchema, record.github, "admin settings github"),
    },
    github_app: {
      ...defaults.github_app,
      ...parseWith(adminGithubAppConfigSchema, record.github_app, "admin settings github_app"),
    },
    gitlab: {
      ...defaults.gitlab!,
      ...parseWith(adminOAuthProviderSettingsSchema, record.gitlab, "admin settings gitlab"),
    },
    gitee: {
      ...defaults.gitee!,
      ...parseWith(adminOAuthProviderSettingsSchema, record.gitee, "admin settings gitee"),
    },
    atomgit: {
      ...defaults.atomgit!,
      ...parseWith(adminAtomgitSettingsSchema, record.atomgit, "admin settings atomgit"),
    },
    gitea: {
      ...defaults.gitea!,
      ...parseWith(adminOAuthProviderSettingsSchema, record.gitea, "admin settings gitea"),
    },
    market: parseAdminMarketBlock(record.market, "admin settings market") ?? defaults.market,
    email: {
      ...defaults.email,
      ...parseWith(adminEmailBlockSchema, record.email, "admin settings email"),
      smtp: {
        ...defaults.email.smtp,
        ...parseWith(adminSmtpSettingsSchema, emailRecord?.smtp, "admin settings email.smtp"),
      },
      cloudflare: {
        ...defaults.email.cloudflare,
        ...parseWith(
          adminCloudflareEmailSettingsSchema,
          emailRecord?.cloudflare,
          "admin settings email.cloudflare",
        ),
      },
    },
  };
}

export function parseSaveSystemSettingsResponse(raw: unknown): SaveSystemSettingsReceipt | null {
  const parsed = saveSystemSettingsReceiptSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}

// `POST /v1/admin/settings/github-tokens/verify` 直接返回脱敏后的 `market` 区块。
export function parseVerifyGithubTokenResponse(raw: unknown): SetupConfig["market"] | null {
  const record = asRecord(raw);
  if (!record) return null;
  return parseAdminMarketBlock(record, "github-tokens/verify market") ?? null;
}

export function parseSendTestEmailResponse(raw: unknown): SendTestEmailReceipt | null {
  const parsed = sendTestEmailReceiptSchema.safeParse(raw);
  return parsed.success ? parsed.data : null;
}
