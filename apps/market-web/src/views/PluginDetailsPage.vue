<script setup lang="ts">
import {
  computed,
  defineAsyncComponent,
  onMounted,
  onUnmounted,
  ref,
  shallowRef,
  watch,
  type Component,
} from "vue";
import { useRoute, useRouter, type RouteLocationRaw } from "vue-router";
import { storeToRefs } from "pinia";
import {
  NAlert,
  NButton,
  NCard,
  NIcon,
  NResult,
  NSpin,
  NTag,
  NTooltip,
  useDialog,
  useMessage,
} from "naive-ui";
import {
  ArrowBackOutline,
  BookOutline,
  ChatboxEllipsesOutline,
  ChatbubbleEllipsesOutline,
  CheckmarkOutline,
  ChevronDownOutline,
  ChevronUpOutline,
  CloudDownloadOutline,
  CopyOutline,
  GlobeOutline,
  HeartOutline,
  MailOutline,
  OpenOutline,
  PeopleOutline,
  PersonOutline,
  RefreshOutline,
  StarSharp,
} from "@vicons/ionicons5";
import { PLUGIN_CATEGORY_LABELS, usePluginStore } from "../stores/plugins";
import { useAuthStore } from "../stores/auth";
import { useSiteStore } from "../stores/site";
import type {
  Comment,
  PluginChangelogDocument,
  PluginDetail,
  PluginDetailTab,
  PluginVersionsResponse,
} from "../types";
import {
  detectGitProvider,
  getGitProviderLabel,
  isGithubRepoUrl,
  resolvePluginLogoUrl,
  setDefaultPluginLogo,
} from "../utils/github";
import { useSeo, useSeoContext } from "../composables/useSeo";
import { useExternalOpenConfirm } from "../composables/useExternalOpenConfirm";
import AppFooter from "../components/AppFooter.vue";
import AppHeader from "../components/AppHeader.vue";
import GitProviderIcon from "../components/GitProviderIcon.vue";
import PluginInstallDialog from "../components/plugin/PluginInstallDialog.vue";
import PluginReportForm from "../components/plugin/PluginReportForm.vue";
import { pluginDetailPath } from "../utils/pluginRoute";
import { resolvePluginCredits } from "../utils/pluginCredits";
import { formatShortDate } from "../utils/markdown";

const PluginDetails = defineAsyncComponent(() => import("../components/PluginDetails.vue"));
const PluginChangelogPanel = defineAsyncComponent(
  () => import("../components/plugin/PluginChangelogPanel.vue"),
);
const PluginVersionsPanel = defineAsyncComponent(
  () => import("../components/plugin/PluginVersionsPanel.vue"),
);
const PluginComment = defineAsyncComponent(() => import("../components/PluginComment.vue"));
const PluginMetadataRefreshModal = defineAsyncComponent(
  () => import("../components/plugin/PluginMetadataRefreshModal.vue"),
);

const VALID_TABS = new Set<PluginDetailTab>(["readme", "changelog", "versions", "comments"]);

const route = useRoute();
const router = useRouter();
const store = usePluginStore();
const siteStore = useSiteStore();
const authStore = useAuthStore();
const { currentUser } = storeToRefs(authStore);
const { siteConfig } = storeToRefs(siteStore);
const message = useMessage();
const dialog = useDialog();
const { confirmExternalOpen } = useExternalOpenConfirm();

const plugin = shallowRef<PluginDetail | null>(null);
const loading = shallowRef(true);
const notFound = shallowRef(false);
const liking = shallowRef(false);
const repoCopied = shallowRef(false);
const mobileInfoOpen = shallowRef(false);
const showRefreshModal = shallowRef(false);
const refreshingMetadata = shallowRef(false);

const readmeVisited = shallowRef(false);
const changelogData = ref<PluginChangelogDocument | null>(null);
const changelogLoading = shallowRef(false);
const changelogError = shallowRef("");
const versionsData = ref<PluginVersionsResponse | null>(null);
const versionsLoading = shallowRef(false);
const versionsError = shallowRef("");

const RELATED_LINK_ICONS: Record<string, Component> = {
  homepage: GlobeOutline,
  documentation: BookOutline,
  issues: ChatboxEllipsesOutline,
  community: PeopleOutline,
  author_homepage: PersonOutline,
};

