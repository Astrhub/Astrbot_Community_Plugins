import { ref, shallowRef, computed, watch, onScopeDispose } from "vue";
import { defineStore } from "pinia";
import type {
  Announcement,
  AnnouncementImageUpload,
  AdminUser,
  ApiKey,
  AppNotification,
  Comment,
  CommentImageUpload,
  DelegatedGrantRepositoriesResponse,
  GithubAppInstallation,
  GithubAppInstallationsResponse,
  GithubPluginRepository,
  HelpSection,
  MarketConfig,
  OAuthProviderKey,
  PageOptions,
  PaginatedResult,
  Plugin,
  PluginCategory,
  PluginChangelogDocument,
  PluginDetail,
  PluginGrantScope,
  PluginManagementGrant,
  PluginManagementGrantsResponse,
  PluginReadmeDocument,
  PluginRepositoriesResponse,
  PluginSortBy,
  PluginSubmissionMetadataPreview,
  PluginVersionsResponse,
  RawPlugin,
  SetupConfig,
  SetupSavedConfig,
  SetupStatus,
  SetupSubmitPayload,
  SiteConfig,
  SortDirection,
  Submission,
  ThemeMode,
  User,
  UserSession,
} from "@/types";
import {
  clearUserPreviewEntry,
  isUserPreviewStorageEvent,
  readCachedSiteConfig,
  readCachedUserPreview,
  writeCachedSiteConfig,
  writeUserPreviewEntry,
  type UserPreviewCacheEntry,
} from "@/utils/bootstrapCache";
import {
  parseAdminSiteSettings,
  parseSetupRequiredFlag,
  parseSetupStatus,
  parseSiteConfig,
  parseSetupReceipt,
  type SetupStatusPayload,
  type SiteConfigPatch,
} from "@/schemas/site";
import {
  parseUser,
  parseLoginResponse,
  parsePasswordChangeResponse,
  parseAvatarResponse,
  parseUnbindOAuthResponse,
  parseEmailChangeVerifyResponse,
  parseEmailChangeRequestResponse,
  parsePasswordResetVerifyResponse,
  parseOAuthIdentitiesResponse,
  parseSessionListResponse,
  parseSessionRevokeResponse,
  parseRevokeOthersResponse,
  type EmailChangeRequestResult,
  type OAuthIdentityRecord,
} from "@/schemas/user";
import { MAX_SEARCH_QUERY_LENGTH, quickSearchPlugins } from "@/utils/pluginSearch";

const normalizeBaseUrl = (value: string | undefined): string =>
  String(value ?? "")
    .trim()
    .replace(/\/$/, "");

const WINDOW_ORIGIN = typeof window !== "undefined" ? window.location.origin : "";
const BASE_URL = normalizeBaseUrl(WINDOW_ORIGIN);
const API_BASE_URL = normalizeBaseUrl(import.meta.env.VITE_API_BASE_URL);
const COMMUNITY_REPO_URL = String(import.meta.env.VITE_COMMUNITY_REPO_URL || "");
const AUTH_SESSION_LOCK_NAME = "astrhub_auth_session";
const AUTH_SYNC_CHANNEL_NAME = "astrhub_auth_sync_v1";

const AUTH_SESSION_BUSY_MESSAGE = "登录状态正在变化，请稍后重试";

const MAX_SUPERSEDED_FOLLOW_HOPS = 8;

function withAuthSessionLock<T>(
  task: () => Promise<T>,
  options: { ifAvailable?: boolean } = {},
): Promise<T> {
  const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
  if (!locks || typeof locks.request !== "function") return task();
  if (!options.ifAvailable) {
    return locks.request(AUTH_SESSION_LOCK_NAME, { mode: "exclusive" }, () => task());
  }
  return locks.request(AUTH_SESSION_LOCK_NAME, { mode: "exclusive", ifAvailable: true }, (lock) => {
    if (!lock) return Promise.reject(new Error(AUTH_SESSION_BUSY_MESSAGE));
    return task();
  });
}

export const PLUGIN_CATEGORY_LABELS = Object.freeze({
  utility: "实用工具",
  ai_context: "AI 对话",
  entertainment: "娱乐",
  game: "游戏",
  media: "媒体",
  productivity: "效率",
  integration: "外部集成",
  platform_adapter: "平台适配器",
  provider_adapter: "提供商适配器",
  other: "其他",
}) as Record<PluginCategory, string>;

// 4.30 之前入库的分类 ID 仍可能出现在接口响应里，展示与筛选都按新分类处理。
const LEGACY_PLUGIN_CATEGORIES: Record<string, PluginCategory> = {
  ai_tools: "ai_context",
  integrations: "integration",
  utilities: "utility",
};

export const PLUGIN_CATEGORY_VALUES = Object.freeze([
  "utility",
  "ai_context",
  "entertainment",
  "game",
  "media",
  "productivity",
  "integration",
  "platform_adapter",
  "provider_adapter",
]) as PluginCategory[];

export const PLUGIN_CATEGORY_OPTIONS: { label: string; value: PluginCategory }[] =
  PLUGIN_CATEGORY_VALUES.map((value) => ({
    label: PLUGIN_CATEGORY_LABELS[value],
    value,
  }));

export const normalizePluginCategory = (value: unknown): PluginCategory => {
  const category =
    typeof value === "string" || typeof value === "number" || typeof value === "boolean"
      ? String(value)
          .trim()
          .toLowerCase()
          .replace(/[\s-]+/g, "_")
      : "";
  if (!category) return "other";
  const resolved = LEGACY_PLUGIN_CATEGORIES[category] || category;
  return (PLUGIN_CATEGORY_VALUES as readonly string[]).includes(resolved)
    ? (resolved as PluginCategory)
    : "other";
};

export const normalizePluginTags = (value: unknown): string[] => {
  const rawTags: unknown[] = Array.isArray(value)
    ? value
    : typeof value === "string"
      ? value.split(/[,，、;\n]+/)
      : [];
  const tags = rawTags
    .map((tag) =>
      typeof tag === "string" || typeof tag === "number" || typeof tag === "boolean"
        ? String(tag).trim()
        : "",
    )
    .filter(Boolean);
  return Array.from(new Set(tags));
};

const normalizePluginText = (value: unknown): string => {
  if (typeof value === "string" || typeof value === "number" || typeof value === "boolean") {
    return String(value).trim();
  }
  return "";
};

export const getPluginCategoryLabel = (value: unknown): string => {
  const category = normalizePluginCategory(value);
  return PLUGIN_CATEGORY_LABELS[category] || category;
};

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
    auth: { ...DEFAULT_SITE_CONFIG.auth, ...value.auth } as SiteConfig["auth"],
    market: { ...DEFAULT_SITE_CONFIG.market, ...value.market } as MarketConfig,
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

type CurrentUserConfirmation =
  | {
      status: "user";
      user: User;
      previewChange: UserPreviewCacheEntry;
      sessionEpoch: number;
      sessionUserId: string;
    }
  | {
      status: "signed-out";
      previewChange: UserPreviewCacheEntry;
      sessionEpoch: number;
      sessionUserId: string;
    }
  | { status: "superseded"; seq: number }
  | { status: "unconfirmed"; sessionEpoch: number; sessionUserId: string };
