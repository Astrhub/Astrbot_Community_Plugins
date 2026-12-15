/**
 * 领域模型类型定义。
 *
 * 这些接口描述市场 API 返回的核心实体形状，供 Pinia store 与组件共享。
 * 字段以后端 `/v1/*` 端点实际返回为准；可选字段按需标注。
 */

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

/** 用户管理角色（数据库存储值）。 */
export type UserRole = "core_admin" | "admin" | "user";

/** 五级账号分层（实时推导：guest < user < developer < admin < core_admin）。 */
export type AccountTier = "guest" | "user" | "developer" | "admin" | "core_admin";

/** 受支持的 Git OAuth 平台标识。 */
export type OAuthProviderKey = "github" | "gitlab" | "gitee" | "atomgit" | "gitea";

/** 公开站点配置返回的 OAuth 平台元信息。 */
export interface PublicOAuthProviderInfo {
  provider: OAuthProviderKey;
  label: string;
  host: string;
  instance_url: string;
  enabled: boolean;
  configured: boolean;
  login_path: string;
}

/** 第三方 OAuth 平台系统设置项。 */
export interface OAuthProviderConfig {
  client_id: string;
  client_secret: string;
  client_secret_configured?: boolean;
  callback_url: string;
  scope: string;
  api_base_url?: string;
}