const pluginName = computed(() => String(route.params.name || ""));
const pluginUsername = computed(() => String(route.params.username || ""));
const displayName = computed(() => plugin.value?.display_name || plugin.value?.name || "插件详情");
const description = computed(
  () => plugin.value?.desc || plugin.value?.short_desc || "查看 AstrBot 社区插件详情。",
);
const isZipHosted = computed(() => plugin.value?.hosting_mode === "zip");
const canonicalPath = computed(() =>
  plugin.value ? pluginDetailPath(plugin.value) || route.path : route.path,
);
const activeTab = computed<PluginDetailTab>(() => {
  const raw = String(route.query.tab || "")
    .trim()
    .toLowerCase();
  return VALID_TABS.has(raw as PluginDetailTab) ? (raw as PluginDetailTab) : "readme";
});
const categoryLabel = computed(() =>
  plugin.value ? PLUGIN_CATEGORY_LABELS[plugin.value.category] || "其他" : "其他",
);
const formattedVersion = computed(() => {
  const raw = String(plugin.value?.version || "").trim();
  if (!raw) return "未知";
  return raw.startsWith("v") || raw.startsWith("V") ? raw : `v${raw}`;
});
const formattedUpdatedAt = computed(() =>
  formatShortDate(plugin.value?.version_updated_at || plugin.value?.updated_at),
);
const supportPlatformsText = computed(() => {
  const platforms = plugin.value?.support_platforms;
  if (!Array.isArray(platforms) || platforms.length === 0) return "";
  return platforms
    .map((item) => String(item).trim())
    .filter(Boolean)
    .join("、");
});
const repoProvider = computed(
  () => plugin.value?.repo_provider || detectGitProvider(plugin.value?.repo) || "github",
);
const repoProviderLabel = computed(() => getGitProviderLabel(repoProvider.value));
const isGithubRepo = computed(() => isGithubRepoUrl(plugin.value?.repo));
const showDirectCloneVersionHint = computed(
  () =>
    !isZipHosted.value &&
    Boolean(plugin.value?.repo) &&
    !isGithubRepoUrl(plugin.value?.repo) &&
    plugin.value?.cdn_enabled !== true,
);
const likesEnabled = computed(() => Boolean(siteConfig.value.market?.likes_enabled));
const commentsEnabled = computed(() => Boolean(siteConfig.value.market?.comments_enabled));
const canManagePlugin = computed(() => {
  const user = currentUser.value;
  const current = plugin.value;
  if (!user || !current?.id) return false;
  if (["core_admin", "admin"].includes(String(user.role || ""))) return true;
  if (typeof current.can_manage === "boolean") return current.can_manage;
  const pluginOwnerUsername = String(current.owner_username || "")
    .trim()
    .toLowerCase();
  const userPublicUsername = String(user.public_username || "")
    .trim()
    .toLowerCase();
  const pluginGithubLogin = String(current.owner_github_login || "")
    .trim()
    .toLowerCase();
  const userGithubLogin = String(user.github_login || "")
    .trim()
    .toLowerCase();
  return Boolean(
    (pluginOwnerUsername && userPublicUsername && pluginOwnerUsername === userPublicUsername) ||
    (pluginGithubLogin && userGithubLogin && pluginGithubLogin === userGithubLogin),
  );
});
const credits = computed(() => resolvePluginCredits(plugin.value || {}));
const relatedLinks = computed(() => {
  const items = credits.value.projectLinks.map((link) => ({
    ...link,
    icon: RELATED_LINK_ICONS[link.key] || GlobeOutline,
  }));
  if (credits.value.authorHomepageUrl) {
    items.push({
      key: "author_homepage",
      label: "作者主页",
      url: credits.value.authorHomepageUrl,
      icon: RELATED_LINK_ICONS.author_homepage,
    });
  }
  return items;
});
const metricItems = computed(() => [
  {
    key: "star",
    label: "星标数",
    value: plugin.value?.stars || 0,
    modifier: "plugin-metric--star",
    icon: StarSharp,
  },
  {
    key: "like",
    label: "喜欢数",
    value: plugin.value?.likes || 0,
    modifier: "plugin-metric--like",
    icon: HeartOutline,
  },
  {
    key: "comment",
    label: "评论数",
    value: plugin.value?.comments_count || 0,
    modifier: "plugin-metric--comment",
    icon: ChatbubbleEllipsesOutline,
    to: tabRoute("comments"),
  },
  {
    key: "download",
    label: "下载次数",
    value: plugin.value?.download_count || 0,
    modifier: "plugin-metric--download",
    icon: CloudDownloadOutline,
  },
]);
const { absoluteSiteUrl } = useSeoContext();
const jsonLd = computed(() => {
  if (!plugin.value) return null;
  const author: Record<string, unknown> = {
    "@type": "Person",
    name: credits.value.authorName || "AstrBot 社区开发者",
  };
  if (credits.value.authorGitUrl) {
    author.url = credits.value.authorGitUrl;
  }
  const data: Record<string, unknown> = {
    "@context": "https://schema.org",
    "@type": "SoftwareApplication",
    name: displayName.value,
    applicationCategory: "UtilitiesApplication",
    operatingSystem: "AstrBot",
    author,
    softwareVersion: plugin.value.version || undefined,
    description: description.value,
    dateModified:
      plugin.value.version_updated_at ||
      plugin.value.updated_at ||
      plugin.value.created_at ||
      undefined,
    url: absoluteSiteUrl(canonicalPath.value),
    interactionStatistic: [
      {
        "@type": "InteractionCounter",
        interactionType: "https://schema.org/LikeAction",
        userInteractionCount: plugin.value.likes || 0,
      },
      {
        "@type": "InteractionCounter",
        interactionType: "https://schema.org/CommentAction",
        userInteractionCount: plugin.value.comments_count || 0,
      },
      {
        "@type": "InteractionCounter",
        interactionType: "https://schema.org/DownloadAction",
        userInteractionCount: plugin.value.download_count || 0,
      },
    ],
  };
  if (credits.value.publisherHandle) {
    data.publisher = {
      "@type": "Person",
      name: credits.value.publisherHandle,
      url: absoluteSiteUrl(credits.value.publisherPath),
    };
  }
  return data;
});

useSeo({
  title: computed(() => {
    const ownerHandle = plugin.value?.owner_username || plugin.value?.owner_github_login;
    return ownerHandle ? `${displayName.value} · ${ownerHandle}` : displayName.value;
  }),
  description: computed(() => {
    const ownerHandle = plugin.value?.owner_username || plugin.value?.owner_github_login;
    return ownerHandle
      ? `${ownerHandle} 发布的 ${displayName.value}。${description.value}`
      : description.value;
  }),
  path: canonicalPath,
  type: "article",
  robots: computed(() => (notFound.value ? "noindex,nofollow" : "index,follow")),
  jsonLdId: "software-application-jsonld",
  jsonLd,
});

function tabRoute(tab: PluginDetailTab): RouteLocationRaw {
  return {
    path: canonicalPath.value,
    query: {
      ...route.query,
      tab: tab === "readme" ? undefined : tab,
    },
  };
}

let detailRequest = 0;
let changelogRequest = 0;
let versionsRequest = 0;