export const usePluginStore = defineStore("plugins", () => {
  const plugins = ref<Plugin[]>([]);
  const myDelegatedPlugins = shallowRef<Plugin[]>([]);
  const announcements = ref<Announcement[]>([]);
  let authEpoch = 0;
  let explicitLoginEpoch = 0;
  let identitySyncChannel: BroadcastChannel | null = null;
  let lastIdentityConfirmation: {
    seq: number;
    result: CurrentUserConfirmation;
  } | null = null;
  const supersededRequestWaiters = new Set<{
    seq: number;
    resolve: (result: CurrentUserConfirmation) => void;
  }>();
  let loadCurrentUserHandle: {
    seq: number;
    epoch: number;
    promise: Promise<CurrentUserConfirmation>;
  } | null = null;
  let loadCurrentUserSeq = 0;
  const currentUser = ref<User | null>(null);
  const currentUserPreview = shallowRef(readCachedUserPreview());
  const currentUserError = shallowRef("");
  const unreadNotificationCount = shallowRef(0);
  const setupStatus = ref<SetupStatus>({
    required: false,
    missing: [],
    database_configured: true,
    redis_configured: true,
    saved_setup: createDefaultSavedSetupConfig(),
    restart_required: false,
  });
  const siteConfig = ref<SiteConfig>(normalizeSiteConfig(readCachedSiteConfig() || {}));
  const searchQuery = shallowRef("");
  const selectedCategory = shallowRef("all");
  const currentPage = shallowRef(1);
  const pageSize = shallowRef(12);
  const VALID_THEME_MODES: ThemeMode[] = ["system", "light", "dark"];

  function readStoredThemeMode(): ThemeMode {
    try {
      const value = localStorage.getItem("theme-mode") as ThemeMode | null;
      if (value && VALID_THEME_MODES.includes(value)) {
        return value;
      }
    } catch {
      // Ignore storage access errors
    }
    return "system";
  }

  function prefersDark(): boolean {
    if (typeof window === "undefined") return false;
    return window.matchMedia?.("(prefers-color-scheme: dark)").matches || false;
  }

  function resolveDarkMode(mode: ThemeMode): boolean {
    if (mode === "dark") return true;
    if (mode === "light") return false;
    return prefersDark();
  }

  function syncDocumentTheme(dark: boolean): void {
    if (typeof document === "undefined") return;
    document.documentElement.classList.toggle("dark", dark);
    document.documentElement.style.colorScheme = dark ? "dark" : "light";
  }

  const initialThemeMode = readStoredThemeMode();
  const isDarkMode = shallowRef(resolveDarkMode(initialThemeMode));
  const themeMode = shallowRef<ThemeMode>(initialThemeMode);
  syncDocumentTheme(isDarkMode.value);
  const isLoading = shallowRef(true);
  const sortBy = shallowRef<PluginSortBy>("default");
  const sortDirection = shallowRef<SortDirection>("asc");
  const randomSeed = shallowRef(0);
  const serverSearchQuery = shallowRef("");
  const serverSearchScores = shallowRef<Map<string, number> | null>(null);
  const isServerSearching = shallowRef(false);
  const irisMaskActive = shallowRef(false);
  const irisMaskPosition = ref({ x: window.innerWidth / 2, y: window.innerHeight / 2 });

  const apiBaseUrl = API_BASE_URL;
  const pluginSourceUrl = computed(() => {
    const origin = normalizeBaseUrl(siteConfig.value.web_url) || BASE_URL;
    return `${origin}/plugins.json`;
  });
  const communityRepoUrl = COMMUNITY_REPO_URL;
  let mediaQuery: MediaQueryList | null = null;
  let pluginsLoaded = false;
  let announcementsLoaded = false;
  let announcementsMutationVersion = 0;
  let currentUserLoaded = false;
  let loadPluginsPromise: Promise<Plugin[]> | null = null;
  let loadPluginsVersion = 0;
  let loadAnnouncementsPromise: Promise<Announcement[]> | null = null;
  let serverSearchTimer: ReturnType<typeof setTimeout> | null = null;
  let serverSearchController: AbortController | null = null;
  let serverSearchSeq = 0;

  function applyThemeFromSystem(): void {
    if (themeMode.value === "system") {
      isDarkMode.value = prefersDark();
      syncDocumentTheme(isDarkMode.value);
    }
  }

  function ensureThemeMediaQueryListener(): void {
    if (!mediaQuery && typeof window !== "undefined" && typeof window.matchMedia === "function") {
      mediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
      mediaQuery.addEventListener?.("change", applyThemeFromSystem);
    }
  }

  function initTheme(): void {
    themeMode.value = readStoredThemeMode();
    isDarkMode.value = resolveDarkMode(themeMode.value);
    syncDocumentTheme(isDarkMode.value);
    ensureThemeMediaQueryListener();
  }

  function setThemeMode(value: string): void {
    themeMode.value = VALID_THEME_MODES.includes(value as ThemeMode)
      ? (value as ThemeMode)
      : "system";
    try {
      localStorage.setItem("theme-mode", themeMode.value);
    } catch {
      // Ignore storage access errors
    }
    isDarkMode.value = resolveDarkMode(themeMode.value);
    syncDocumentTheme(isDarkMode.value);
    ensureThemeMediaQueryListener();
  }

  ensureThemeMediaQueryListener();
  watch(isDarkMode, (dark) => {
    syncDocumentTheme(dark);
  });

  function applySiteConfig(value: SiteConfigPatch): SiteConfig {
    const config = normalizeSiteConfig(value);
    siteConfig.value = config;
    return config;
  }

  watch(sortBy, (value) => {
    if (value === "random") randomSeed.value = Math.random();
  });

  function stableHash(input: string, seedNumber: number): number {
    let h = (Math.floor(seedNumber * 1e9) ^ 5381) >>> 0;
    for (let i = 0; i < input.length; i += 1) {
      h = ((h << 5) + h + input.charCodeAt(i)) >>> 0;
    }
    return h >>> 0;
  }

  function normalizeSearchValue(value: string): string {
    return String(value || "")
      .trim()
      .toLowerCase();
  }

  function compareValues(a: number, b: number): number {
    if (a > b) return 1;
    if (a < b) return -1;
    return 0;
  }

  function getPluginSortValue(plugin: Plugin): number {
    if (sortBy.value === "stars") return Number(plugin.stars || 0);
    if (sortBy.value === "likes") return Number(plugin.likes || 0);
    if (sortBy.value === "comments") return Number(plugin.comments_count || 0);
    return Number(plugin.list_index || 0);
  }

  function getPluginTime(plugin: Plugin): number {
    // updated 只按版本号变化时间排序；listed 按实际上架时间排序。
    const value =
      sortBy.value === "listed"
        ? plugin.listed_at || plugin.created_at
        : plugin.version_updated_at || plugin.updated_at || plugin.created_at;
    return new Date(value || 0).getTime() || 0;
  }

  function compareRandomPlugins(a: Plugin, b: Plugin): number {
    const ha = stableHash(String(a.id || a.name || ""), randomSeed.value);
    const hb = stableHash(String(b.id || b.name || ""), randomSeed.value);
    return ha - hb;
  }

  function comparePlugins(a: Plugin, b: Plugin): number {
    const direction = sortDirection.value === "asc" ? 1 : -1;
    if (sortBy.value === "random") {
      return direction * compareRandomPlugins(a, b);
    }
    if (sortBy.value === "updated" || sortBy.value === "listed") {
      return direction * compareValues(getPluginTime(a), getPluginTime(b));
    }
    return direction * compareValues(getPluginSortValue(a), getPluginSortValue(b));
  }

  const categoryOptions = computed(() => {
    const counts = plugins.value.reduce<Record<string, number>>(
      (acc, plugin) => {
        const category = normalizePluginCategory(plugin.category);
        acc[category] = (acc[category] || 0) + 1;
        return acc;
      },
      { all: plugins.value.length },
    );
    return [
      { label: "全部", value: "all", count: counts.all || 0 },
      ...PLUGIN_CATEGORY_OPTIONS.map((option) => ({
        label: option.label,
        value: option.value,
        count: counts[option.value] || 0,
      })),
      {
        label: PLUGIN_CATEGORY_LABELS.other,
        value: "other",
        count: counts.other || 0,
      },
    ];
  });

  function cancelServerSearch(): void {
    if (serverSearchTimer !== null) {
      clearTimeout(serverSearchTimer);
      serverSearchTimer = null;
    }
    if (serverSearchController) {
      serverSearchController.abort();
      serverSearchController = null;
    }
  }

  async function searchPluginsRemote(
    rawQuery: string,
    options: { immediate?: boolean } = {},
  ): Promise<void> {
    const normalized = normalizeSearchValue(rawQuery).slice(0, MAX_SEARCH_QUERY_LENGTH);
    cancelServerSearch();
    const requestSeq = ++serverSearchSeq;

    if (!normalized) {
      serverSearchQuery.value = "";
      serverSearchScores.value = null;
      isServerSearching.value = false;
      return;
    }

    const execute = async (): Promise<void> => {
      const controller = typeof AbortController === "function" ? new AbortController() : null;
      serverSearchController = controller;
      isServerSearching.value = true;
      try {
        const response = await fetch(
          `${apiBaseUrl}/v1/plugins/search?q=${encodeURIComponent(normalized)}`,
          controller ? { signal: controller.signal } : undefined,
        );
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        const activeQuery = normalizeSearchValue(searchQuery.value).slice(
          0,
          MAX_SEARCH_QUERY_LENGTH,
        );
        if (requestSeq !== serverSearchSeq || activeQuery !== normalized) {
          return;
        }
        const rawItems: unknown[] = Array.isArray(data?.items) ? data.items : [];
        const nextScores = new Map<string, number>();
        for (const item of rawItems) {
          if (!item || typeof item !== "object") continue;
          const record = item as { id?: unknown; score?: unknown };
          const id =
            typeof record.id === "string" || typeof record.id === "number"
              ? String(record.id).trim()
              : "";
          if (!id) continue;
          nextScores.set(id, Number(record.score || 0));
        }
        serverSearchQuery.value = normalized;
        serverSearchScores.value = nextScores;
      } catch (error) {
        if (error instanceof DOMException && error.name === "AbortError") {
          return;
        }
        if (requestSeq === serverSearchSeq) {
          serverSearchQuery.value = "";
          serverSearchScores.value = null;
        }
      } finally {
        if (serverSearchController === controller) {
          serverSearchController = null;
        }
        if (requestSeq === serverSearchSeq) {
          isServerSearching.value = false;
        }
      }
    };

    if (options.immediate) {
      await execute();
      return;
    }

    isServerSearching.value = true;
    serverSearchTimer = setTimeout(() => {
      serverSearchTimer = null;
      void execute();
    }, 200);
  }

  watch(
    searchQuery,
    (value) => {
      void searchPluginsRemote(value);
    },
    { flush: "sync" },
  );

  const filteredPlugins = computed(() => {
    const searchValue = normalizeSearchValue(searchQuery.value).slice(0, MAX_SEARCH_QUERY_LENGTH);
    const category = selectedCategory.value || "all";

    let scoreLookup: ((plugin: Plugin) => number | undefined) | null = null;
    if (searchValue) {
      if (serverSearchScores.value !== null && serverSearchQuery.value === searchValue) {
        const remoteScores = serverSearchScores.value;
        scoreLookup = (plugin) => remoteScores.get(String(plugin.id || "").trim());
      } else {
        const localScores = quickSearchPlugins(plugins.value, searchValue);
        scoreLookup = (plugin) => localScores.get(plugin);
      }
    }

    const filtered = plugins.value.filter((plugin) => {
      const matchesCategory =
        category === "all" || normalizePluginCategory(plugin.category) === category;
      if (!matchesCategory) return false;
      return !scoreLookup || scoreLookup(plugin) !== undefined;
    });

    filtered.sort((a, b) => {
      if (scoreLookup && sortBy.value === "default") {
        const scoreDiff = (scoreLookup(b) || 0) - (scoreLookup(a) || 0);
        if (scoreDiff !== 0) return scoreDiff;
      }
      const baseOrder = comparePlugins(a, b);
      if (baseOrder !== 0 || !scoreLookup) return baseOrder;
      return (scoreLookup(b) || 0) - (scoreLookup(a) || 0);
    });

    return filtered;
  });

  const totalPages = computed(() => {
    return Math.ceil(filteredPlugins.value.length / pageSize.value);
  });

  const paginatedPlugins = computed(() => {
    const start = (currentPage.value - 1) * pageSize.value;
    return filteredPlugins.value.slice(start, start + pageSize.value);
  });

  function normalizePluginItem(plugin: RawPlugin, index: number): Plugin {
    const id = plugin.id || plugin.name || `plugin-${index}`;
    const name = normalizePluginText(plugin.name) || String(id);
    const displayName = normalizePluginText(plugin.display_name);
    return {
      ...plugin,
      cdn_whitelist: plugin.cdn_whitelist === true,
      id,
      name,
      display_name: displayName,
      version: plugin.version || "1.0.0",
      logo: plugin.logo || "",
      tags: normalizePluginTags(plugin.tags),
      category: normalizePluginCategory(plugin.category),
      stars: Number(plugin.stars || 0),
      likes: Number(plugin.likes || 0),
      comments_count: Number(plugin.comments_count || 0),
      download_count: Number(plugin.download_count || 0),
      list_index: index,
    };
  }

  async function loadPlugins(options: { force?: boolean } = {}): Promise<Plugin[]> {
    const { force = false } = options;
    if (!force && loadPluginsPromise) return loadPluginsPromise;
    if (pluginsLoaded && !force) return plugins.value;
    const requestVersion = ++loadPluginsVersion;
    isLoading.value = true;
    const requestPromise = (async () => {
      try {
        const response = await fetch(
          `${apiBaseUrl}/v1/plugins`,
          force ? { cache: "reload" } : undefined,
        );
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        const items: unknown[] = Array.isArray(data) ? data : data.items || [];
        const normalized = items.map((plugin, index) =>
          normalizePluginItem(plugin as RawPlugin, index),
        );
        if (requestVersion === loadPluginsVersion) {
          plugins.value = normalized;
          pluginsLoaded = true;
        }
        return plugins.value;
      } catch (error) {
        console.error("Error loading plugins:", error);
        if (requestVersion === loadPluginsVersion) {
          plugins.value = [];
          pluginsLoaded = false;
        }
        return plugins.value;
      } finally {
        if (requestVersion === loadPluginsVersion) {
          isLoading.value = false;
          loadPluginsPromise = null;
        }
      }
    })();
    loadPluginsPromise = requestPromise;
    return requestPromise;
  }

  async function loadAnnouncements(options: { force?: boolean } = {}): Promise<Announcement[]> {
    const { force = false } = options;
    if (loadAnnouncementsPromise) return loadAnnouncementsPromise;
    if (announcementsLoaded && !force) return announcements.value;
    const mutationVersion = announcementsMutationVersion;
    loadAnnouncementsPromise = (async () => {
      const response = await fetch(`${apiBaseUrl}/v1/announcements`, { cache: "no-store" });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.error || "加载公告失败");
      if (mutationVersion === announcementsMutationVersion) {
        announcements.value = Array.isArray(data.items) ? data.items : [];
      }
      announcementsLoaded = true;
      return announcements.value;
    })();
    try {
      return await loadAnnouncementsPromise;
    } finally {
      loadAnnouncementsPromise = null;
    }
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
      response = await fetch(`${apiBaseUrl}${path}`, {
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
      const response = await fetch(`${apiBaseUrl}/v1/site`, { cache: "no-store" });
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
    const response = await fetch(`${apiBaseUrl}/v1/setup`, {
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
    const response = await fetch(`${apiBaseUrl}/v1/admin/settings`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载设置失败");
    return mergeSetupConfig(data, data.site);
  }

  async function loadAdminPlugins(): Promise<Plugin[]> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/submissions`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载插件审核列表失败");
    const items: Submission[] = data.items || [];
    return items.map((submission) => {
      const payload = submission.payload || {};
      return normalizePluginItem(
        {
          ...payload,
          id: submission.plugin_id,
          submission_id: submission.id,
          status: submission.status || "pending",
        },
        0,
      );
    });
  }

  async function loadAdminUsers(): Promise<AdminUser[]> {
    const response = await fetch(`${apiBaseUrl}/v1/admin/users`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载用户列表失败");
    return data.items || [];
  }

  async function createInternalUser(
    payload: Record<string, unknown>,
  ): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/core/users`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "创建用户失败");
    return data;
  }

  async function updateAdminUserRole(
    userId: number | string,
    role: string,
  ): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/core/admins/${userId}`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ role }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "更新用户角色失败");
    return data;
  }

  async function muteAdminUser(
    userId: number | string,
    payload: string | Record<string, unknown>,
  ): Promise<Record<string, unknown>> {
    const body = typeof payload === "string" ? { muted_until: payload } : payload;
    const response = await fetch(`${apiBaseUrl}/v1/admin/users/${userId}/mute`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "封禁用户失败");
    return data;
  }

  async function unmuteAdminUser(userId: number | string): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/admin/users/${userId}/unmute`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "解除封禁失败");
    return data;
  }

  async function deleteAdminUser(userId: number | string): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/core/users/${userId}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "删除用户失败");
    return data;
  }

  async function loadMyPluginPortfolio(): Promise<{
    items: Plugin[];
    delegated_items: Plugin[];
  }> {
    const response = await fetch(`${apiBaseUrl}/v1/me/plugins`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载我的插件失败");
    const items: unknown[] = Array.isArray(data.items) ? data.items : [];
    const delegated: unknown[] = Array.isArray(data.delegated_items) ? data.delegated_items : [];
    const normalizedItems = items.map((plugin, index) =>
      normalizePluginItem(plugin as RawPlugin, index),
    );
    myDelegatedPlugins.value = delegated.map((plugin, index) =>
      normalizePluginItem(plugin as RawPlugin, index),
    );
    return { items: normalizedItems, delegated_items: myDelegatedPlugins.value };
  }

  async function loadMyPlugins(): Promise<Plugin[]> {
    const portfolio = await loadMyPluginPortfolio();
    return portfolio.items;
  }

  async function loadMyPluginGrants(): Promise<PluginManagementGrantsResponse> {
    const response = await fetch(`${apiBaseUrl}/v1/me/plugin-grants`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载协作授权失败"));
    return {
      outgoing: Array.isArray(data.outgoing) ? data.outgoing : [],
      incoming: Array.isArray(data.incoming) ? data.incoming : [],
    };
  }

  async function createPluginGrant(payload: {
    grantee_username: string;
    scope: PluginGrantScope;
    plugin_ids: string[];
    note?: string;
  }): Promise<PluginManagementGrant> {
    const response = await fetch(`${apiBaseUrl}/v1/me/plugin-grants`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "发起协作邀请失败"));
    return data as PluginManagementGrant;
  }

  async function updatePluginGrant(
    grantId: string,
    payload: { scope: PluginGrantScope; plugin_ids: string[] },
  ): Promise<PluginManagementGrant> {
    const response = await fetch(
      `${apiBaseUrl}/v1/me/plugin-grants/${encodeURIComponent(grantId)}`,
      {
        method: "PATCH",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "更新协作授权失败"));
    return data as PluginManagementGrant;
  }

  async function revokePluginGrant(grantId: string): Promise<PluginManagementGrant> {
    const response = await fetch(
      `${apiBaseUrl}/v1/me/plugin-grants/${encodeURIComponent(grantId)}`,
      {
        method: "DELETE",
        credentials: "include",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "撤销协作授权失败"));
    return data as PluginManagementGrant;
  }

  async function mutatePluginGrant(
    grantId: string,
    action: "accept" | "decline" | "leave",
    fallback: string,
  ): Promise<PluginManagementGrant> {
    const response = await fetch(
      `${apiBaseUrl}/v1/me/plugin-grants/${encodeURIComponent(grantId)}/${action}`,
      {
        method: "POST",
        credentials: "include",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, fallback));
    return data as PluginManagementGrant;
  }

  async function acceptPluginGrant(grantId: string): Promise<PluginManagementGrant> {
    return mutatePluginGrant(grantId, "accept", "接受协作邀请失败");
  }

  async function declinePluginGrant(grantId: string): Promise<PluginManagementGrant> {
    return mutatePluginGrant(grantId, "decline", "拒绝协作邀请失败");
  }

  async function leavePluginGrant(grantId: string): Promise<PluginManagementGrant> {
    return mutatePluginGrant(grantId, "leave", "退出协作失败");
  }

  async function loadDelegatedGrantRepositories(
    grantId: string,
  ): Promise<DelegatedGrantRepositoriesResponse> {
    const response = await fetch(
      `${apiBaseUrl}/v1/me/plugin-grants/${encodeURIComponent(grantId)}/repositories`,
      {
        credentials: "include",
        cache: "no-store",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载主号授权仓库失败"));
    const items: unknown[] = Array.isArray(data.items) ? data.items : [];
    return {
      items: items.map((item) => {
        const repo = item as Partial<GithubPluginRepository> & { repo_url?: string };
        return {
          id: String(repo.id ?? ""),
          name: String(repo.name ?? ""),
          full_name: String(repo.full_name ?? ""),
          repo: String(repo.repo || repo.repo_url || ""),
          owner: String(repo.owner ?? ""),
          owner_type: String(repo.owner_type || "User"),
          description: String(repo.description ?? ""),
          fork: repo.fork === true,
          submitted: repo.submitted === true,
          auth_source: "github_app" as const,
          installation_id: repo.installation_id ? String(repo.installation_id) : null,
        };
      }),
      has_github_app_installations: data.has_github_app_installations === true,
    };
  }

  async function loadMyApiKeys(): Promise<ApiKey[]> {
    const response = await fetch(`${apiBaseUrl}/v1/me/api-keys`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载访问密钥失败");
    return data.items || [];
  }

  async function createMyApiKey(
    payload: Record<string, unknown>,
  ): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/me/api-keys`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "生成访问密钥失败");
    return data;
  }

  async function deleteMyApiKey(keyId: number | string): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/me/api-keys/${encodeURIComponent(keyId)}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "删除访问密钥失败");
    return data;
  }

  async function uploadMyAvatar(file: File): Promise<User> {
    const epoch = authEpoch;
    const form = new FormData();
    form.append("file", file);
    const response = await fetch(`${apiBaseUrl}/v1/me/avatar`, {
      method: "POST",
      credentials: "include",
      body: form,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "上传头像失败");
    const receipt = parseAvatarResponse(data);
    if (!receipt) rejectInvalidReceipt();
    const parsed = receipt.user;
    if (epoch === authEpoch) void adoptCurrentUser(parsed);
    return parsed;
  }

  async function deleteMyAvatar(): Promise<User> {
    const epoch = authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/avatar`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "清除头像失败");
    const receipt = parseAvatarResponse(data);
    if (!receipt) rejectInvalidReceipt();
    const parsed = receipt.user;
    if (epoch === authEpoch) void adoptCurrentUser(parsed);
    return parsed;
  }

  function updatePluginInList(plugin: Plugin): void {
    const pluginId = plugin?.id;
    if (!pluginId) return;
    plugins.value = plugins.value.map((item) =>
      item.id === pluginId ? { ...item, ...normalizePluginItem(plugin, item.list_index) } : item,
    );
  }

  async function updatePluginMetadata(
    pluginId: number | string,
    payload: Partial<Plugin> & Record<string, unknown>,
  ): Promise<Plugin> {
    const response = await fetch(
      `${apiBaseUrl}/v1/plugins/${encodeURIComponent(String(pluginId))}`,
      {
        method: "PATCH",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "保存插件信息失败");
    updatePluginInList(data);
    return normalizePluginItem(data, 0);
  }

  async function updatePluginCdn(
    pluginId: number | string,
    enabled: boolean,
    whitelist?: boolean,
  ): Promise<Plugin> {
    const response = await fetch(
      `${apiBaseUrl}/v1/plugins/${encodeURIComponent(String(pluginId))}/cdn`,
      {
        method: "PATCH",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(whitelist === undefined ? { enabled } : { enabled, whitelist }),
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "更新 CDN 设置失败");
    if (data.id == null || String(data.id) !== String(pluginId)) {
      throw new Error("服务器未返回该插件的 CDN 设置，请刷新后核对");
    }
    if (data.cdn_enabled === false) data.download_url = "";
    updatePluginInList(data);
    return normalizePluginItem(data, 0);
  }

  async function requestPluginListing(pluginId: number | string): Promise<Plugin> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/request-list`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "申请上架失败");
    updatePluginInList(data);
    return normalizePluginItem(data, 0);
  }

  async function unlistOwnPlugin(
    pluginId: number | string,
    payload: Record<string, unknown> | null = null,
  ): Promise<Plugin> {
    const options: RequestInit = {
      method: "POST",
      credentials: "include",
    };
    if (payload && Object.keys(payload).length > 0) {
      options.headers = { "content-type": "application/json" };
      options.body = JSON.stringify(payload);
    }
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/unlist`, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "下架插件失败");
    updatePluginInList(data);
    return normalizePluginItem(data, 0);
  }

  function recordPluginView(pluginId: number | string): void {
    const id = String(pluginId || "").trim();
    if (!id) return;
    void fetch(`${apiBaseUrl}/v1/plugins/${encodeURIComponent(id)}/view`, {
      method: "POST",
      credentials: "include",
      keepalive: true,
    }).catch(() => {
      // Ignore view telemetry network failures.
    });
  }

  async function loadPluginDetail(pluginId: number | string): Promise<PluginDetail> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载插件详情失败");
    return data;
  }

  async function loadPluginByAuthor(username: string, name: string): Promise<PluginDetail> {
    const response = await fetch(
      `${apiBaseUrl}/v1/plugins/by-author/${encodeURIComponent(username)}/${encodeURIComponent(name)}`,
      {
        credentials: "include",
        cache: "no-store",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载插件详情失败");
    return data;
  }

  async function loadPluginReadme(
    pluginId: number | string,
    path = "",
    options: { refresh?: boolean } = {},
  ): Promise<Omit<PluginReadmeDocument, "context">> {
    const query = path ? `?path=${encodeURIComponent(path)}` : "";
    const suffix = options.refresh ? "/refresh" : "";
    const response = await fetch(
      `${apiBaseUrl}/v1/plugins/${encodeURIComponent(String(pluginId))}/readme${suffix}${query}`,
      {
        method: options.refresh ? "POST" : "GET",
        credentials: "include",
        cache: "no-store",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载 README 失败"));
    return data as Omit<PluginReadmeDocument, "context">;
  }

  async function loadPluginChangelog(
    pluginId: number | string,
    options: { refresh?: boolean } = {},
  ): Promise<PluginChangelogDocument> {
    const suffix = options.refresh ? "/refresh" : "";
    const response = await fetch(
      `${apiBaseUrl}/v1/plugins/${encodeURIComponent(String(pluginId))}/changelog${suffix}`,
      {
        method: options.refresh ? "POST" : "GET",
        credentials: "include",
        cache: "no-store",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载更新日志失败"));
    return data as PluginChangelogDocument;
  }

  async function loadPluginVersions(
    pluginId: number | string,
    options: { refresh?: boolean } = {},
  ): Promise<PluginVersionsResponse> {
    const suffix = options.refresh ? "/refresh" : "";
    const response = await fetch(
      `${apiBaseUrl}/v1/plugins/${encodeURIComponent(String(pluginId))}/versions${suffix}`,
      {
        method: options.refresh ? "POST" : "GET",
        credentials: "include",
        cache: "no-store",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载版本历史失败"));
    return data as PluginVersionsResponse;
  }

  async function likePlugin(pluginId: number | string): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/like`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "点赞失败");
    return data;
  }

  async function unlikePlugin(pluginId: number | string): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/unlike`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "取消点赞失败");
    return data;
  }

  async function addPluginComment(
    pluginId: number | string,
    payload: Record<string, unknown>,
  ): Promise<Comment> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/comments`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "评论失败");
    return data;
  }

  async function deletePluginComment(commentId: number | string): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/comments/${commentId}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "删除评论失败");
    return data;
  }

  async function likePluginComment(commentId: number | string): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/comments/${commentId}/like`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "点赞评论失败");
    return data;
  }

  async function unlikePluginComment(commentId: number | string): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/comments/${commentId}/unlike`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "取消评论点赞失败");
    return data;
  }

  async function updatePluginListing(
    pluginId: number | string,
    action: string,
    payload: Record<string, unknown> | null = null,
  ): Promise<Record<string, unknown>> {
    const options: RequestInit = {
      method: "POST",
      credentials: "include",
    };
    if (payload && Object.keys(payload).length > 0) {
      options.headers = { "content-type": "application/json" };
      options.body = JSON.stringify(payload);
    }
    const response = await fetch(`${apiBaseUrl}/v1/admin/plugins/${pluginId}/${action}`, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "更新插件状态失败");
    return data;
  }

  async function refreshPluginGithubMetadata(
    pluginId: number | string,
    payload: Record<string, unknown> | null = null,
  ): Promise<Record<string, unknown>> {
    const options: RequestInit = {
      method: "POST",
      credentials: "include",
    };
    if (payload && Object.keys(payload).length > 0) {
      options.headers = { "content-type": "application/json" };
      options.body = JSON.stringify(payload);
    }
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/refresh-github`, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "刷新 GitHub 数据失败");
    return data;
  }

  async function refreshAdminPluginGithubMetadata(
    pluginId: number | string,
    payload: Record<string, unknown> | null = null,
  ): Promise<Record<string, unknown>> {
    const options: RequestInit = {
      method: "POST",
      credentials: "include",
    };
    if (payload && Object.keys(payload).length > 0) {
      options.headers = { "content-type": "application/json" };
      options.body = JSON.stringify(payload);
    }
    const response = await fetch(
      `${apiBaseUrl}/v1/admin/plugins/${pluginId}/refresh-github`,
      options,
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "刷新 GitHub 数据失败");
    return data;
  }

  async function loadNotifications(
    options: PageOptions = {},
  ): Promise<PaginatedResult<AppNotification>> {
    const page = Number(options.page || 1);
    const requestedPageSize = Number(options.pageSize || 20);
    const params = new URLSearchParams({
      limit: String(requestedPageSize),
      offset: String(Math.max(0, page - 1) * requestedPageSize),
    });
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications?${params}`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载消息失败");
    const items: AppNotification[] = data.items || [];
    unreadNotificationCount.value = Number(
      data.unread_count ?? items.filter((item) => !item.read).length,
    );
    return {
      items,
      total: Number(data.total || 0),
      page,
      page_size: Number(data.limit || requestedPageSize),
      limit: Number(data.limit || requestedPageSize),
      offset: Number(data.offset || 0),
      unread_count: unreadNotificationCount.value,
    };
  }

  async function loadUnreadNotificationCount(): Promise<number> {
    const epoch = authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications/unread-count`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载未读消息失败");
    const count = Number(data.count || 0);
    if (epoch === authEpoch) unreadNotificationCount.value = count;
    return count;
  }

  async function markNotificationsRead(): Promise<number> {
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications/read`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "标记消息已读失败");
    unreadNotificationCount.value = 0;
    return data.updated || 0;
  }

  async function deleteNotification(notificationId: number | string): Promise<number> {
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications/${notificationId}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "删除消息失败");
    await loadUnreadNotificationCount().catch(() => {
      unreadNotificationCount.value = 0;
    });
    return Number(data.deleted || 0);
  }

  async function deleteNotifications(notificationIds: Array<number | string>): Promise<number> {
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications/delete`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ ids: notificationIds }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "删除消息失败");
    await loadUnreadNotificationCount().catch(() => {
      unreadNotificationCount.value = 0;
    });
    return Number(data.deleted || 0);
  }

  async function clearNotifications(): Promise<number> {
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "清空消息失败");
    unreadNotificationCount.value = 0;
    return Number(data.deleted || 0);
  }

  function apiErrorMessage(data: unknown, fallback: string): string {
    const payload = (data || {}) as Record<string, unknown>;
    for (const key of ["error", "detail", "message"]) {
      const value = payload[key];
      if (typeof value === "string" && value.trim()) return value;
      if (Array.isArray(value) && value.length) return JSON.stringify(value);
      if (value && typeof value === "object") return JSON.stringify(value);
    }
    return fallback;
  }

  async function saveSystemSettings(
    payload: Partial<SetupConfig>,
  ): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/admin/settings`, {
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
    const response = await fetch(`${apiBaseUrl}/v1/admin/settings/github-tokens/verify`, {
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
    const response = await fetch(`${apiBaseUrl}/v1/admin/settings/email/test`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "测试邮件发送失败"));
    return data;
  }

  async function publishAnnouncement(
    payload: Pick<Announcement, "title" | "body">,
  ): Promise<Announcement> {
    const response = await fetch(`${apiBaseUrl}/v1/core/announcements`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "发布公告失败"));
    announcementsMutationVersion += 1;
    announcements.value = [data, ...announcements.value];
    announcementsLoaded = true;
    return data;
  }

  async function updateAnnouncement(
    id: Announcement["id"],
    payload: Partial<Pick<Announcement, "title" | "body">> & { expected_updated_at?: string },
  ): Promise<Announcement> {
    const response = await fetch(`${apiBaseUrl}/v1/core/announcements/${id}`, {
      method: "PATCH",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "更新公告失败"));
    announcementsMutationVersion += 1;
    const index = announcements.value.findIndex((item) => String(item.id) === String(id));
    if (index >= 0) announcements.value.splice(index, 1, data);
    else announcements.value.unshift(data);
    announcementsLoaded = true;
    return data;
  }

  async function deleteAnnouncement(id: Announcement["id"]): Promise<void> {
    const response = await fetch(`${apiBaseUrl}/v1/core/announcements/${id}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok && response.status !== 404)
      throw new Error(apiErrorMessage(data, "删除公告失败"));
    announcementsMutationVersion += 1;
    announcements.value = announcements.value.filter((item) => String(item.id) !== String(id));
    announcementsLoaded = true;
  }

  async function uploadAnnouncementImage(file: File): Promise<AnnouncementImageUpload> {
    const formData = new FormData();
    formData.append("image", file);
    const response = await fetch(`${apiBaseUrl}/v1/core/announcements/images`, {
      method: "POST",
      credentials: "include",
      body: formData,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "上传图片失败"));
    return data as AnnouncementImageUpload;
  }

  async function uploadCommentImage(file: File): Promise<CommentImageUpload> {
    const formData = new FormData();
    formData.append("file", file);
    const response = await fetch(`${apiBaseUrl}/v1/comments/images`, {
      method: "POST",
      credentials: "include",
      body: formData,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "上传图片失败"));
    return data as CommentImageUpload;
  }

  function currentUserId(): string {
    return currentUser.value ? String(currentUser.value.id) : "";
  }

  function adoptCurrentUser(user: User): UserPreviewCacheEntry {
    if (currentUserId() !== String(user.id)) authEpoch += 1;
    currentUser.value = user;
    const entry = writeUserPreviewEntry(user);
    currentUserPreview.value = entry.preview;
    currentUserError.value = "";
    currentUserLoaded = true;
    return entry;
  }

  function notifyIdentityChangedAfterPreviewChange(previewChange: UserPreviewCacheEntry): void {
    if (previewChange.changed !== null) {
      if (!previewChange.changed) notifyIdentityChanged();
      return;
    }
    void previewChange.promise.then(
      (changed) => {
        if (changed === false) notifyIdentityChanged();
      },
      () => notifyIdentityChanged(),
    );
  }

  function refreshUnreadCount(): void {
    const epoch = authEpoch;
    void loadUnreadNotificationCount().catch(() => {
      if (epoch === authEpoch) unreadNotificationCount.value = 0;
    });
  }

  function staleIdentityConfirmation(): CurrentUserConfirmation {
    return {
      status: "unconfirmed",
      sessionEpoch: authEpoch,
      sessionUserId: currentUserId(),
    };
  }

  function confirmationMatchesCurrentSession(confirmation: CurrentUserConfirmation): boolean {
    if (confirmation.status === "superseded") return false;
    if (confirmation.sessionEpoch !== authEpoch || confirmation.sessionUserId !== currentUserId()) {
      return false;
    }
    if (confirmation.status === "user") {
      return currentUserId() === String(confirmation.user.id);
    }
    if (confirmation.status === "signed-out") return currentUserId() === "";
    return true;
  }

  function notifySupersededRequestWaiters(newSeq: number): void {
    for (const waiter of supersededRequestWaiters) {
      if (waiter.seq >= newSeq) continue;
      supersededRequestWaiters.delete(waiter);
      waiter.resolve({ status: "superseded", seq: waiter.seq });
    }
  }

  function createSupersededRequestWaiter(seq: number): {
    promise: Promise<CurrentUserConfirmation>;
    cancel: () => void;
  } {
    let waiter!: {
      seq: number;
      resolve: (result: CurrentUserConfirmation) => void;
    };
    const promise = new Promise<CurrentUserConfirmation>((resolve) => {
      waiter = { seq, resolve };
      supersededRequestWaiters.add(waiter);
    });
    return {
      promise,
      cancel: () => supersededRequestWaiters.delete(waiter),
    };
  }

  function rejectInvalidReceipt(): never {
    void confirmCurrentUserIdentity({ followSuperseded: true }).then((confirmation) => {
      if (confirmation.status === "user" || confirmation.status === "signed-out") {
        notifyIdentityChangedAfterPreviewChange(confirmation.previewChange);
      }
    });
    throw new Error("服务器返回异常，请刷新页面确认结果");
  }

  function requestCurrentUserIdentity(
    options: { force?: boolean; supersede?: boolean } = {},
  ): Promise<CurrentUserConfirmation> {
    const { force = false, supersede = false } = options;
    if (!supersede) {
      if (loadCurrentUserHandle) {
        if (loadCurrentUserHandle.epoch === authEpoch) return loadCurrentUserHandle.promise;
      } else if (currentUserLoaded && !force) {
        const user = currentUser.value;
        const cached: CurrentUserConfirmation = user
          ? {
              status: "user",
              user,
              previewChange: {
                preview: currentUserPreview.value,
                changed: true,
                promise: Promise.resolve(true),
              },
              sessionEpoch: authEpoch,
              sessionUserId: currentUserId(),
            }
          : {
              status: "signed-out",
              previewChange: { preview: null, changed: true, promise: Promise.resolve(true) },
              sessionEpoch: authEpoch,
              sessionUserId: currentUserId(),
            };
        return Promise.resolve(cached);
      }
    }
    const epoch = authEpoch;
    const seq = ++loadCurrentUserSeq;
    const superseded = (): CurrentUserConfirmation => ({ status: "superseded", seq });
    const remember = (result: CurrentUserConfirmation): CurrentUserConfirmation => {
      lastIdentityConfirmation = { seq, result };
      return result;
    };
    const request = (async (): Promise<CurrentUserConfirmation> => {
      const isCurrent = () => seq === loadCurrentUserSeq && epoch === authEpoch;
      try {
        const response = await fetch(`${apiBaseUrl}/v1/me`, { credentials: "include" });
        if (response.status === 401 || response.status === 403) {
          if (!isCurrent()) return superseded();
          const previewChange = clearLocalAuthState();
          return remember({
            status: "signed-out",
            previewChange,
            sessionEpoch: authEpoch,
            sessionUserId: currentUserId(),
          });
        }
        if (!response.ok) {
          if (!isCurrent()) return superseded();
          currentUserError.value = `验证登录状态失败（HTTP ${response.status}）`;
          return remember({
            status: "unconfirmed",
            sessionEpoch: authEpoch,
            sessionUserId: currentUserId(),
          });
        }
        let data: unknown = null;
        try {
          data = await response.json();
        } catch {
          // 非 JSON 正文按异常回执处理
        }
        if (!isCurrent()) return superseded();
        const user = parseUser(data);
        if (!user) {
          currentUserError.value = "服务器返回异常，请刷新页面确认结果";
          return remember({
            status: "unconfirmed",
            sessionEpoch: authEpoch,
            sessionUserId: currentUserId(),
          });
        }
        const previewChange = adoptCurrentUser(user);
        refreshUnreadCount();
        return remember({
          status: "user",
          user,
          previewChange,
          sessionEpoch: authEpoch,
          sessionUserId: currentUserId(),
        });
      } catch {
        if (!isCurrent()) return superseded();
        currentUserError.value = "网络异常，暂时无法验证登录状态";
        return remember({
          status: "unconfirmed",
          sessionEpoch: authEpoch,
          sessionUserId: currentUserId(),
        });
      }
    })();
    const tracked = (async (): Promise<CurrentUserConfirmation> => {
      try {
        return await request;
      } finally {
        if (loadCurrentUserHandle?.seq === seq) loadCurrentUserHandle = null;
      }
    })();
    loadCurrentUserHandle = { seq, epoch, promise: tracked };
    notifySupersededRequestWaiters(seq);
    return tracked;
  }

  async function loadCurrentUser(options: { force?: boolean } = {}): Promise<void> {
    await requestCurrentUserIdentity(options);
  }

  // 跟随期间最新的请求也可能再次被取代，所以循环等待直到出现最终结果，并用跳数上限防止异常循环。
  async function followSupersededConfirmation(
    supersededSeq: number,
  ): Promise<CurrentUserConfirmation> {
    let followedSeq = supersededSeq;
    for (let hop = 0; hop < MAX_SUPERSEDED_FOLLOW_HOPS; hop += 1) {
      const pending = loadCurrentUserHandle;
      if (!(pending && pending.seq > followedSeq)) {
        const settled = lastIdentityConfirmation;
        const latest = settled && settled.seq > followedSeq ? settled.result : null;
        if (!latest) break;
        return confirmationMatchesCurrentSession(latest) ? latest : staleIdentityConfirmation();
      }
      const waiter = createSupersededRequestWaiter(pending.seq);
      let result: CurrentUserConfirmation;
      try {
        result = await Promise.race([pending.promise, waiter.promise]);
      } finally {
        waiter.cancel();
      }
      if (result.status !== "superseded") {
        return confirmationMatchesCurrentSession(result) ? result : staleIdentityConfirmation();
      }
      followedSeq = result.seq;
    }
    return { status: "superseded", seq: followedSeq };
  }

  async function confirmCurrentUserIdentity(
    options: { followSuperseded?: boolean } = {},
  ): Promise<CurrentUserConfirmation> {
    if (!options.followSuperseded) {
      return requestCurrentUserIdentity({ force: true, supersede: true });
    }
    const firstPromise = requestCurrentUserIdentity({ force: true, supersede: true });
    const firstSeq = loadCurrentUserSeq;
    const waiter = createSupersededRequestWaiter(firstSeq);
    let first: CurrentUserConfirmation;
    try {
      first = await Promise.race([firstPromise, waiter.promise]);
    } finally {
      waiter.cancel();
    }
    if (first.status !== "superseded") {
      return confirmationMatchesCurrentSession(first) ? first : staleIdentityConfirmation();
    }
    return followSupersededConfirmation(first.seq);
  }

  function notifyIdentityChanged(): void {
    try {
      identitySyncChannel?.postMessage(null);
    } catch {
      // A closed or unavailable channel must not block the local identity update.
    }
  }

  async function finishSessionEnd(
    initialUserId: string,
    requestLoginEpoch: number,
  ): Promise<boolean> {
    if (currentUserId() === initialUserId && explicitLoginEpoch === requestLoginEpoch) {
      notifyIdentityChangedAfterPreviewChange(clearLocalAuthState());
      return true;
    }
    const confirmation = await confirmCurrentUserIdentity({ followSuperseded: true });
    if (confirmation.status !== "signed-out") return false;
    notifyIdentityChangedAfterPreviewChange(confirmation.previewChange);
    return true;
  }

  function syncIdentityFromOtherTab(): void {
    authEpoch += 1;
    currentUserPreview.value = readCachedUserPreview();
    void loadCurrentUser({ force: true });
  }

  function handleUserPreviewStorageEvent(event: StorageEvent): void {
    if (!isUserPreviewStorageEvent(event)) return;
    syncIdentityFromOtherTab();
  }

  function handleIdentitySyncMessage(): void {
    syncIdentityFromOtherTab();
  }

  if (typeof window !== "undefined") {
    window.addEventListener("storage", handleUserPreviewStorageEvent);
    if (typeof window.BroadcastChannel === "function") {
      try {
        identitySyncChannel = new window.BroadcastChannel(AUTH_SYNC_CHANNEL_NAME);
        identitySyncChannel.onmessage = handleIdentitySyncMessage;
      } catch {
        identitySyncChannel = null;
      }
    }
    onScopeDispose(() => {
      window.removeEventListener("storage", handleUserPreviewStorageEvent);
      if (identitySyncChannel) {
        identitySyncChannel.onmessage = null;
        identitySyncChannel.close();
        identitySyncChannel = null;
      }
    });
  }
  function loginWithOAuth(
    provider: OAuthProviderKey,
    destination?: unknown,
    options?: { trustDevice?: boolean },
  ): void {
    const params = new URLSearchParams();
    if (typeof destination === "string" && destination) {
      params.set("next", destination);
    }
    if (options?.trustDevice) {
      params.set("trust_device", "1");
    }
    const query = params.toString() ? `?${params.toString()}` : "";
    if (provider === "github") {
      window.location.href = `${apiBaseUrl}/v1/auth/github/login${query}`;
      return;
    }
    window.location.href = `${apiBaseUrl}/v1/auth/oauth/${encodeURIComponent(provider)}/login${query}`;
  }

  function loginWithGithub(destination?: unknown, options?: { trustDevice?: boolean }): void {
    loginWithOAuth("github", destination, options);
  }

  function installGithubApp(returnTo?: string): void {
    const params = new URLSearchParams();
    if (typeof returnTo === "string" && returnTo.trim()) {
      params.set("return_to", returnTo.trim());
    }
    const query = params.toString() ? `?${params.toString()}` : "";
    window.location.href = `${apiBaseUrl}/v1/auth/github-app/install${query}`;
  }

  async function loadGithubAppInstallations(): Promise<GithubAppInstallationsResponse> {
    const response = await fetch(`${apiBaseUrl}/v1/me/github-app/installations`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载 GitHub App 授权失败"));
    return {
      items: Array.isArray(data.items) ? data.items : [],
      repositories: Array.isArray(data.repositories) ? data.repositories : [],
    };
  }

  async function syncGithubAppInstallation(installationId: string): Promise<GithubAppInstallation> {
    const response = await fetch(
      `${apiBaseUrl}/v1/me/github-app/installations/${encodeURIComponent(installationId)}/sync`,
      {
        method: "POST",
        credentials: "include",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "同步 GitHub App 安装失败"));
    return data.installation as GithubAppInstallation;
  }

  async function unlinkGithubAppInstallation(
    installationId: string,
  ): Promise<GithubAppInstallation> {
    const response = await fetch(
      `${apiBaseUrl}/v1/me/github-app/installations/${encodeURIComponent(installationId)}`,
      {
        method: "DELETE",
        credentials: "include",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "解除 GitHub App 绑定失败"));
    return data.installation as GithubAppInstallation;
  }

  async function loginWithPassword(payload: {
    username: string;
    password: string;
    trust_device?: boolean;
  }): Promise<User> {
    return withAuthSessionLock(async () => {
      const epoch = authEpoch;
      const response = await fetch(`${apiBaseUrl}/v1/auth/internal/login`, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorMessage(data, "登录失败"));
      return applyAuthenticatedUser(data, epoch);
    });
  }

  async function applyAuthenticatedUser(payload: unknown, epoch: number): Promise<User> {
    const receipt = parseLoginResponse(payload);
    if (!receipt) rejectInvalidReceipt();
    const changedDuringLogin = epoch !== authEpoch;
    authEpoch += 1;
    explicitLoginEpoch += 1;
    if (!changedDuringLogin) {
      const previewChange = adoptCurrentUser(receipt.user);
      refreshUnreadCount();
      notifyIdentityChangedAfterPreviewChange(previewChange);
      return receipt.user;
    }
    const confirmed = await confirmCurrentUserIdentity({ followSuperseded: true });
    if (
      confirmed.status !== "user" ||
      String(confirmed.user.id) !== String(receipt.user.id) ||
      !confirmationMatchesCurrentSession(confirmed)
    ) {
      const message =
        confirmed.status === "unconfirmed" && currentUserError.value
          ? currentUserError.value
          : "登录状态已变化，请重新登录";
      throw new Error(message);
    }
    notifyIdentityChangedAfterPreviewChange(confirmed.previewChange);
    return confirmed.user;
  }

  async function registerWithEmailDirect(payload: {
    username: string;
    email: string;
    password: string;
    trust_device?: boolean;
  }): Promise<User> {
    return withAuthSessionLock(async () => {
      const epoch = authEpoch;
      const response = await fetch(`${apiBaseUrl}/v1/auth/email/register`, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok)
        throw Object.assign(new Error(apiErrorMessage(data, "注册失败")), { code: data.code });
      return applyAuthenticatedUser(data, epoch);
    });
  }

  async function requestEmailRegisterCode(payload: {
    username: string;
    email: string;
    password: string;
  }): Promise<{ registration_id: string; expires_in: number }> {
    const response = await fetch(`${apiBaseUrl}/v1/auth/email/register/request`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "发送验证码失败")), { code: data.code });
    return data;
  }

  async function verifyEmailRegisterCode(payload: {
    registration_id: string;
    code: string;
    trust_device?: boolean;
  }): Promise<User> {
    return withAuthSessionLock(async () => {
      const epoch = authEpoch;
      const response = await fetch(`${apiBaseUrl}/v1/auth/email/register/verify`, {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok)
        throw Object.assign(new Error(apiErrorMessage(data, "验证码校验失败")), {
          code: data.code,
        });
      return applyAuthenticatedUser(data, epoch);
    });
  }

  async function requestPasswordResetCode(payload: {
    email: string;
  }): Promise<{ reset_id: string; expires_in: number }> {
    const response = await fetch(`${apiBaseUrl}/v1/auth/email/password-reset/request`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "发送重置验证码失败")), {
        code: data.code,
      });
    return data;
  }

  async function verifyPasswordResetCode(payload: {
    reset_id: string;
    code: string;
    new_password: string;
  }): Promise<{ reset: true }> {
    const response = await fetch(`${apiBaseUrl}/v1/auth/email/password-reset/verify`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "密码重置失败")), { code: data.code });
    const receipt = parsePasswordResetVerifyResponse(data);
    if (!receipt) rejectInvalidReceipt();
    return receipt;
  }

  async function updateMyPassword(payload: {
    current_password?: string;
    new_password: string;
    email?: string;
  }): Promise<User> {
    const epoch = authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/password`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "更新密码失败")), { code: data.code });
    const receipt = parsePasswordChangeResponse(data);
    if (!receipt) rejectInvalidReceipt();
    if (epoch === authEpoch) void adoptCurrentUser(receipt.user);
    return receipt.user;
  }

  async function requestEmailChange(payload: {
    current_password: string;
    new_email: string;
  }): Promise<EmailChangeRequestResult> {
    const epoch = authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/email/change/request`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "修改邮箱失败")), { code: data.code });
    const receipt = parseEmailChangeRequestResponse(data);
    if (!receipt) rejectInvalidReceipt();
    if (receipt.completed && epoch === authEpoch) void adoptCurrentUser(receipt.user);
    return receipt;
  }

  async function verifyEmailChange(payload: { change_id: string; code: string }): Promise<User> {
    const epoch = authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/email/change/verify`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "验证新邮箱失败")), { code: data.code });
    const receipt = parseEmailChangeVerifyResponse(data);
    if (!receipt) rejectInvalidReceipt();
    if (epoch === authEpoch) void adoptCurrentUser(receipt.user);
    return receipt.user;
  }

  async function loadMyOAuthIdentities(): Promise<OAuthIdentityRecord[]> {
    const response = await fetch(`${apiBaseUrl}/v1/me/oauth-identities`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载 OAuth 绑定失败"));
    const receipt = parseOAuthIdentitiesResponse(data);
    if (!receipt) rejectInvalidReceipt();
    return receipt.items;
  }

  async function unbindMyOAuthIdentity(identityId: string): Promise<User> {
    const epoch = authEpoch;
    const response = await fetch(
      `${apiBaseUrl}/v1/me/oauth-identities/${encodeURIComponent(identityId)}`,
      {
        method: "DELETE",
        credentials: "include",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "解绑 OAuth 失败")), { code: data.code });
    const receipt = parseUnbindOAuthResponse(data);
    if (!receipt) rejectInvalidReceipt();
    if (epoch === authEpoch) void adoptCurrentUser(receipt.user);
    return receipt.user;
  }

  function clearLocalAuthState(): UserPreviewCacheEntry {
    currentUser.value = null;
    currentUserPreview.value = null;
    currentUserError.value = "";
    currentUserLoaded = true;
    unreadNotificationCount.value = 0;
    authEpoch += 1;
    return clearUserPreviewEntry();
  }

  async function loadMySessions(): Promise<UserSession[]> {
    const response = await fetch(`${apiBaseUrl}/v1/me/sessions`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(apiErrorMessage(data, "加载登录设备失败"));
    const receipt = parseSessionListResponse(data);
    if (!receipt) rejectInvalidReceipt();
    return receipt.items;
  }

  async function revokeMySession(
    sessionId: string,
  ): Promise<{ revoked: boolean; is_current: boolean } | null> {
    const initialUserId = currentUserId();
    return withAuthSessionLock(
      async () => {
        if (currentUserId() !== initialUserId) return null;
        const requestLoginEpoch = explicitLoginEpoch;
        const response = await fetch(
          `${apiBaseUrl}/v1/me/sessions/${encodeURIComponent(sessionId)}`,
          {
            method: "DELETE",
            credentials: "include",
          },
        );
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(apiErrorMessage(data, "下线设备失败"));
        const receipt = parseSessionRevokeResponse(data);
        if (!receipt) rejectInvalidReceipt();
        if (!receipt.is_current) return currentUserId() === initialUserId ? receipt : null;
        return (await finishSessionEnd(initialUserId, requestLoginEpoch)) ? receipt : null;
      },
      { ifAvailable: true },
    );
  }

  async function revokeOtherSessions(): Promise<{ revoked_count: number } | null> {
    const initialUserId = currentUserId();
    return withAuthSessionLock(async () => {
      if (!initialUserId || currentUserId() !== initialUserId) return null;
      const confirmed = await confirmCurrentUserIdentity({ followSuperseded: true });
      if (confirmed.status === "signed-out") return null;
      if (currentUserId() !== initialUserId) return null;
      if (confirmed.status !== "user") {
        throw new Error(currentUserError.value || "验证登录状态失败，请稍后重试");
      }
      const response = await fetch(`${apiBaseUrl}/v1/me/sessions/revoke-others`, {
        method: "POST",
        credentials: "include",
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorMessage(data, "注销其他设备失败"));
      const receipt = parseRevokeOthersResponse(data);
      if (!receipt) rejectInvalidReceipt();
      if (currentUserId() !== initialUserId) return null;
      return receipt;
    });
  }

  async function logout(options: { waitForLock?: boolean } = {}): Promise<void | false> {
    const initialUserId = currentUserId();
    return withAuthSessionLock(
      async () => {
        if (currentUserId() !== initialUserId) return false;
        // 等待锁期间其他标签页可能已换号而本页尚未刷新，所以获锁后先向服务端核对当前身份。
        if (options.waitForLock) {
          const confirmed = await confirmCurrentUserIdentity({ followSuperseded: true });
          if (confirmed.status === "signed-out") return false;
          if (currentUserId() !== initialUserId) return false;
          if (confirmed.status !== "user") {
            throw new Error(currentUserError.value || "验证登录状态失败，请稍后重试");
          }
        }
        const requestLoginEpoch = explicitLoginEpoch;
        const response = await fetch(`${apiBaseUrl}/v1/auth/logout`, {
          method: "POST",
          credentials: "include",
        });
        if (!response.ok) {
          const data = await response.json().catch(() => ({}));
          throw new Error(apiErrorMessage(data, "退出失败"));
        }
        return (await finishSessionEnd(initialUserId, requestLoginEpoch)) ? undefined : false;
      },
      { ifAvailable: !options.waitForLock },
    );
  }

  async function updateProfile(payload: Partial<User> & Record<string, unknown>): Promise<User> {
    const epoch = authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/profile`, {
      method: "PATCH",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || data.error || "更新失败");
    const parsed = parseUser(data);
    if (!parsed) rejectInvalidReceipt();
    if (epoch === authEpoch) void adoptCurrentUser(parsed);
    return parsed;
  }

  async function submitPlugin(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/submissions`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw Object.assign(new Error(data.error || "提交失败"), { code: data.code });
    if (data.id == null) throw new Error("服务器未返回提交结果，请刷新插件列表核对");
    return data;
  }

  async function fetchPluginSubmissionMetadata(
    repo: string,
    repositoryId = "",
    strict = false,
    ownerUserId = "",
  ): Promise<PluginSubmissionMetadataPreview> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/submissions/metadata-preview`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        repo,
        repository_id: repositoryId,
        strict,
        ...(ownerUserId ? { owner_user_id: ownerUserId } : {}),
      }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "仓库信息拉取失败")), {
        code: data.code,
      });
    return data as PluginSubmissionMetadataPreview;
  }

  async function loadGithubRepositories(page = 1): Promise<PluginRepositoriesResponse> {
    const response = await fetch(`${apiBaseUrl}/v1/me/github/repositories?page=${page}`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "仓库列表加载失败")), {
        code: data.code,
      });
    return {
      items: Array.isArray(data.items) ? data.items : [],
      next_page: typeof data.next_page === "number" ? data.next_page : null,
      restricted_organizations: Array.isArray(data.restricted_organizations)
        ? data.restricted_organizations.map(String)
        : [],
    };
  }

  async function loadProviderRepositories(
    provider: OAuthProviderKey,
    page = 1,
  ): Promise<PluginRepositoriesResponse> {
    if (provider === "github") {
      return loadGithubRepositories(page);
    }
    const response = await fetch(
      `${apiBaseUrl}/v1/me/git/${encodeURIComponent(provider)}/repositories?page=${page}`,
      {
        credentials: "include",
        cache: "no-store",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "仓库列表加载失败")), {
        code: data.code,
      });
    return {
      items: Array.isArray(data.items) ? data.items : [],
      next_page: typeof data.next_page === "number" ? data.next_page : null,
    };
  }

  function setSearchQuery(query: string): void {
    searchQuery.value = query;
  }

  function setSelectedCategory(category: string): void {
    selectedCategory.value = category || "all";
    currentPage.value = 1;
  }

  function setCurrentPage(page: number): void {
    currentPage.value = page;
  }

  function setSortBy(value: PluginSortBy): void {
    sortBy.value = value;
    if (value === "random") randomSeed.value = Math.random();
    currentPage.value = 1;
  }

  function setSortDirection(value: SortDirection): void {
    sortDirection.value = value === "asc" ? "asc" : "desc";
    currentPage.value = 1;
  }

  function resetPluginFilters(): void {
    cancelServerSearch();
    serverSearchSeq += 1;
    serverSearchQuery.value = "";
    serverSearchScores.value = null;
    isServerSearching.value = false;
    searchQuery.value = "";
    selectedCategory.value = "all";
    currentPage.value = 1;
    sortBy.value = "updated";
    sortDirection.value = "desc";
  }

  function refreshRandomOrder(): void {
    if (sortBy.value === "random") randomSeed.value = Math.random();
  }

  function triggerIrisAnimation(
    position: { x: number; y: number } | null = null,
    callback: (() => void) | null = null,
  ): void {
    irisMaskPosition.value = position || { x: window.innerWidth / 2, y: window.innerHeight / 2 };
    irisMaskActive.value = true;
    setTimeout(() => {
      if (callback) callback();
      setTimeout(() => {
        irisMaskActive.value = false;
      }, 400);
    }, 800);
  }

  return {
    plugins,
    myDelegatedPlugins,
    announcements,
    currentUser,
    currentUserPreview,
    currentUserError,
    unreadNotificationCount,
    setupStatus,
    siteConfig,
    searchQuery,
    selectedCategory,
    currentPage,
    pageSize,
    isDarkMode,
    themeMode,
    sortBy,
    sortDirection,
    isLoading,
    isServerSearching,
    randomSeed,
    apiBaseUrl,
    pluginSourceUrl,
    communityRepoUrl,
    irisMaskActive,
    irisMaskPosition,
    categoryOptions,
    filteredPlugins,
    totalPages,
    paginatedPlugins,
    initTheme,
    loadAnnouncements,
    loadSiteConfig,
    loadSetupStatus,
    loadAdminSetupStatus,
    loadPlugins,
    loadCurrentUser,
    loginWithGithub,
    loginWithOAuth,
    installGithubApp,
    loadGithubAppInstallations,
    syncGithubAppInstallation,
    unlinkGithubAppInstallation,
    loginWithPassword,
    registerWithEmailDirect,
    requestEmailRegisterCode,
    verifyEmailRegisterCode,
    requestPasswordResetCode,
    verifyPasswordResetCode,
    updateMyPassword,
    requestEmailChange,
    verifyEmailChange,
    loadMyOAuthIdentities,
    unbindMyOAuthIdentity,
    loadMySessions,
    revokeMySession,
    revokeOtherSessions,
    logout,
    updateProfile,
    saveSetupConfig,
    loadSystemSettings,
    loadAdminPlugins,
    loadAdminUsers,
    createInternalUser,
    updateAdminUserRole,
    muteAdminUser,
    unmuteAdminUser,
    deleteAdminUser,
    loadMyPlugins,
    loadMyPluginPortfolio,
    loadMyPluginGrants,
    createPluginGrant,
    updatePluginGrant,
    revokePluginGrant,
    acceptPluginGrant,
    declinePluginGrant,
    leavePluginGrant,
    loadDelegatedGrantRepositories,
    loadMyApiKeys,
    createMyApiKey,
    deleteMyApiKey,
    uploadMyAvatar,
    deleteMyAvatar,
    updatePluginMetadata,
    updatePluginCdn,
    requestPluginListing,
    unlistOwnPlugin,
    loadPluginDetail,
    loadPluginByAuthor,
    loadPluginReadme,
    loadPluginChangelog,
    loadPluginVersions,
    recordPluginView,
    likePlugin,
    unlikePlugin,
    addPluginComment,
    deletePluginComment,
    likePluginComment,
    unlikePluginComment,
    updatePluginListing,
    refreshPluginGithubMetadata,
    refreshAdminPluginGithubMetadata,
    loadNotifications,
    loadUnreadNotificationCount,
    markNotificationsRead,
    deleteNotification,
    deleteNotifications,
    clearNotifications,
    saveSystemSettings,
    verifySystemGithubToken,
    sendTestEmail,
    publishAnnouncement,
    updateAnnouncement,
    deleteAnnouncement,
    uploadAnnouncementImage,
    uploadCommentImage,
    submitPlugin,
    fetchPluginSubmissionMetadata,
    loadGithubRepositories,
    loadProviderRepositories,
    setSearchQuery,
    setSelectedCategory,
    setCurrentPage,
    setSortBy,
    setSortDirection,
    searchPluginsRemote,
    updatePluginInList,
    resetPluginFilters,
    setThemeMode,
    refreshRandomOrder,
    triggerIrisAnimation,
  };
});

export type { HelpSection };