/** 已绑定的 OAuth 身份记录。 */
export interface OAuthIdentity {
  id: string;
  provider: string;
  instance_url: string;
  provider_user_id: string;
  provider_login: string;
  provider_email?: string;
  avatar_url?: string;
  profile_url?: string;
  rotation_status?: string;
  expires_at?: string | null;
  token_refreshed_at?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

/** 作者公开页外链条目。 */
export interface AuthorOAuthProfile {
  provider: string;
  login: string;
  url: string;
}

/** 插件状态。 */
export type PluginStatus = "pending" | "listed" | "unlisted";

/** 当前用户对插件的管理身份。 */
export type PluginManagementRole = "admin" | "owner" | "collaborator" | "none";

/** 插件协作授权范围。 */
export type PluginGrantScope = "selected" | "all_future";

/** 插件协作授权状态。 */
export type PluginGrantStatus = "pending" | "active" | "declined" | "revoked" | "left" | "expired";

/** 协作授权覆盖的插件摘要。 */
export interface PluginGrantPluginSummary {
  id: string;
  name: string;
  display_name: string;
  status: PluginStatus;
  cdn_enabled: boolean;
}

/** 主号与协作者之间的插件管理授权记录。 */
export interface PluginManagementGrant {
  id: string;
  owner_user_id: string;
  owner_username: string;
  owner_display_name: string;
  owner_avatar_url: string;
  grantee_user_id: string;
  grantee_username: string;
  grantee_display_name: string;
  grantee_avatar_url: string;
  scope: PluginGrantScope;
  status: PluginGrantStatus;
  note: string;
  plugin_ids: string[];
  plugins: PluginGrantPluginSummary[];
  invited_at: string;
  expires_at: string;
  accepted_at?: string | null;
  ended_at?: string | null;
  updated_at: string;
}

/** `GET /v1/me/plugin-grants` 响应。 */
export interface PluginManagementGrantsResponse {
  outgoing: PluginManagementGrant[];
  incoming: PluginManagementGrant[];
}

/** `GET /v1/me/plugin-grants/{grant_id}/repositories` 响应。 */
export interface DelegatedGrantRepositoriesResponse {
  items: GithubPluginRepository[];
  has_github_app_installations: boolean;
}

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

/** 评论节点（支持嵌套）。 */
export interface Comment {
  id: number | string;
  plugin_id?: number | string;
  user_id?: number | string;
  parent_id?: number | string | null;
  public_username?: string;
  github_login?: string;
  github_name?: string;
  avatar_url?: string;
  role?: UserRole;
  floor?: number | null;
  is_admin?: boolean;
  is_plugin_author?: boolean;
  can_delete?: boolean;
  body: string;
  likes?: number;
  liked?: boolean;
  muted?: boolean;
  deleted?: boolean;
  deleted_by?: number | string | null;
  deleted_at?: string | null;
  author?: Partial<User>;
  replies?: Comment[];
  created_at?: string;
  [key: string]: unknown;
}

/** 插件详情（含评论树与点赞状态）。 */
export interface PluginDetail extends Plugin {
  comments?: Comment[];
  liked?: boolean;
  readme?: string;
}

export interface PluginReadmeContext {
  owner: string;
  repo: string;
  branch: string;
  path: string;
}

export interface PluginReadmeDocument {
  content: string;
  source_url: string;
  fetched_at: string;
  cached: boolean;
  context: PluginReadmeContext;
}

export type PluginDetailTab = "readme" | "changelog" | "versions" | "comments";

export interface PluginReleaseEntry {
  tag_name: string;
  name: string;
  body: string;
  prerelease: boolean;
  published_at: string;
  html_url: string;
  commit_sha: string;
  provider: string;
}

export interface PluginChangelogDocument {
  source: "file" | "releases" | "none";
  content: string;
  source_url: string;
  file_path: string;
  repo_url: string;
  fetched_at: string;
  cached: boolean;
  releases: PluginReleaseEntry[];
  upstream_error?: string;
}

export interface PluginVersionCdnArtifact {
  artifact_id: string;
  version: string;
  normalized_version: string;
  published_at: string;
  size_bytes: number;
  archive_sha256: string;
  source_ref: string;
  source_commit_sha: string;
  download_url: string;
}

export interface PluginVersionItem {
  version: string;
  title: string;
  published_at: string;
  prerelease: boolean;
  is_current: boolean;
  sources: Array<"cdn" | "release">;
  cdn: PluginVersionCdnArtifact | null;
  release_notes: string;
  release_url: string;
  commit_sha: string;
}

export interface PluginVersionCurrentSummary {
  version: string;
  repo_version: string;
  published_version: string;
  cdn_enabled: boolean;
  cdn_synced: boolean;
  download_url: string;
  version_updated_at: string;
  astrbot_version: string;
  support_platforms: string[];
}

export interface PluginVersionsResponse {
  current: PluginVersionCurrentSummary;
  items: PluginVersionItem[];
  total: number;
  cached: boolean;
  fetched_at: string;
  releases_error?: string;
}

/** 通知项。 */
export interface AppNotification {
  id: number | string;
  user_id?: number | string;
  type?: string;
  title?: string;
  body?: string;
  metadata?: Record<string, unknown>;
  read?: boolean;
  created_at?: string;
  [key: string]: unknown;
}

/** 公告。 */
export interface GithubPluginRepository {
  id: string;
  provider?: OAuthProviderKey;
  name: string;
  full_name: string;
  repo: string;
  owner: string;
  owner_type: string;
  description: string;
  fork?: boolean;
  submitted?: boolean;
  auth_source?: "oauth" | "github_app";
  installation_id?: string | null;
}

/** Git 平台仓库列表响应；`restricted_organizations` 仅 GitHub 在存在受限组织时返回。 */
export interface PluginRepositoriesResponse {
  items: GithubPluginRepository[];
  next_page: number | null;
  restricted_organizations?: string[];
}

export type GithubAppInstallationStatus = "active" | "suspended" | "deleted" | "revoked";

export type GithubAppAccountType = "Organization" | "User";

/** 当前账号关联的 GitHub App 安装记录。 */
export interface GithubAppInstallation {
  installation_id: string;
  app_id: string;
  account_id: string;
  account_login: string;
  account_type: GithubAppAccountType;
  linked_user_id?: string;
  installed_by_github_id?: string;
  installed_by_github_login?: string;
  repository_selection: "all" | "selected";
  permissions?: Record<string, string>;
  status: GithubAppInstallationStatus;
  revoke_reason?: string;
  synced_at?: string | null;
  revoked_at?: string | null;
  created_at?: string;
  updated_at?: string;
}

/** GitHub App 安装授权下的公开插件仓库摘要。 */
export interface GithubAppInstallationRepo {
  installation_id: string;
  repo_external_id: string;
  normalized_repo: string;
  repo_url: string;
  full_name: string;
  owner_id: string;
  owner_login: string;
}

/** `GET /v1/me/github-app/installations` 响应。 */
export interface GithubAppInstallationsResponse {
  items: GithubAppInstallation[];
  repositories: GithubAppInstallationRepo[];
}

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

export interface Announcement {
  id: number | string;
  title: string;
  body?: string;
  author_user_id?: number | string;
  author?: Partial<User>;
  created_at?: string;
  updated_at?: string;
  [key: string]: unknown;
}

export interface AnnouncementImageUpload {
  url: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
}

export interface CommentImageUpload {
  url: string;
  content_type: string;
  size_bytes: number;
  sha256: string;
  width: number;
  height: number;
}

/** 当前登录用户。 */
export interface User {
  id: number | string;
  username?: string;
  public_username?: string;
  internal_username?: string;
  github_login?: string;
  github_name?: string;
  bio?: string;
  auth_source?: string;
  role?: UserRole;
  account_tier?: AccountTier;
  is_developer?: boolean;
  has_oauth_binding?: boolean;
  has_github_app_installation?: boolean;
  can_submit_plugin?: boolean;
  has_delegated_plugins?: boolean;
  has_active_plugins?: boolean;
  has_password?: boolean;
  oauth_identities?: OAuthIdentity[];
  oauth_providers?: string[];
  email?: string;
  email_verified?: boolean;
  email_verified_at?: string | null;
  avatar?: string;
  avatar_url?: string;
  /** 当前生效的头像：上传头像优先，否则为 OAuth 提供的头像。 */
  effective_avatar_url?: string;
  /** `uploaded` 表示用户上传的头像，`oauth` 表示来自 OAuth 提供方。 */
  avatar_backend?: "uploaded" | "oauth";
  uploaded_avatar_url?: string;
  muted_until?: string | null;
  muted_by?: number | string | null;
  muted_reason?: string | null;
  github_email?: string;
  notification_email?: string;
  notify_plugin_review?: boolean;
  notify_comments?: boolean;
  notify_replies?: boolean;
  notify_likes?: boolean;
  notify_unlist?: boolean;
  email_notify_plugin_review?: boolean;
  email_notify_pending_review?: boolean;
  email_notify_comments?: boolean;
  email_notify_replies?: boolean;
  email_notify_likes?: boolean;
  email_notify_unlist?: boolean;
  created_at?: string;
  [key: string]: unknown;
}

/** 个人 / 管理员 API Key。 */
export interface ApiKey {
  id: number | string;
  name: string;
  user_id?: number | string;
  scopes?: string[];
  key?: string;
  preview?: string;
  created_at?: string;
  [key: string]: unknown;
}

/** 个人账号活跃登录设备 / 信任设备会话。 */
export interface UserSession {
  id: string;
  trusted: boolean;
  device_label: string;
  ip_address: string;
  created_at: string;
  last_seen_at: string;
  expires_at: string;
  is_current: boolean;
}

/** 后台用户列表项。 */
export interface AdminUser extends User {
  muted_until?: string | null;
  muted_reason?: string | null;
}

/** 插件提交记录。 */
export interface Submission {
  id: number | string;
  plugin_id: number | string;
  user_id?: number | string;
  payload?: Partial<Plugin> & Record<string, unknown>;
  status?: PluginStatus;
  created_at?: string;
  [key: string]: unknown;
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

/** 站点认证配置。 */
export interface AuthConfig {
  github_login_enabled: boolean;
  gitlab_login_enabled?: boolean;
  gitee_login_enabled?: boolean;
  atomgit_login_enabled?: boolean;
  gitea_login_enabled?: boolean;
  github_app_enabled?: boolean;
  github_app_configured?: boolean;
  github_app_slug?: string;
  oauth_providers?: PublicOAuthProviderInfo[];
  oauth_credential_key_configured?: boolean;
  public_login_enabled: boolean;
  email_registration_enabled: boolean;
  email_verification_required: boolean;
  email_service_enabled?: boolean;
  login_agreement_enabled: boolean;
  login_agreement_text: string;
  service_terms_enabled: boolean;
  service_terms_text: string;
  terms_revision: string;
}

/** 市场行为配置。 */
export interface MarketConfig {
  submissions_enabled: boolean;
  comments_enabled: boolean;
  likes_enabled: boolean;
  max_plugin_tags: number;
  plugin_auto_approve_enabled?: boolean;
}

/** 公开站点配置（`/v1/site`）。 */
export interface SiteConfig {
  name: string;
  icon_url: string;
  web_url: string;
  subtitle: string;
  description: string;
  contact_email: string;
  docs_url: string;
  setup_required?: boolean;
  storage_mode?: "postgres" | "local";
  auth: AuthConfig;
  market: MarketConfig;
}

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
  site: Pick<
    SiteConfig,
    "name" | "icon_url" | "web_url" | "subtitle" | "description" | "contact_email" | "docs_url"
  >;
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