function resetTabStates(): void {
  changelogRequest += 1;
  versionsRequest += 1;
  readmeVisited.value = activeTab.value === "readme";
  changelogData.value = null;
  changelogLoading.value = false;
  changelogError.value = "";
  versionsData.value = null;
  versionsLoading.value = false;
  versionsError.value = "";
  mobileInfoOpen.value = false;
}

const PLUGIN_VIEW_DWELL_MS = 2000;
let viewTimer: ReturnType<typeof setTimeout> | null = null;
let reportedViewPluginId = "";

function clearViewTimer(): void {
  if (viewTimer !== null) {
    clearTimeout(viewTimer);
    viewTimer = null;
  }
}

function schedulePluginView(pluginId: string): void {
  const id = String(pluginId || "").trim();
  if (!id || reportedViewPluginId === id) return;
  clearViewTimer();
  if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
  viewTimer = setTimeout(() => {
    viewTimer = null;
    if (String(plugin.value?.id || "") !== id || reportedViewPluginId === id) return;
    if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
    reportedViewPluginId = id;
    store.recordPluginView(id);
  }, PLUGIN_VIEW_DWELL_MS);
}

function handleVisibilityChange(): void {
  if (typeof document === "undefined") return;
  if (document.visibilityState === "hidden") {
    clearViewTimer();
    return;
  }
  const activeId = String(plugin.value?.id || "").trim();
  if (activeId) schedulePluginView(activeId);
}

onMounted(() => {
  if (typeof document !== "undefined") {
    document.addEventListener("visibilitychange", handleVisibilityChange);
  }
});

onUnmounted(() => {
  clearViewTimer();
  if (typeof document !== "undefined") {
    document.removeEventListener("visibilitychange", handleVisibilityChange);
  }
});

watch(
  [pluginUsername, pluginName],
  async ([username, name]) => {
    const request = ++detailRequest;
    clearViewTimer();
    reportedViewPluginId = "";
    loading.value = true;
    notFound.value = false;
    plugin.value = null;
    resetTabStates();
    if (!username || !name) {
      notFound.value = true;
      loading.value = false;
      return;
    }
    try {
      const detail = await store.loadPluginByAuthor(username, name);
      if (request !== detailRequest) return;
      plugin.value = detail;
      schedulePluginView(String(detail.id || ""));
      const path = pluginDetailPath(detail);
      if (path && path !== route.path) {
        await router.replace({ path, query: route.query, hash: route.hash });
      }
    } catch {
      if (request === detailRequest) notFound.value = true;
    } finally {
      if (request === detailRequest) loading.value = false;
    }
  },
  { immediate: true },
);

watch(
  () => currentUser.value?.id,
  (nextId, prevId) => {
    if (nextId !== prevId && plugin.value?.id) {
      void reloadPluginDetail();
    }
  },
);

watch(
  [activeTab, () => plugin.value?.id],
  ([tab, pluginId]) => {
    if (!pluginId) return;
    if (tab === "readme") {
      readmeVisited.value = true;
      return;
    }
    if (tab === "changelog" && !changelogData.value && !changelogLoading.value) {
      void loadChangelog();
      return;
    }
    if (tab === "versions" && !versionsData.value && !versionsLoading.value) {
      void loadVersions();
    }
  },
  { immediate: true },
);

async function reloadPluginDetail(): Promise<void> {
  if (!plugin.value?.id) return;
  try {
    const detail = await store.loadPluginDetail(plugin.value.id);
    plugin.value = detail;
    store.updatePluginInList(detail);
  } catch (err) {
    message.error(err instanceof Error ? err.message : "刷新插件信息失败");
  }
}

async function loadChangelog(options: { refresh?: boolean } = {}): Promise<void> {
  if (!plugin.value?.id) return;
  const requestId = ++changelogRequest;
  const targetPluginId = plugin.value.id;
  changelogLoading.value = true;
  changelogError.value = "";
  try {
    const result = await store.loadPluginChangelog(targetPluginId, options);
    if (requestId !== changelogRequest) return;
    changelogData.value = result;
    if (options.refresh) message.success("更新日志已刷新");
  } catch (err) {
    if (requestId !== changelogRequest) return;
    changelogError.value = err instanceof Error ? err.message : "加载更新日志失败";
  } finally {
    if (requestId === changelogRequest) changelogLoading.value = false;
  }
}

async function loadVersions(options: { refresh?: boolean } = {}): Promise<void> {
  if (!plugin.value?.id) return;
  const requestId = ++versionsRequest;
  const targetPluginId = plugin.value.id;
  versionsLoading.value = true;
  versionsError.value = "";
  try {
    const result = await store.loadPluginVersions(targetPluginId, options);
    if (requestId !== versionsRequest) return;
    versionsData.value = result;
    if (options.refresh) message.success("版本列表已刷新");
  } catch (err) {
    if (requestId !== versionsRequest) return;
    versionsError.value = err instanceof Error ? err.message : "加载版本历史失败";
  } finally {
    if (requestId === versionsRequest) versionsLoading.value = false;
  }
}

async function toggleLike(): Promise<void> {
  if (!plugin.value?.id) return;
  if (!currentUser.value) {
    message.warning("请先登录后再点赞");
    return;
  }
  liking.value = true;
  try {
    const updated = await (plugin.value.liked
      ? store.unlikePlugin(plugin.value.id)
      : store.likePlugin(plugin.value.id));
    plugin.value = { ...plugin.value, ...updated } as PluginDetail;
    store.updatePluginInList(plugin.value);
  } catch (error) {
    message.error(error instanceof Error ? error.message : "点赞操作失败");
  } finally {
    liking.value = false;
  }
}

