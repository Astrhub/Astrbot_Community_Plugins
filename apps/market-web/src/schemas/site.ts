import { z } from "zod";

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

const publicMarketSchema = z.object({
  submissions_enabled: z.boolean().optional(),
  comments_enabled: z.boolean().optional(),
  likes_enabled: z.boolean().optional(),
  max_plugin_tags: z.number().int().min(1).max(50).optional(),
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

const adminEmailSettingsSchema = z.object({
  provider: z.string().trim().min(1).optional(),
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
  const authSettings = parseWith(authSettingsSchema, record.auth, "admin settings auth");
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
