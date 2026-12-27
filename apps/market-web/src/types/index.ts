/**
 * 领域模型类型定义。
 *
 * 这些接口描述市场 API 返回的核心实体形状，供 Pinia store 与组件共享。
 * 字段以后端 `/v1/*` 端点实际返回为准；可选字段按需标注。
 * 有运行时校验的 API 类型由 `@/schemas` 中的 Zod schema 推导，这里只做透传。
 */
import type { AccountTier, OAuthIdentity, User, UserRole, UserSession } from "@/schemas/user";
import type {
  AuthConfigPatch,
  MarketConfigPatch,
  OAuthProviderKey,
  PublicOAuthProviderInfo,
  SiteConfigPatch,
  SiteFieldsPatch,
} from "@/schemas/site";

import type { PluginReadmeResponse } from "@/schemas/pluginDetail";
import type { PluginGrantScope } from "@/schemas/pluginGrant";

export type { AdminUser } from "@/schemas/adminUser";
export type { ApiKey, CreatedApiKey } from "@/schemas/apiKey";
export type { GithubPluginRepository, PluginRepositoriesResponse } from "@/schemas/gitRepository";
export type { Submission } from "@/schemas/plugin";
export type {
  GithubAppAccountType,
  GithubAppInstallation,
  GithubAppInstallationRepo,
  GithubAppInstallationsResponse,
  GithubAppInstallationStatus,
} from "@/schemas/githubApp";
export type {
  DelegatedGrantRepositoriesResponse,
  PluginGrantPluginSummary,
  PluginGrantScope,
  PluginGrantStatus,
  PluginManagementGrant,
  PluginManagementGrantsResponse,
} from "@/schemas/pluginGrant";

export type {
  Announcement,
  AnnouncementImageUpload,
  AppNotification,
  AuthorOAuthProfile,
  CommentImageUpload,
} from "@/schemas/community";
export type {
  Comment,
  PluginChangelogDocument,
  PluginDetail,
  PluginReadmeResponse,
  PluginReleaseEntry,
  PluginVersionCdnArtifact,
  PluginVersionCurrentSummary,
  PluginVersionItem,
  PluginVersionsResponse,
} from "@/schemas/pluginDetail";
export type { AccountTier, OAuthIdentity, User, UserRole, UserSession };
export type { OAuthProviderKey, PublicOAuthProviderInfo };

/** 插件分类（市场约定值，未匹配时归一化为 `other`）。 */
export type PluginCategory =
  | "utility"
  | "ai_context"
  | "entertainment"
  | "game"
  | "media"
  | "productivity"
  | "integration"
  | "platform_adapter"
  | "provider_adapter"
  | "other";

/** 插件排序键。 */
export type PluginSortBy =
  | "default"
  | "stars"
  | "likes"
  | "comments"
  | "updated"
  | "listed"
  | "random";

export type SortDirection = "asc" | "desc";

export type ThemeMode = "system" | "light" | "dark";

/** 第三方 OAuth 平台系统设置项。 */
export interface OAuthProviderConfig {
  client_id: string;
  client_secret: string;
  client_secret_configured?: boolean;
  callback_url: string;
  scope: string;
  api_base_url?: string;
}

/** 插件状态。 */
export type PluginStatus = "pending" | "listed" | "unlisted";

/** 当前用户对插件的管理身份。 */
export type PluginManagementRole = "admin" | "owner" | "collaborator" | "none";

/** metadata.yaml 同步后的贡献者联系方式。 */
export interface PluginContributorContact {
  email?: string;
  homepage?: string;
}

/** metadata.yaml 同步后的贡献者条目。 */
export interface PluginContributor {
  name: string;
  contact?: PluginContributorContact;
}

/** metadata.yaml 同步后的赞助链接。 */
export interface PluginFundingLinks {
  github?: string;
  afdian?: string;
  open_collective?: string;
  buy_me_a_coffee?: string;
  patreon?: string;
  ko_fi?: string;
  custom?: string[];
}