async function copyRepoUrl(): Promise<void> {
  const repo = String(plugin.value?.repo || "").trim();
  if (!repo) return;
  try {
    await navigator.clipboard.writeText(repo);
    repoCopied.value = true;
    window.setTimeout(() => {
      repoCopied.value = false;
    }, 1600);
  } catch {
    message.error("复制失败，请手动复制");
  }
}

function handleRefreshMetadataClick(): void {
  if (!plugin.value?.id) return;
  if (isGithubRepo.value) {
    showRefreshModal.value = true;
    return;
  }
  void refreshDirectMetadata();
}

async function refreshDirectMetadata(): Promise<void> {
  if (!plugin.value?.id) return;
  refreshingMetadata.value = true;
  try {
    const updated = (await store.refreshPluginGithubMetadata(plugin.value.id, {
      github_token: "",
      save_token: false,
      refresh_interval_seconds: Number(currentUser.value?.github_refresh_interval_seconds || 3600),
    })) as PluginDetail;
    await handleMetadataRefreshed(updated);
    message.success(`${repoProviderLabel.value} 元数据已刷新`);
  } catch (err) {
    message.error(err instanceof Error ? err.message : "刷新失败，请确认对应平台授权仍有效");
  } finally {
    refreshingMetadata.value = false;
  }
}

async function handleMetadataRefreshed(updated: PluginDetail): Promise<void> {
  plugin.value = { ...plugin.value, ...updated } as PluginDetail;
  await reloadPluginDetail();
  changelogData.value = null;
  versionsData.value = null;
  if (activeTab.value === "changelog") void loadChangelog();
  if (activeTab.value === "versions") void loadVersions();
}

function handleExternalLinkClick(url: string | undefined, event: MouseEvent): void {
  if (!url) return;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
    return;
  }
  event.preventDefault();
  confirmExternalOpen(url);
}

function updatePlugin(updated: PluginDetail): void {
  plugin.value = updated;
}

async function submitComment(payload: {
  body: string;
  parent_id?: string | number | null;
  done?: () => void;
  fail?: () => void;
}): Promise<void> {
  if (!plugin.value?.id) return;
  try {
    await store.addPluginComment(plugin.value.id, payload);
    await reloadPluginDetail();
    message.success(payload.parent_id ? "回复已发布" : "评价已发布");
    payload.done?.();
  } catch (err) {
    message.error(err instanceof Error ? err.message : "发布失败");
    payload.fail?.();
  }
}

function deleteComment(comment: Comment): void {
  dialog.warning({
    title: "删除评论",
    content: "确认删除这条评论？",
    positiveText: "删除",
    negativeText: "取消",
    onPositiveClick: async () => {
      try {
        await store.deletePluginComment(comment.id);
        await reloadPluginDetail();
        message.success("评论已删除");
      } catch (err) {
        message.error(err instanceof Error ? err.message : "删除失败");
      }
    },
  });
}

const likingCommentIds = new Set<string>();

async function toggleCommentLike(payload: { comment: Comment; liked: boolean }): Promise<void> {
  const commentId = String(payload.comment.id || "");
  if (!commentId || likingCommentIds.has(commentId)) return;
  likingCommentIds.add(commentId);
  try {
    const updated = await (payload.liked
      ? store.likePluginComment(payload.comment.id)
      : store.unlikePluginComment(payload.comment.id));
    if (!plugin.value?.comments) return;
    plugin.value = {
      ...plugin.value,
      comments: plugin.value.comments.map((item) => {
        if (item.id !== updated.id) return item;
        return {
          ...item,
          ...updated,
          avatar_url: updated.avatar_url ?? item.avatar_url,
          floor: updated.floor ?? item.floor,
          is_admin: updated.is_admin ?? item.is_admin,
          is_plugin_author: updated.is_plugin_author ?? item.is_plugin_author,
        } as Comment;
      }),
    };
  } catch (err) {
    message.error(err instanceof Error ? err.message : "操作失败");
  } finally {
    likingCommentIds.delete(commentId);
  }
}
</script>

