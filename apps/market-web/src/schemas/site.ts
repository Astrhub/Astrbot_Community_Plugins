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

const oauthProviderSchema = z.object({
  provider: z.enum(["github", "gitlab", "gitee", "atomgit", "gitea"]),
  label: z.string(),
  host: z.string(),
  instance_url: z.string(),
  enabled: z.boolean(),
  configured: z.boolean(),
  login_path: z.string(),
});

const publicAuthSchema = authSettingsSchema.extend({
  github_app_enabled: z.boolean().optional(),
  github_app_configured: z.boolean().optional(),
  github_app_slug: z.string().optional(),
  oauth_providers: z.array(oauthProviderSchema).optional(),
  email_service_enabled: z.boolean().optional(),
  terms_revision: z.string().optional(),
});

const publicMarketSchema = z.object({
  submissions_enabled: z.boolean().optional(),
  comments_enabled: z.boolean().optional(),
  likes_enabled: z.boolean().optional(),
  max_plugin_tags: z.number().int().min(0).optional(),
  plugin_auto_approve_enabled: z.boolean().optional(),
});

const publicSiteSchema = siteFieldsSchema.extend({
  storage_mode: z.enum(["local", "postgres"]).optional(),
  auth: publicAuthSchema.optional(),
  market: publicMarketSchema.optional(),
});

export type SiteConfigPatch = z.infer<typeof publicSiteSchema>;

const adminEmailSettingsSchema = z.object({
  provider: z.enum(["disabled", "smtp", "cloudflare"]).optional(),
});

const adminGithubAppSettingsSchema = z.object({
  enabled: z.boolean().optional(),
  configured: z.boolean().optional(),
  slug: z.string().optional(),
});

const adminSiteSettingsSchema = z.object({
  site: siteFieldsSchema.optional(),
  auth: authSettingsSchema.optional(),
  market: publicMarketSchema.optional(),
  email: adminEmailSettingsSchema.optional(),
  github_app: adminGithubAppSettingsSchema.optional(),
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
  storage_mode: z.enum(["local", "postgres"]).optional(),
  local_data_path: z.string().optional(),
  database_configured: z.boolean().optional(),
  redis_configured: z.boolean().optional(),
  site: z.unknown().optional(),
  saved_setup: z
    .record(z.string(), z.unknown())
    .refine((value) => !Array.isArray(value))
    .optional(),
  restart_required: z.boolean().optional(),
});

export interface SetupStatusPayload {
  required: boolean;
  missing?: string[];
  storage_mode?: "local" | "postgres";
  local_data_path?: string;
  database_configured?: boolean;
  redis_configured?: boolean;
  site?: z.infer<typeof siteFieldsSchema>;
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

function parseWith<T>(schema: z.ZodType<T>, value: unknown): T | undefined {
  if (value === undefined) return undefined;
  const parsed = schema.safeParse(value);
  return parsed.success ? parsed.data : undefined;
}

function parseSavedSetup(raw: Record<string, unknown>): SavedSetupConfig {
  const saved: SavedSetupConfig = {};
  const site = parseWith(siteFieldsSchema, raw.site);
  if (site && hasDefinedFields(site)) saved.site = site;
  const postgres = parseWith(savedPostgresSchema, raw.postgres);
  if (postgres && hasDefinedFields(postgres)) saved.postgres = postgres;
  const redis = parseWith(savedRedisSchema, raw.redis);
  if (redis && hasDefinedFields(redis)) saved.redis = redis;
  const admin = parseWith(savedAdminSchema, raw.admin);
  if (admin?.username) saved.admin = { username: admin.username };
  return saved;
}

export function parseSiteConfig(raw: unknown): SiteConfigPatch | null {
  const parsed = publicSiteSchema.safeParse(raw);
  if (!parsed.success) return null;
  const { auth, market, ...site } = parsed.data;
  const patch: SiteConfigPatch = site;
  if (auth && hasDefinedFields(auth)) patch.auth = auth;
  if (market && hasDefinedFields(market)) patch.market = market;
  return hasDefinedFields(patch) ? patch : null;
}

export function parseAdminSiteSettings(raw: unknown): SiteConfigPatch | null {
  const parsed = adminSiteSettingsSchema.safeParse(raw);
  if (!parsed.success) return null;
  const patch: SiteConfigPatch = {};
  if (parsed.data.site && hasDefinedFields(parsed.data.site)) {
    Object.assign(patch, parsed.data.site);
  }
  const auth: NonNullable<SiteConfigPatch["auth"]> = {};
  if (parsed.data.auth) {
    Object.assign(auth, parsed.data.auth);
  }
  const emailProvider = parsed.data.email?.provider;
  if (emailProvider !== undefined) {
    auth.email_service_enabled = emailProvider !== "disabled";
  }
  const githubApp = parsed.data.github_app;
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
  if (parsed.data.market && hasDefinedFields(parsed.data.market)) {
    patch.market = parsed.data.market;
  }
  return hasDefinedFields(patch) ? patch : null;
}

export function parseSetupRequiredFlag(raw: unknown): boolean | undefined {
  const record = asRecord(raw);
  if (!record) return undefined;
  const parsed = z.boolean().safeParse(record.setup_required);
  return parsed.success ? parsed.data : undefined;
}

export function parseSetupStatus(raw: unknown): SetupStatusPayload | null {
  const parsed = setupStatusSchema.safeParse(raw);
  if (!parsed.success) return null;
  const { site: rawSite, saved_setup: rawSavedSetup, ...rest } = parsed.data;
  const payload: SetupStatusPayload = { ...rest };
  if (rawSite !== undefined) {
    const site = parseWith(siteFieldsSchema, rawSite);
    if (site && hasDefinedFields(site)) payload.site = site;
  }
  if (rawSavedSetup !== undefined) {
    payload.saved_setup = parseSavedSetup(rawSavedSetup);
  }
  return payload;
}
