import { ref, shallowRef, computed, watch, toRef } from "vue";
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
  SortDirection,
  Submission,
  ThemeMode,
} from "@/types";
import { MAX_SEARCH_QUERY_LENGTH, quickSearchPlugins } from "@/utils/pluginSearch";
import { API_BASE_URL, BASE_URL, apiErrorMessage, normalizeBaseUrl } from "@/utils/apiConfig";
import { useSiteStore } from "./site";
import { useAuthStore } from "./auth";

const COMMUNITY_REPO_URL = String(import.meta.env.VITE_COMMUNITY_REPO_URL || "");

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

export const usePluginStore = defineStore("plugins", () => {
  const plugins = ref<Plugin[]>([]);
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
    const epoch = authStore.authEpoch;
    const response = await fetch(`${apiBaseUrl}/v1/me/notifications/unread-count`, {
      credentials: "include",
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "加载未读消息失败");
    const count = Number(data.count || 0);
    if (epoch === authStore.authEpoch) unreadNotificationCount.value = count;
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

  function refreshUnreadCount(): void {
    const epoch = authStore.authEpoch;
    void loadUnreadNotificationCount().catch(() => {
      if (epoch === authStore.authEpoch) unreadNotificationCount.value = 0;
    });
  }

  // 服务端确认身份或清除本地身份后刷新或清零未读数；同账号的资料更新不会触发请求。
  watch(
    () => authStore.identityConfirmationSeq,
    () => {
      if (!authStore.currentUser) {
        unreadNotificationCount.value = 0;
        return;
      }
      refreshUnreadCount();
    },
    { flush: "sync" },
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

    // 临时透传：调用方切换到 useAuthStore 后删除。
    currentUser: toRef(authStore, "currentUser"),
    currentUserPreview: toRef(authStore, "currentUserPreview"),
    currentUserError: toRef(authStore, "currentUserError"),
    loadCurrentUser: authStore.loadCurrentUser,
    loginWithGithub: authStore.loginWithGithub,
    loginWithOAuth: authStore.loginWithOAuth,
    loginWithPassword: authStore.loginWithPassword,
    registerWithEmailDirect: authStore.registerWithEmailDirect,
    requestEmailRegisterCode: authStore.requestEmailRegisterCode,
    verifyEmailRegisterCode: authStore.verifyEmailRegisterCode,
    requestPasswordResetCode: authStore.requestPasswordResetCode,
    verifyPasswordResetCode: authStore.verifyPasswordResetCode,
    updateMyPassword: authStore.updateMyPassword,
    requestEmailChange: authStore.requestEmailChange,
    verifyEmailChange: authStore.verifyEmailChange,
    loadMyOAuthIdentities: authStore.loadMyOAuthIdentities,
    unbindMyOAuthIdentity: authStore.unbindMyOAuthIdentity,
    loadMySessions: authStore.loadMySessions,
    revokeMySession: authStore.revokeMySession,
    revokeOtherSessions: authStore.revokeOtherSessions,
    logout: authStore.logout,
    updateProfile: authStore.updateProfile,
    uploadMyAvatar: authStore.uploadMyAvatar,
    deleteMyAvatar: authStore.deleteMyAvatar,
  };
});

export type { HelpSection };