<template>
  <div class="plugin-page-shell">
    <app-header />
    <main class="plugin-page">
      <router-link class="back-link" to="/">
        <n-icon><arrow-back-outline /></n-icon>
        返回插件墙
      </router-link>

      <div v-if="loading" class="plugin-state"><n-spin size="large" /></div>
      <n-result v-else-if="notFound" status="404" description="该插件未上架、已下架或名称有误。">
        <h1 class="not-found-heading">插件不存在</h1>
        <template #footer><router-link to="/">浏览其他插件</router-link></template>
      </n-result>

      <div v-else-if="plugin" class="plugin-layout">
        <section class="plugin-hero" aria-labelledby="plugin-title">
          <div class="plugin-hero__main">
            <div class="plugin-hero__identity">
              <img
                class="plugin-hero__logo"
                :src="resolvePluginLogoUrl(plugin, store.apiBaseUrl)"
                :alt="`${displayName} 插件图标`"
                width="88"
                height="88"
                referrerpolicy="no-referrer"
                @error="setDefaultPluginLogo"
              />
              <div class="plugin-hero__copy">
                <div class="plugin-hero__badges">
                  <p class="plugin-kicker">AstrBot 社区插件</p>
                  <n-tag size="small" type="success" :bordered="false" class="plugin-version-pill">
                    <n-tag v-if="isZipHosted" size="small" type="warning" :bordered="false">
                      ZIP 托管
                    </n-tag>
                    {{ formattedVersion }}
                  </n-tag>
                  <n-tag v-if="plugin.cdn_enabled" size="small" type="info" :bordered="false">
                    CDN 加速
                  </n-tag>
                </div>
                <h1 id="plugin-title" class="plugin-hero__title">{{ displayName }}</h1>
                <p class="plugin-id">
                  {{ plugin.owner_username || plugin.owner_github_login }} / {{ plugin.name }}
                  <span v-if="formattedUpdatedAt"> · 更新于 {{ formattedUpdatedAt }}</span>
                </p>
              </div>
            </div>
            <p class="plugin-description">{{ description }}</p>
            <div v-if="plugin.tags?.length" class="plugin-tags">
              <n-tag v-for="tag in plugin.tags" :key="tag" size="small" :bordered="false">
                {{ tag }}
              </n-tag>
            </div>
          </div>

          <div class="plugin-hero__actions">
            <PluginInstallDialog
              :key="plugin.id"
              :plugin="plugin"
              :registry-url="store.pluginSourceUrl"
            />
            <div class="plugin-hero__secondary-actions">
              <n-button
                v-if="likesEnabled"
                secondary
                :type="plugin.liked ? 'primary' : 'default'"
                class="plugin-hero__like-button"
                :loading="liking"
                data-testid="hero-like-button"
                @click="toggleLike"
              >
                <template #icon>
                  <n-icon><heart-outline /></n-icon>
                </template>
                {{ plugin.liked ? "取消喜欢" : "喜欢" }} {{ plugin.likes || 0 }}
              </n-button>
              <span v-else class="sidebar-muted">点赞已关闭</span>

              <n-button
                v-if="!isZipHosted && plugin.repo"
                tag="a"
                :href="plugin.repo"
                target="_blank"
                rel="noopener noreferrer"
                secondary
                class="plugin-hero__repo-button"
                data-testid="hero-repo-button"
                @click="handleExternalLinkClick(plugin.repo, $event)"
              >
                <template #icon>
                  <git-provider-icon :provider="repoProvider" :size="16" />
                </template>
                查看 {{ repoProviderLabel }} 仓库
              </n-button>
            </div>

            <div class="plugin-hero__utility-actions">
              <n-button
                v-if="!isZipHosted && plugin.repo"
                tertiary
                size="small"
                class="plugin-hero__copy-repo"
                data-testid="hero-copy-repo"
                @click="copyRepoUrl"
              >
                <template #icon>
                  <n-icon>
                    <checkmark-outline v-if="repoCopied" />
                    <copy-outline v-else />
                  </n-icon>
                </template>
                {{ repoCopied ? "已复制" : "复制仓库地址" }}
              </n-button>

              <n-button
                v-if="canManagePlugin && !isZipHosted"
                tertiary
                size="small"
                :loading="refreshingMetadata"
                data-testid="refresh-metadata-button"
                @click="handleRefreshMetadataClick"
              >
                <template #icon>
                  <n-icon><refresh-outline /></n-icon>
                </template>
                刷新元数据
              </n-button>
              <PluginReportForm
                :key="`${plugin.id}:${currentUser?.id ?? ''}`"
                :plugin-id="plugin.id"
                :plugin-name="displayName"
                size="small"
              />
            </div>
          </div>
        </section>

        <nav class="plugin-tabs" aria-label="插件详情导航">
          <router-link
            :to="tabRoute('readme')"
            :class="['plugin-tab', { 'plugin-tab--active': activeTab === 'readme' }]"
            :aria-current="activeTab === 'readme' ? 'page' : undefined"
          >
            简介
          </router-link>
          <router-link
            :to="tabRoute('changelog')"
            :class="['plugin-tab', { 'plugin-tab--active': activeTab === 'changelog' }]"
            :aria-current="activeTab === 'changelog' ? 'page' : undefined"
          >
            更新日志
          </router-link>
          <router-link
            :to="tabRoute('versions')"
            :class="['plugin-tab', { 'plugin-tab--active': activeTab === 'versions' }]"
            :aria-current="activeTab === 'versions' ? 'page' : undefined"
          >
            <span>版本</span>
            <span v-if="versionsData && versionsData.total > 0" class="plugin-tab__count">
              {{ versionsData.total }}
            </span>
          </router-link>
          <router-link
            :to="tabRoute('comments')"
            :class="['plugin-tab', { 'plugin-tab--active': activeTab === 'comments' }]"
            :aria-current="activeTab === 'comments' ? 'page' : undefined"
          >
            <span>评价</span>
            <span class="plugin-tab__count">{{ plugin.comments_count || 0 }}</span>
          </router-link>
        </nav>

        <aside
          class="plugin-sidebar"
          :class="{ 'plugin-sidebar--mobile-open': mobileInfoOpen }"
          aria-label="插件信息"
        >
          <button
            type="button"
            class="mobile-info-toggle"
            :aria-expanded="String(mobileInfoOpen)"
            aria-controls="plugin-sidebar-panel"
            @click="mobileInfoOpen = !mobileInfoOpen"
          >
            <span class="mobile-info-toggle__title">插件信息与链接</span>
            <span class="mobile-info-toggle__summary">
              <span>{{ formattedVersion }} · {{ categoryLabel }}</span>
              <n-icon :size="16">
                <chevron-up-outline v-if="mobileInfoOpen" />
                <chevron-down-outline v-else />
              </n-icon>
            </span>
          </button>

          <div id="plugin-sidebar-panel" class="plugin-sidebar__panel">
            <n-card class="plugin-info-card" :bordered="false">
              <div class="plugin-metrics" aria-label="插件互动数据">
                <n-tooltip
                  v-for="item in metricItems"
                  :key="item.key"
                  trigger="hover"
                  placement="top"
                >
                  <template #trigger>
                    <router-link
                      v-if="item.to"
                      :to="item.to"
                      :class="['plugin-metric', item.modifier, 'plugin-metric--link']"
                      :aria-label="`${item.label}：${item.value}`"
                      :title="`${item.label}：${item.value}`"
                    >
                      <n-icon><component :is="item.icon" /></n-icon>
                      {{ item.value }}
                    </router-link>
                    <span
                      v-else
                      :class="['plugin-metric', item.modifier]"
                      :aria-label="`${item.label}：${item.value}`"
                      :title="`${item.label}：${item.value}`"
                    >
                      <n-icon><component :is="item.icon" /></n-icon>
                      {{ item.value }}
                    </span>
                  </template>
                  {{ item.label }}：{{ item.value }}
                </n-tooltip>
              </div>

              <dl class="plugin-facts">
                <div class="plugin-fact-row">
                  <dt class="plugin-fact-label">版本</dt>
                  <dd class="plugin-fact-value">
                    <router-link class="plugin-fact-link" :to="tabRoute('versions')">
                      {{ formattedVersion }}
                    </router-link>
                  </dd>
                </div>
                <div v-if="formattedUpdatedAt" class="plugin-fact-row">
                  <dt class="plugin-fact-label">更新时间</dt>
                  <dd class="plugin-fact-value">{{ formattedUpdatedAt }}</dd>
                </div>
                <div v-if="plugin.astrbot_version" class="plugin-fact-row">
                  <dt class="plugin-fact-label">适用版本</dt>
                  <dd class="plugin-fact-value">{{ plugin.astrbot_version }}</dd>
                </div>
                <div v-if="supportPlatformsText" class="plugin-fact-row">
                  <dt class="plugin-fact-label">支持平台</dt>
                  <dd class="plugin-fact-value">{{ supportPlatformsText }}</dd>
                </div>
                <div class="plugin-fact-row">
                  <dt class="plugin-fact-label">分类</dt>
                  <dd class="plugin-fact-value">{{ categoryLabel }}</dd>
                </div>
                <div v-if="credits.publisherHandle" class="plugin-fact-row">
                  <dt class="plugin-fact-label">发布者</dt>
                  <dd class="plugin-fact-value">
                    <router-link class="author-profile-link" :to="credits.publisherPath">
                      {{ credits.publisherHandle }}
                    </router-link>
                  </dd>
                </div>
                <div v-if="credits.authorName" class="plugin-fact-row">
                  <dt class="plugin-fact-label">作者</dt>
                  <dd class="plugin-fact-value">
                    <a
                      v-if="credits.authorGitUrl"
                      class="plugin-fact-link"
                      :href="credits.authorGitUrl"
                      rel="noopener noreferrer"
                      target="_blank"
                      @click="handleExternalLinkClick(credits.authorGitUrl, $event)"
                    >
                      <span>{{ credits.authorName }}</span>
                      <n-icon class="plugin-fact-icon" :size="12"><open-outline /></n-icon>
                    </a>
                    <span v-else class="plugin-fact-plain">{{ credits.authorName }}</span>
                  </dd>
                </div>
                <div v-if="credits.contributors.length" class="plugin-fact-row">
                  <dt class="plugin-fact-label">贡献者</dt>
                  <dd class="plugin-fact-value">
                    <template
                      v-for="(contributor, index) in credits.contributors"
                      :key="`${contributor.name}-${index}`"
                    >
                      <a
                        v-if="contributor.homepage"
                        class="plugin-fact-link"
                        :href="contributor.homepage"
                        rel="noopener noreferrer"
                        target="_blank"
                        @click="handleExternalLinkClick(contributor.homepage, $event)"
                      >
                        <span>{{ contributor.name }}</span>
                        <n-icon class="plugin-fact-icon" :size="12"><open-outline /></n-icon>
                      </a>
                      <a
                        v-else-if="contributor.email"
                        class="plugin-fact-link"
                        :href="`mailto:${contributor.email}`"
                      >
                        <span>{{ contributor.name }}</span>
                        <n-icon class="plugin-fact-icon" :size="12"><mail-outline /></n-icon>
                      </a>
                      <span v-else class="plugin-fact-plain">{{ contributor.name }}</span>
                      <span v-if="index < credits.contributors.length - 1" class="fact-separator"
                        >、</span
                      >
                    </template>
                  </dd>
                </div>
              </dl>

              <n-alert
                v-if="showDirectCloneVersionHint"
                type="info"
                :bordered="false"
                class="direct-clone-hint"
              >
                该插件托管于 {{ repoProviderLabel }} 且未启用社区源 CDN，直接从仓库安装需 AstrBot
                v4.27.0 及以上版本。
              </n-alert>

              <div v-if="relatedLinks.length" class="plugin-sidebar-section">
                <p class="sidebar-section-title">相关链接</p>
                <div
                  class="plugin-link-grid"
                  :class="{ 'plugin-link-grid--single': relatedLinks.length === 1 }"
                >
                  <a
                    v-for="link in relatedLinks"
                    :key="link.key"
                    class="plugin-link-button"
                    :href="link.url"
                    rel="noopener noreferrer"
                    target="_blank"
                    @click="handleExternalLinkClick(link.url, $event)"
                  >
                    <span class="plugin-link-button__label">
                      <n-icon :size="15"><component :is="link.icon" /></n-icon>
                      <span>{{ link.label }}</span>
                    </span>
                    <n-icon class="plugin-link-button__external" :size="13"
                      ><open-outline
                    /></n-icon>
                  </a>
                </div>
              </div>

              <div v-if="credits.fundingLinks.length" class="plugin-sidebar-section">
                <p class="sidebar-section-title">赞助</p>
                <div class="plugin-funding-list">
                  <a
                    v-for="link in credits.fundingLinks"
                    :key="link.key"
                    class="plugin-funding-link"
                    :href="link.url"
                    rel="noopener noreferrer"
                    target="_blank"
                    @click="handleExternalLinkClick(link.url, $event)"
                  >
                    <span>{{ link.label }}</span>
                    <n-icon :size="12"><open-outline /></n-icon>
                  </a>
                </div>
              </div>
            </n-card>
          </div>
        </aside>

        <section class="plugin-tab-body" :aria-label="`插件${activeTab}内容`">
          <div v-if="readmeVisited" v-show="activeTab === 'readme'">
            <plugin-details
              :key="plugin.id"
              embedded
              :show-comments="false"
              :show-heading="false"
              :plugin="plugin"
              @updated="updatePlugin"
            />
          </div>

          <plugin-changelog-panel
            v-if="activeTab === 'changelog'"
            :changelog="changelogData"
            :loading="changelogLoading"
            :error="changelogError"
            :repo-url="isZipHosted ? '' : plugin.repo || ''"
            :repo-provider="repoProvider"
            @refresh="loadChangelog({ refresh: true })"
            @retry="loadChangelog()"
          />

          <plugin-versions-panel
            v-if="activeTab === 'versions'"
            :plugin="plugin"
            :versions="versionsData"
            :loading="versionsLoading"
            :error="versionsError"
            @refresh="loadVersions({ refresh: true })"
            @retry="loadVersions()"
            @open-changelog="router.push(tabRoute('changelog'))"
          />

          <plugin-comment
            v-if="activeTab === 'comments'"
            class="plugin-comments-tab"
            :comments="plugin.comments || []"
            :comments-enabled="commentsEnabled"
            :likes-enabled="likesEnabled"
            @submit="submitComment"
            @delete="deleteComment"
            @like="toggleCommentLike"
          />
        </section>
      </div>

      <plugin-metadata-refresh-modal
        v-if="plugin && !isZipHosted"
        v-model:show="showRefreshModal"
        :plugin="plugin"
        @refreshed="handleMetadataRefreshed"
      />
    </main>
    <app-footer />
  </div>