/** metadata.yaml 同步后的项目与赞助链接。 */
export interface PluginLinks {
  homepage?: string;
  issues?: string;
  documentation?: string;
  community?: string;
  funding?: PluginFundingLinks;
}

/** 从 API 原始响应归一化后的插件条目。 */
export interface Plugin {
  id: number | string;
  name: string;
  display_name: string;
  version: string;
  logo: string;
  desc?: string;
  short_desc?: string;
  author?: string;
  repo?: string;
  hosting_mode?: "git" | "zip";
  repo_provider?: string;
  repo_external_id?: string;
  normalized_repo?: string;
  social_link?: string;
  contributors?: PluginContributor[];
  links?: PluginLinks;
  tags: string[];
  category: PluginCategory;
  stars: number;
  likes: number;
  comments_count: number;
  download_count?: number;
  list_index: number;
  owner_user_id?: number | string | null;
  owner_username?: string;
  owner_github_login?: string;
  can_manage?: boolean;
  management_role?: PluginManagementRole;
  delegated_grant_id?: string;
  delegated_scope?: PluginGrantScope;
  delegated_owner_user_id?: string;
  delegated_owner_username?: string;
  delegated_owner_display_name?: string;
  canonical_path?: string;
  status?: PluginStatus;
  submission_id?: number | string;
  download_url?: string;
  cdn_enabled?: boolean;
  cdn_state?: string;
  last_error_code?: string;
  cdn_generation?: number;
  cdn_whitelist?: boolean;
  readme_url?: string;
  changelog_url?: string;
  repo_version?: string;
  published_version?: string;
  astrbot_version?: string;
  support_platforms?: string[];
  updated_at?: string;
  version_updated_at?: string;
  listed_at?: string;
  created_at?: string;
  metadata?: Record<string, unknown>;
  [key: string]: unknown;
}

/** `/v1/plugins` 返回的原始插件对象（字段可缺失，由归一化补全）。 */
export type RawPlugin = Partial<Plugin> & Record<string, unknown>;

export interface PluginReadmeContext {
  owner: string;
  repo: string;
  branch: string;
  path: string;
}

export type PluginReadmeDocument = PluginReadmeResponse & { context: PluginReadmeContext };

export type PluginDetailTab = "readme" | "changelog" | "versions" | "comments";

/** 管理员设置中的 GitHub App 非敏感配置与环境密钥状态。 */
export interface GithubAppConfig {
  enabled: boolean;
  app_id: string;
  slug: string;
  client_id: string;
  callback_url: string;
  configured: boolean;
  client_secret_configured: boolean;
  private_key_configured: boolean;
  webhook_secret_configured: boolean;
}

/** GitHub 仓库预取出的提交表单候选数据。 */
export interface PluginSubmissionMetadataPreview {
  repo: string;
  name?: string;
  display_name?: string;
  desc?: string;
  short_desc?: string;
  author?: string;
  social_link?: string;
  category?: PluginCategory | "";
  tags?: string[];
}

/** 认证配置中由前端默认值补全的字段。 */
type DefaultedAuthFields =
  | "github_login_enabled"
  | "public_login_enabled"
  | "email_registration_enabled"
  | "email_verification_required"
  | "login_agreement_enabled"
  | "login_agreement_text"
  | "service_terms_enabled"
  | "service_terms_text"
  | "terms_revision";

/** 站点认证配置（`/v1/site` 的 `auth` 经默认值补全）。 */
export type AuthConfig = Required<Pick<AuthConfigPatch, DefaultedAuthFields>> &
  AuthConfigPatch & {
    oauth_credential_key_configured?: boolean;
  };

/** 市场行为配置（`/v1/site` 的 `market` 经默认值补全）。 */
export type MarketConfig = Required<
  Pick<
    MarketConfigPatch,
    | "submissions_enabled"
    | "comments_enabled"
    | "likes_enabled"
    | "max_plugin_tags"
    | "review_mode"
    | "review_auto_approve_enabled"
  >
