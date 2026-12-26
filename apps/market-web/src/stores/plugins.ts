import { ref, shallowRef, computed, watch } from "vue";
import { defineStore } from "pinia";
import type {
  Announcement,
  AnnouncementImageUpload,
  AdminUser,
  ApiKey,
  CreatedApiKey,
  AppNotification,
  Comment,
  CommentImageUpload,
  DelegatedGrantRepositoriesResponse,
  GithubAppInstallation,
  GithubAppInstallationsResponse,
  HelpSection,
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
  PluginReadmeResponse,
  PluginRepositoriesResponse,
  PluginSortBy,
  PluginSubmissionMetadataPreview,
  PluginVersionsResponse,
  SortDirection,
  ThemeMode,
} from "@/types";
import { MAX_SEARCH_QUERY_LENGTH, quickSearchPlugins } from "@/utils/pluginSearch";
import {
  API_BASE_URL,
  BASE_URL,
  apiErrorMessage,
  normalizeBaseUrl,
  withRetryAfter,
} from "@/utils/apiConfig";
import { useSiteStore } from "./site";
import { useAuthStore } from "./auth";
import {
  adminPluginSubmissionSchema,
  adminPluginSubmissionsResponseSchema,
  matchesMarketId,
  normalizePluginCategory,
  normalizePluginTags,
  parsePluginItem,
  parsePluginListResponse,
  parsePluginSearchResponse,
  parsePluginSubmissionMetadataPreview,
  parsePluginSubmissionReceipt,
  pluginPortfolioResponseSchema,
  requireMarketResponse,
  warnMarketResponse,
  PLUGIN_CATEGORY_VALUES,
} from "@/schemas/plugin";
import {
  zipDiagnosticsSchema,
  zipPrecheckReportSchema,
  zipSubmissionResultSchema,
  type ZipPrecheckIssue,
  type ZipPrecheckStructure,
} from "@/schemas/artifacts";
import {
  announcementDeleteSchema,
  announcementImageSchema,
  announcementListSchema,
  commentImageSchema,
  notificationCountSchema,
  notificationDeleteSchema,
  notificationListSchema,
  notificationReadSchema,
  requireAnnouncement,
} from "@/schemas/community";
import {
  pluginChangelogSchema,
  pluginReadmeResponseSchema,
  pluginVersionsSchema,
  requireAddCommentReceipt,
  requireAdminRefreshReceipt,
  requireCommentLikeReceipt,
  requireDeleteCommentReceipt,
  requirePluginDetail,
  requirePluginReceipt,
} from "@/schemas/pluginDetail";
import {
  adminUserDeleteSchema,
  adminUsersResponseSchema,
  requireAdminUser,
} from "@/schemas/adminUser";
import { apiKeyDeleteSchema, apiKeysResponseSchema, createdApiKeySchema } from "@/schemas/apiKey";
import { pluginRepositoriesResponseSchema } from "@/schemas/gitRepository";
import {
  githubAppInstallationsResponseSchema,
  requireGithubAppInstallation,
} from "@/schemas/githubApp";
import {
  delegatedGrantRepositoriesResponseSchema,
  pluginManagementGrantsResponseSchema,
  requirePluginManagementGrant,
} from "@/schemas/pluginGrant";

export { normalizePluginCategory, normalizePluginTags, PLUGIN_CATEGORY_VALUES };

const COMMUNITY_REPO_URL = String(import.meta.env.VITE_COMMUNITY_REPO_URL || "");

const PLUGINS_LOAD_ERROR = "加载插件列表失败，请稍后重试";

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

export const PLUGIN_CATEGORY_OPTIONS: { label: string; value: PluginCategory }[] =
  PLUGIN_CATEGORY_VALUES.map((value) => ({
    label: PLUGIN_CATEGORY_LABELS[value],
    value,
  }));

export const getPluginCategoryLabel = (value: unknown): string => {
  const category = normalizePluginCategory(value);
  return PLUGIN_CATEGORY_LABELS[category] || category;
};