</template>

<style scoped>
.author-profile-link,
.plugin-fact-link {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  color: var(--primary-color);
  text-decoration: none;
  transition: color 0.2s ease;
}

.author-profile-link:hover,
.author-profile-link:focus-visible,
.plugin-fact-link:hover,
.plugin-fact-link:focus-visible {
  color: var(--primary-hover);
  text-decoration: underline;
  text-underline-offset: 3px;
  outline: none;
}

.plugin-fact-icon {
  opacity: 0.78;
  flex-shrink: 0;
}

.plugin-fact-plain {
  color: var(--text-primary);
}

.fact-separator {
  color: var(--text-tertiary);
}

.plugin-page-shell {
  min-height: 100vh;
  color: var(--text-primary);
  background: var(--bg-base);
}

.plugin-page {
  width: min(1256px, calc(100% - 48px));
  margin: 0 auto;
  padding: 42px 0 36px;
}

.back-link {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--text-tertiary);
  font-size: 12px;
  text-decoration: none;
  margin-bottom: 24px;
}

.back-link:hover {
  color: var(--primary-color);
}

.plugin-state {
  min-height: 60vh;
  display: grid;
  place-items: center;
}

.plugin-layout {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(0, 1fr);
  grid-template-rows: auto auto 1fr;
  grid-template-areas:
    "hero hero"
    "tabs tabs"
    "body sidebar";
  column-gap: 40px;
  row-gap: 0;
  align-items: start;
}