> &
  MarketConfigPatch;

/** 公开站点配置（`/v1/site`），站点字段经默认值补全。 */
export type SiteConfig = Required<SiteFieldsPatch> & {
  setup_required?: boolean;
  storage_mode?: SiteConfigPatch["storage_mode"];
  auth: AuthConfig;
  market: MarketConfig;
};

/** 初始化提交载体（本地模式可省略数据库与 Redis）。 */
export interface SetupSubmitPayload {
  site: Partial<SiteConfig>;
  admin: { username: string; password: string };
  postgres?: Partial<DbHostConfig>;
  redis?: Partial<DbHostConfig>;
  github_app?: Partial<GithubAppConfig>;
}

/** 初始化向导配置。 */
export interface SetupConfig {
  site: Partial<SiteConfig>;
  admin: { username: string; password: string };
  auth: AuthConfig;
  github: {
    client_id: string;
    client_secret: string;
    client_secret_configured?: boolean;
    callback_url: string;
    scope: string;
    admin_org: string;
  };
  github_app: GithubAppConfig;
  gitlab?: OAuthProviderConfig;
  gitee?: OAuthProviderConfig;
  atomgit?: OAuthProviderConfig;
  gitea?: OAuthProviderConfig;
  market: MarketConfig & {
    api_token: string;
    api_token_configured: boolean;
    api_token_previews: string[];
    api_token_statuses: {
      token: string;
      disabled: boolean;
      status: string;
      error_code?: number | null;
      error_message?: string;
      retry_after_seconds?: number;
      reset_at?: string;
      checked_at?: string;
    }[];
    api_token_remove_indexes: number[];
    metadata_sync_enabled: boolean;
    metadata_sync_interval_seconds: number;
  };
  email: {
    provider: string;
    smtp: SmtpConfig;
    cloudflare: CloudflareEmailConfig;
    daily_limit: number;
    verification_daily_limit_per_user: number;
  };
  postgres: DbHostConfig;
  redis: DbHostConfig;
}

export interface SmtpConfig {
  host: string;
  port: number;
  username: string;
  password: string;
  password_configured?: boolean;
  from_address: string;
  from_name: string;
  ssl: boolean;
  encryption: string;
  auth_method: string;
  validate_certs: boolean;
}

export interface CloudflareEmailConfig {
  account_id: string;
  api_token: string;
  api_token_configured?: boolean;
  api_token_previews?: string[];
  from_address: string;
  from_name: string;
}

export interface DbHostConfig {
  host: string;
  port: number;
  database: number | string;
  username: string;
  password: string;
  ssl: boolean;
}

/** 安装向导回填所需的最小安全配置快照。 */
export interface SetupSavedConfig {
  site: Required<SiteFieldsPatch>;
  admin: { username: string; password: "" };
  postgres: {
    host: string;
    port: number;
    database: string;
    username: string;
    password: "";
    ssl: boolean;
  };
  redis: {
    host: string;
    port: number;
    database: number;
    password: "";
    ssl: boolean;
  };
}

/** Setup 状态（`/v1/setup/status`）。 */
export interface SetupStatus {
  required: boolean;
  missing: string[];
  storage_mode?: "postgres" | "local";
  local_data_path?: string;
  database_configured: boolean;
  redis_configured: boolean;
  saved_setup: SetupSavedConfig;
  restart_required: boolean;
}

/** 分页查询选项。 */
export interface PageOptions {
  page?: number;
  pageSize?: number;
}

/** 分页结果。 */
export interface PaginatedResult<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
  limit: number;
  offset: number;
  unread_count?: number;
}

/** 通用 API 错误响应。 */
export interface ApiError {
  error?: string;
  detail?: string;
  [key: string]: unknown;
}

/** 帮助文档章节。 */
export interface HelpSection {
  title: string;
  content: string;
}

export interface HelpContent {
  title: string;
  sections: HelpSection[];
}