export const usePluginStore = defineStore("plugins", () => {
  const plugins = ref<Plugin[]>([]);
  const pluginsError = shallowRef("");
  const myDelegatedPlugins = shallowRef<Plugin[]>([]);
  const announcements = ref<Announcement[]>([]);
  const unreadNotificationCount = shallowRef(0);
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
  const siteStore = useSiteStore();
  const authStore = useAuthStore();
  watch(
    () => authStore.authEpoch,
    () => {
      myDelegatedPlugins.value = [];
    },
    { flush: "sync" },
  );
  const pluginSourceUrl = computed(() => {
    const origin = normalizeBaseUrl(siteStore.siteConfig.web_url) || BASE_URL;
    return `${origin}/plugins.json`;
  });
  const communityRepoUrl = COMMUNITY_REPO_URL;
  let mediaQuery: MediaQueryList | null = null;
  let pluginsLoaded = false;
  let announcementsLoaded = false;
  let announcementsMutationVersion = 0;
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
        const nextScores = parsePluginSearchResponse(data);
        if (!nextScores) {
          serverSearchQuery.value = "";
          serverSearchScores.value = null;
          return;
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

  function parsePluginItems(rawItems: unknown[], field: string, context: string): Plugin[] {
    const items: Plugin[] = [];
    const droppedPaths: string[] = [];
    for (const [index, rawItem] of rawItems.entries()) {
      const parsed = parsePluginItem(rawItem, items.length, true);
      if (parsed) items.push(parsed);
      else droppedPaths.push(`${field}.${index}`);
    }
    if (droppedPaths.length) warnMarketResponse(context, droppedPaths);
    return items;
  }

  function normalizePluginItem(plugin: unknown, index: number): Plugin {
    const parsed = parsePluginItem(plugin, index);
    if (!parsed) throw new Error("服务器返回的插件数据异常，请刷新后重试");
    return parsed;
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
        const parsed = parsePluginListResponse(data);
        if (!parsed) throw new Error("Invalid plugin list response");
        if (requestVersion === loadPluginsVersion) {
          plugins.value = parsed.items;
          pluginsLoaded = true;
          pluginsError.value = "";
        }
        return plugins.value;
      } catch (error) {
        console.error("Error loading plugins:", error);
        if (requestVersion === loadPluginsVersion) {
          pluginsLoaded = false;
          pluginsError.value = PLUGINS_LOAD_ERROR;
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
      const { items } = requireMarketResponse(announcementListSchema, data, "公告列表响应异常");
      if (mutationVersion === announcementsMutationVersion) {
        announcements.value = items;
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

  async function loadAdminPlugins(): Promise<Plugin[]> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/submissions`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "加载插件审核列表失败");
    const context = "插件审核列表响应异常";
    const { items } = requireMarketResponse(adminPluginSubmissionsResponseSchema, data, context);
    const normalized: Plugin[] = [];
    const droppedPaths: string[] = [];
    for (const [index, rawItem] of items.entries()) {
      const submission = adminPluginSubmissionSchema.safeParse(rawItem);
      if (!submission.success) {
        droppedPaths.push(`items.${index}`);
        continue;
      }
      const { payload, plugin_id, id, status } = submission.data;
      const parsed = parsePluginItem(
        {
          ...payload,
          id: plugin_id ?? payload?.id,
          submission_id: id,
          status: status || "pending",
        },
        normalized.length,
      );
      if (parsed) normalized.push(parsed);
      else droppedPaths.push(`items.${index}`);
    }
    if (droppedPaths.length) warnMarketResponse(context, droppedPaths);
    if (items.length > 0 && normalized.length === 0) throw new Error(context);
    return normalized;
  }

  async function loadAdminUsers(): Promise<AdminUser[]> {
    const response = await fetch(`${apiBaseUrl}/v1/admin/users`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "加载用户列表失败");
    return requireMarketResponse(adminUsersResponseSchema, data, "用户列表响应异常").items;
  }

  async function createInternalUser(payload: Record<string, unknown>): Promise<AdminUser> {
    const response = await fetch(`${apiBaseUrl}/v1/core/users`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "创建用户失败");
    return requireAdminUser(data);
  }

  async function updateAdminUserRole(userId: number | string, role: string): Promise<AdminUser> {
    const response = await fetch(`${apiBaseUrl}/v1/core/admins/${userId}`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ role }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "更新用户角色失败");
    return requireAdminUser(data, userId);
  }

  async function muteAdminUser(
    userId: number | string,
    payload: string | Record<string, unknown>,
  ): Promise<AdminUser> {
    const body = typeof payload === "string" ? { muted_until: payload } : payload;
    const response = await fetch(`${apiBaseUrl}/v1/admin/users/${userId}/mute`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "封禁用户失败");
    return requireAdminUser(data, userId);
  }

  async function unmuteAdminUser(userId: number | string): Promise<AdminUser> {
    const response = await fetch(`${apiBaseUrl}/v1/admin/users/${userId}/unmute`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "解除封禁失败");
    return requireAdminUser(data, userId);
  }

  async function deleteAdminUser(userId: number | string) {
    const response = await fetch(`${apiBaseUrl}/v1/core/users/${userId}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "删除用户失败");
    const message = "无法确认用户已删除，请刷新后核对";
    const receipt = requireMarketResponse(
      adminUserDeleteSchema
        .refine(({ id }) => id === undefined || matchesMarketId(id, userId), { path: ["id"] })
        .refine(({ user_id }) => user_id === undefined || matchesMarketId(user_id, userId), {
          path: ["user_id"],
        }),
      data,
      message,
    );
    if (!receipt.deleted) throw new Error(message);
    return receipt;
  }

  async function loadMyPluginPortfolio(): Promise<{
    items: Plugin[];
    delegated_items: Plugin[];
  }> {
    const epoch = authStore.authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/plugins`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "加载我的插件失败");
    const context = "我的插件列表响应异常";
    const portfolio = requireMarketResponse(pluginPortfolioResponseSchema, data, context);
    const { items, delegated_items } = portfolio;
    const normalizedItems = parsePluginItems(items, "items", context);
    if (items.length > 0 && normalizedItems.length === 0) throw new Error(context);
    if (epoch !== authStore.authEpoch) throw new Error("登录状态已变化，请重新加载插件列表");
    myDelegatedPlugins.value = parsePluginItems(delegated_items ?? [], "delegated_items", context);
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
    const message = "协作授权列表响应异常";
    return requireMarketResponse(pluginManagementGrantsResponseSchema, data, message);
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
    return requirePluginManagementGrant(data);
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
    return requirePluginManagementGrant(data, grantId);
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
    return requirePluginManagementGrant(data, grantId);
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
    return requirePluginManagementGrant(data, grantId);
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
    return requireMarketResponse(
      delegatedGrantRepositoriesResponseSchema,
      data,
      "主号授权仓库列表响应异常",
    );
  }

  async function loadMyApiKeys(): Promise<ApiKey[]> {
    const response = await fetch(`${apiBaseUrl}/v1/me/api-keys`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "加载访问密钥失败");
    return requireMarketResponse(apiKeysResponseSchema, data, "访问密钥列表响应异常").items;
  }

  async function createMyApiKey(payload: Record<string, unknown>): Promise<CreatedApiKey> {
    const response = await fetch(`${apiBaseUrl}/v1/me/api-keys`, {
      method: "POST",
      credentials: "include",
      cache: "no-store",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "生成访问密钥失败");
    return requireMarketResponse(
      createdApiKeySchema,
      data,
      "访问密钥生成结果无法确认，请刷新后核对",
    );
  }

  async function deleteMyApiKey(keyId: number | string) {
    const response = await fetch(`${apiBaseUrl}/v1/me/api-keys/${encodeURIComponent(keyId)}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data?.error || "删除访问密钥失败");
    return requireMarketResponse(
      apiKeyDeleteSchema
        .refine(({ id }) => id === undefined || matchesMarketId(id, keyId), { path: ["id"] })
        .refine(({ api_key_id }) => matchesMarketId(api_key_id ?? keyId, keyId), {
          path: ["api_key_id"],
        }),
      data,
      "访问密钥删除结果无法确认，请刷新后核对",
    );
  }

  function updatePluginInList(plugin: Plugin): void {
    const pluginId = plugin?.id;
    if (!pluginId) return;
    plugins.value = plugins.value.map((item) =>
      String(item.id) === String(pluginId)
        ? { ...item, ...normalizePluginItem(plugin, item.list_index) }
        : item,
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
    const plugin = requirePluginReceipt(data, pluginId, "服务器返回的插件信息异常，请刷新后核对");
    updatePluginInList(plugin);
    return plugin;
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
    if (!response.ok)
      throw new Error(withRetryAfter(response, apiErrorMessage(data, "更新 CDN 设置失败")));
    const plugin = requirePluginReceipt(
      data,
      pluginId,
      "服务器未返回该插件的 CDN 设置，请刷新后核对",
      true,
    );
    if (plugin.cdn_enabled === false) plugin.download_url = "";
    updatePluginInList(plugin);
    return plugin;
  }

  async function requestPluginListing(pluginId: number | string): Promise<Plugin> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/request-list`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "申请上架失败");
    const plugin = requirePluginReceipt(
      data,
      pluginId,
      "服务器返回的上架申请结果异常，请刷新后核对",
    );
    updatePluginInList(plugin);
    return plugin;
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
    const plugin = requirePluginReceipt(data, pluginId, "服务器返回的下架结果异常，请刷新后核对");
    updatePluginInList(plugin);
    return plugin;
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
    return requirePluginDetail(data, pluginId);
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
    return requirePluginDetail(data);
  }

  async function loadPluginReadme(
    pluginId: number | string,
    path = "",
    options: { refresh?: boolean } = {},
  ): Promise<PluginReadmeResponse> {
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
    return requireMarketResponse(pluginReadmeResponseSchema, data, "README 响应异常");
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
    return requireMarketResponse(pluginChangelogSchema, data, "更新日志响应异常");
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
    return requireMarketResponse(pluginVersionsSchema, data, "版本历史响应异常");
  }

  async function likePlugin(pluginId: number | string): Promise<PluginDetail> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/like`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "点赞失败");
    return requirePluginDetail(data, pluginId);
  }

  async function unlikePlugin(pluginId: number | string): Promise<PluginDetail> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/unlike`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "取消点赞失败");
    return requirePluginDetail(data, pluginId);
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
    return requireAddCommentReceipt(data, pluginId);
  }

  async function deletePluginComment(commentId: number | string): Promise<Comment> {
    const response = await fetch(`${apiBaseUrl}/v1/comments/${commentId}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "删除评论失败");
    return requireDeleteCommentReceipt(data, commentId);
  }

  async function likePluginComment(commentId: number | string) {
    const response = await fetch(`${apiBaseUrl}/v1/comments/${commentId}/like`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "点赞评论失败");
    return requireCommentLikeReceipt(data, commentId);
  }

  async function unlikePluginComment(commentId: number | string) {
    const response = await fetch(`${apiBaseUrl}/v1/comments/${commentId}/unlike`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "取消评论点赞失败");
    return requireCommentLikeReceipt(data, commentId);
  }

  async function updatePluginListing(
    pluginId: number | string,
    action: string,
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
    const response = await fetch(`${apiBaseUrl}/v1/admin/plugins/${pluginId}/${action}`, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "更新插件状态失败");
    return requirePluginReceipt(data, pluginId, "服务器返回的插件状态异常，请刷新后核对");
  }

  async function refreshPluginGithubMetadata(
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
    const response = await fetch(`${apiBaseUrl}/v1/plugins/${pluginId}/refresh-github`, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw new Error(withRetryAfter(response, apiErrorMessage(data, "刷新 GitHub 数据失败")));
    return requirePluginReceipt(data, pluginId, "服务器返回的插件元数据异常，请刷新后核对");
  }

  async function refreshAdminPluginGithubMetadata(
    pluginId: number | string,
    payload: Record<string, unknown> | null = null,
  ) {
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
    if (!response.ok)
      throw new Error(withRetryAfter(response, apiErrorMessage(data, "刷新 GitHub 数据失败")));
    return requireAdminRefreshReceipt(data, pluginId);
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
    const epoch = authStore.authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications?${params}`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载消息失败");
    const result = requireMarketResponse(notificationListSchema, data, "消息列表响应异常");
    if (epoch !== authStore.authEpoch) throw new Error("登录状态已变化，请重新加载消息");
    unreadNotificationCount.value = result.unread_count;
    return { ...result, page, page_size: result.limit };
  }

  async function loadUnreadNotificationCount(): Promise<number> {
    const epoch = authStore.authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications/unread-count`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载未读消息失败");
    const { count } = requireMarketResponse(notificationCountSchema, data, "未读消息数响应异常");
    if (epoch === authStore.authEpoch) unreadNotificationCount.value = count;
    return count;
  }

  async function markNotificationsRead(): Promise<number> {
    const epoch = authStore.authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications/read`, {
      method: "POST",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "标记消息已读失败");
    const { updated } = requireMarketResponse(notificationReadSchema, data, "标记已读回执异常");
    if (epoch === authStore.authEpoch) unreadNotificationCount.value = 0;
    return updated;
  }

  async function deleteNotification(notificationId: number | string): Promise<number> {
    const epoch = authStore.authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications/${notificationId}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "删除消息失败");
    const { deleted } = requireMarketResponse(notificationDeleteSchema, data, "删除消息回执异常");
    if (epoch === authStore.authEpoch) await refreshUnreadCount("删除消息后刷新未读数失败");
    return deleted;
  }

  async function deleteNotifications(notificationIds: Array<number | string>): Promise<number> {
    const epoch = authStore.authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications/delete`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ ids: notificationIds }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "删除消息失败");
    const { deleted } = requireMarketResponse(notificationDeleteSchema, data, "删除消息回执异常");
    if (epoch === authStore.authEpoch) await refreshUnreadCount("删除消息后刷新未读数失败");
    return deleted;
  }

  async function clearNotifications(): Promise<number> {
    const epoch = authStore.authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "清空消息失败");
    const { deleted } = requireMarketResponse(notificationDeleteSchema, data, "清空消息回执异常");
    if (epoch === authStore.authEpoch) unreadNotificationCount.value = 0;
    return deleted;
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
    const item = requireAnnouncement(data);
    announcementsMutationVersion += 1;
    announcements.value = [item, ...announcements.value];
    announcementsLoaded = true;
    return item;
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
    const updated = requireAnnouncement(data, id);
    announcementsMutationVersion += 1;
    const index = announcements.value.findIndex((item) => String(item.id) === String(id));
    if (index >= 0) announcements.value.splice(index, 1, updated);
    else announcements.value.unshift(updated);
    announcementsLoaded = true;
    return updated;
  }

  async function deleteAnnouncement(id: Announcement["id"]): Promise<void> {
    const response = await fetch(`${apiBaseUrl}/v1/core/announcements/${id}`, {
      method: "DELETE",
      credentials: "include",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok && response.status !== 404)
      throw new Error(apiErrorMessage(data, "删除公告失败"));
    if (response.ok) requireMarketResponse(announcementDeleteSchema, data, "删除公告回执异常");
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
    return requireMarketResponse(announcementImageSchema, data, "公告图片上传回执异常");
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
    return requireMarketResponse(commentImageSchema, data, "评论图片上传回执异常");
  }

  async function refreshUnreadCount(message: string): Promise<void> {
    const epoch = authStore.authEpoch;
    try {
      await loadUnreadNotificationCount();
    } catch {
      if (epoch === authStore.authEpoch) console.error(message);
    }
  }

  let notificationUserId: string | null = null;

  // 身份确认后刷新未读数，切换账号时先清除前一个账号的计数。
  watch(
    () => authStore.identityConfirmationSeq,
    (seq) => {
      if (seq === 0) return;
      const user = authStore.currentUser;
      const userId = user ? String(user.id) : null;
      if (userId === null || userId !== notificationUserId) {
        notificationUserId = userId;
        unreadNotificationCount.value = 0;
      }
      if (user) void refreshUnreadCount("确认身份后刷新未读数失败");
    },
    { flush: "sync", immediate: true },
  );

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
    return requireMarketResponse(
      githubAppInstallationsResponseSchema,
      data,
      "GitHub App 授权列表响应异常",
    );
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
    return requireGithubAppInstallation(data, installationId);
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
    return requireGithubAppInstallation(data, installationId);
  }

  async function precheckZipPackage(file: File, pluginId?: string) {
    const body = new FormData();
    body.set("file", file);
    if (pluginId) body.set("plugin_id", pluginId);
    const response = await fetch(`${apiBaseUrl}/v1/plugins/zip/precheck`, {
      method: "POST",
      credentials: "include",
      cache: "no-store",
      body,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = data && typeof data.detail === "object" ? data.detail : data;
      const diagnostics = zipDiagnosticsSchema.safeParse(detail);
      throw Object.assign(new Error(apiErrorMessage(data, "ZIP 预检失败")), {
        code: String(detail?.code || data?.code || ""),
        issues: diagnostics.data?.issues || ([] as ZipPrecheckIssue[]),
        structure: diagnostics.data?.structure as ZipPrecheckStructure | undefined,
      });
    }
    return requireMarketResponse(zipPrecheckReportSchema, data, "ZIP 预检响应异常");
  }

  async function submitZipPlugin(options: {
    file: File;
    category?: string;
    idempotencyKey: string;
  }) {
    if (
      !options.idempotencyKey ||
      options.idempotencyKey.length > 128 ||
      Array.from(options.idempotencyKey).some((character) => {
        const code = character.charCodeAt(0);
        return code < 32 || code === 127;
      })
    ) {
      throw new Error("idempotency_key 必须不超过 128 个字符且不能包含控制字符");
    }
    const body = new FormData();
    body.set("file", options.file);
    if (options.category) body.set("category", options.category);
    body.set("idempotency_key", options.idempotencyKey);
    const response = await fetch(`${apiBaseUrl}/v1/plugins/zip/submissions`, {
      method: "POST",
      credentials: "include",
      cache: "no-store",
      body,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = data && typeof data.detail === "object" ? data.detail : data;
      const diagnostics = zipDiagnosticsSchema.safeParse(detail);
      throw Object.assign(new Error(apiErrorMessage(data, "ZIP 提交失败")), {
        code: String(detail?.code || data?.code || ""),
        issues: diagnostics.data?.issues || ([] as ZipPrecheckIssue[]),
        structure: diagnostics.data?.structure as ZipPrecheckStructure | undefined,
      });
    }
    return requireMarketResponse(zipSubmissionResultSchema, data, "ZIP 提交结果异常");
  }

  async function submitPlugin(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
    const response = await fetch(`${apiBaseUrl}/v1/plugins/submissions`, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw Object.assign(new Error(withRetryAfter(response, apiErrorMessage(data, "提交失败"))), {
        code: data.code,
      });
    }
    const receipt = parsePluginSubmissionReceipt(data);
    if (!receipt) throw new Error("服务器未返回提交结果，请刷新插件列表核对");
    return receipt;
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
    const preview = parsePluginSubmissionMetadataPreview(data);
    if (!preview) throw new Error("服务器返回的元数据预览异常，请重试");
    return preview;
  }

  async function loadGithubRepositories(page = 1): Promise<PluginRepositoriesResponse> {
    return loadProviderRepositories("github", page);
  }

  async function loadProviderRepositories(
    provider: OAuthProviderKey,
    page = 1,
  ): Promise<PluginRepositoriesResponse> {
    const path = provider === "github" ? "github" : `git/${encodeURIComponent(provider)}`;
    const response = await fetch(`${apiBaseUrl}/v1/me/${path}/repositories?page=${page}`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok)
      throw Object.assign(new Error(apiErrorMessage(data, "仓库列表加载失败")), {
        code: data?.code,
      });
    const result = requireMarketResponse(
      pluginRepositoriesResponseSchema,
      data,
      "仓库列表响应异常",
    );
    return provider === "github"
      ? { ...result, restricted_organizations: result.restricted_organizations ?? [] }
      : result;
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
    pluginsError,
    myDelegatedPlugins,
    announcements,
    unreadNotificationCount,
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
    loadPlugins,
    installGithubApp,
    loadGithubAppInstallations,
    syncGithubAppInstallation,
    unlinkGithubAppInstallation,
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
    publishAnnouncement,
    updateAnnouncement,
    deleteAnnouncement,
    uploadAnnouncementImage,
    uploadCommentImage,
    precheckZipPackage,
    submitZipPlugin,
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