.plugin-hero {
  grid-area: hero;
  min-width: 0;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 28px;
  padding-bottom: 22px;
}

.plugin-hero__main {
  min-width: 0;
  flex: 1;
}

.plugin-hero__identity {
  display: flex;
  align-items: center;
  gap: 18px;
}

.plugin-hero__logo {
  border-radius: 10px;
  object-fit: cover;
  border: 1px solid var(--border-base);
  background: var(--logo-bg);
  flex-shrink: 0;
}

.plugin-hero__copy {
  min-width: 0;
}

.plugin-hero__badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.plugin-version-pill {
  font-family: var(--font-family-mono, monospace);
}

.plugin-kicker,
.plugin-id {
  color: var(--text-tertiary);
  margin: 0;
  overflow-wrap: anywhere;
  font-size: 13px;
}

.plugin-hero__title {
  margin: 6px 0 4px;
  color: var(--text-primary);
  font-size: 32px;
  line-height: 1.2;
}

.plugin-description {
  margin: 16px 0 0;
  color: var(--text-secondary);
  font-size: 14px;
  line-height: 1.8;
}

.plugin-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 14px;
}

.plugin-hero__actions {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 8px;
  width: 268px;
  flex-shrink: 0;
}

.plugin-hero__secondary-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.plugin-hero__like-button {
  flex: 1 0 auto;
}

.plugin-hero__repo-button {
  flex: 1.25 1 auto;
}

.plugin-hero__utility-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding-top: 2px;
}

.plugin-hero__utility-actions > * {
  flex: 1 0 auto;
}

.plugin-tabs {
  grid-area: tabs;
  display: flex;
  align-items: center;
  gap: 28px;
  border-bottom: 1px solid var(--border-base);
  margin-bottom: 24px;
  overflow-x: auto;
  scrollbar-width: none;
}

.plugin-tabs::-webkit-scrollbar {
  display: none;
}

.plugin-tab {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 12px 2px;
  color: var(--text-secondary);
  font-size: 14px;
  font-weight: 500;
  text-decoration: none;
  white-space: nowrap;
  border-bottom: 2px solid transparent;
  margin-bottom: -1px;
  transition:
    color 0.2s ease,
    border-color 0.2s ease;
}

.plugin-tab:hover,
.plugin-tab:focus-visible {
  color: var(--primary-color);
  outline: none;
}

.plugin-tab--active {
  color: var(--primary-color);
  font-weight: 600;
  border-bottom-color: var(--primary-color);
}

.plugin-tab__count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  height: 18px;
  padding: 0 6px;
  border-radius: 999px;
  background: var(--bg-hover);
  color: var(--text-tertiary);
  font-size: 12px;
  font-weight: 600;
}

.plugin-tab--active .plugin-tab__count {
  background: var(--primary-light);
  color: var(--primary-color);
}

.plugin-tab-body {
  grid-area: body;
  min-width: 0;
}

.plugin-comments-tab.plugin-comments {
  margin-top: 0;
  padding-top: 0;
  border-top: 0;
}

.plugin-sidebar {
  grid-area: sidebar;
  position: sticky;
  top: 84px;
  min-width: 0;
}

.mobile-info-toggle {
  display: none;
}

.plugin-info-card {
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 8px;
  box-shadow: none;
}

.plugin-facts {
  display: grid;
  gap: 14px;
  margin: 0;
}

.plugin-fact-row {
  display: grid;
  grid-template-columns: 72px minmax(0, 1fr);
  gap: 12px;
  align-items: baseline;
}

.plugin-fact-label {
  color: var(--text-tertiary);
  font-size: 13px;
}

.plugin-fact-value {
  margin: 0;
  color: var(--text-primary);
  font-weight: 500;
  overflow-wrap: anywhere;
}

.plugin-metrics {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  margin: 0 0 18px;
  padding-bottom: 16px;
  border-bottom: 1px solid var(--border-base);
}

.plugin-metric {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-weight: 700;
}

.plugin-metric--link {
  text-decoration: none;
  border-radius: 4px;
}

.plugin-metric--link:hover,
.plugin-metric--link:focus-visible {
  text-decoration: underline;
  text-underline-offset: 3px;
  outline: none;
}

.plugin-metric--star {
  color: var(--metric-star);
}

.plugin-metric--like {
  color: var(--metric-like);
}

.plugin-metric--comment {
  color: var(--metric-comment);
}

.plugin-metric--download {
  color: var(--accent-teal);
}

.sidebar-muted {
  color: var(--text-tertiary);
  font-size: 13px;
  text-align: center;
}

.direct-clone-hint {
  margin-top: 16px;
  font-size: 12px;
}

.plugin-sidebar-section {
  margin-top: 18px;
  padding-top: 16px;
  border-top: 1px solid var(--border-base);
}

.sidebar-section-title {
  margin: 0 0 10px;
  color: var(--text-tertiary);
  font-size: 12px;
  font-weight: 600;
}

.plugin-link-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.plugin-link-grid--single {
  grid-template-columns: minmax(0, 1fr);
}

.plugin-link-button {
  min-width: 0;
  display: inline-flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 9px 11px;
  color: var(--text-primary);
  background: var(--bg-base);
  border: 1px solid var(--border-base);
  border-radius: 7px;
  font-size: 13px;
  font-weight: 500;
  text-decoration: none;
  transition:
    color 0.2s ease,
    border-color 0.2s ease,
    background-color 0.2s ease;
}

.plugin-link-button:hover,
.plugin-link-button:focus-visible {
  color: var(--primary-color);
  border-color: var(--primary-color);
  background: var(--primary-light);
  outline: none;
}

.plugin-link-button__label {
  min-width: 0;
  display: inline-flex;
  align-items: center;
  gap: 7px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.plugin-link-button__external {
  color: var(--text-tertiary);
  flex-shrink: 0;
  transition: color 0.2s ease;
}

.plugin-link-button:hover .plugin-link-button__external,
.plugin-link-button:focus-visible .plugin-link-button__external {
  color: var(--primary-color);
}

.plugin-funding-list {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.plugin-funding-link {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 10px;
  color: var(--text-secondary);
  background: var(--bg-hover);
  border: 1px solid var(--border-base);
  border-radius: 999px;
  font-size: 12px;
  font-weight: 500;
  text-decoration: none;
  transition:
    color 0.2s ease,
    border-color 0.2s ease,
    background-color 0.2s ease;
}

.plugin-funding-link:hover,
.plugin-funding-link:focus-visible {
  color: var(--primary-color);
  border-color: var(--primary-color);
  background: var(--primary-light);
  outline: none;
}

@media (max-width: 900px) {
  .plugin-layout {
    grid-template-columns: 1fr;
    grid-template-rows: auto;
    grid-template-areas:
      "hero"
      "sidebar"
      "tabs"
      "body";
    row-gap: 16px;
  }

  .plugin-hero {
    flex-direction: column;
    gap: 16px;
    padding-bottom: 4px;
  }

  .plugin-hero__actions {
    width: 100%;
    gap: 8px;
  }

  .plugin-hero__secondary-actions,
  .plugin-hero__utility-actions {
    width: 100%;
  }

  .plugin-hero__like-button,
  .plugin-hero__repo-button,
  .plugin-hero__utility-actions > * {
    flex: 0 1 auto;
  }

  .plugin-sidebar {
    position: static;
  }

  .mobile-info-toggle {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 12px 14px;
    border: 1px solid var(--border-base);
    border-radius: 8px;
    background: var(--bg-card);
    color: var(--text-primary);
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }

  .mobile-info-toggle__summary {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: var(--text-tertiary);
    font-weight: 500;
  }

  .plugin-sidebar__panel {
    display: none;
    margin-top: 10px;
  }

  .plugin-sidebar--mobile-open .plugin-sidebar__panel {
    display: block;
  }

  .plugin-tabs {
    margin-bottom: 6px;
    gap: 20px;
  }
}

@media (max-width: 640px) {
  .plugin-page {
    width: min(100% - 28px, 1256px);
    padding-top: 18px;
  }

  .plugin-hero__logo {
    width: 72px;
    height: 72px;
  }

  .plugin-hero__title {
    font-size: 26px;
  }

  .plugin-description {
    font-size: 15px;
  }

  .plugin-link-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
