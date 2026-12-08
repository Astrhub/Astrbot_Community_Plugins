<script setup lang="ts">
import { computed, defineAsyncComponent, shallowRef, watch, type Component } from "vue";
import { useRoute, useRouter } from "vue-router";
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
  useMessage,
} from "naive-ui";
import {
  ArrowBackOutline,
  BookOutline,
  ChatboxEllipsesOutline,
  ChatbubbleEllipsesOutline,
  CloudDownloadOutline,
  GlobeOutline,
  HeartOutline,
  MailOutline,
  OpenOutline,
  PeopleOutline,
  PersonOutline,
  StarSharp,
} from "@vicons/ionicons5";
import { PLUGIN_CATEGORY_LABELS, usePluginStore } from "../stores/plugins";
import type { PluginDetail } from "../types";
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
import { pluginDetailPath } from "../utils/pluginRoute";
import { resolvePluginCredits } from "../utils/pluginCredits";

const PluginDetails = defineAsyncComponent(() => import("../components/PluginDetails.vue"));
const route = useRoute();
const router = useRouter();
const store = usePluginStore();
const { currentUser, siteConfig } = storeToRefs(store);
const message = useMessage();
const { confirmExternalOpen } = useExternalOpenConfirm();
const plugin = shallowRef<PluginDetail | null>(null);
const loading = shallowRef(true);
const notFound = shallowRef(false);
const liking = shallowRef(false);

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
const canonicalPath = computed(() =>
  plugin.value ? pluginDetailPath(plugin.value) || route.path : route.path,
);
const categoryLabel = computed(() =>
  plugin.value ? PLUGIN_CATEGORY_LABELS[plugin.value.category] || "其他" : "其他",
);
const repoProvider = computed(
  () => plugin.value?.repo_provider || detectGitProvider(plugin.value?.repo) || "github",
);
const repoProviderLabel = computed(() => getGitProviderLabel(repoProvider.value));
const showDirectCloneVersionHint = computed(
  () =>
    Boolean(plugin.value?.repo) &&
    !isGithubRepoUrl(plugin.value?.repo) &&
    plugin.value?.cdn_enabled !== true,
);
const likesEnabled = computed(() => Boolean(siteConfig.value.market?.likes_enabled));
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
    dateModified: plugin.value.updated_at || plugin.value.created_at || undefined,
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

let detailRequest = 0;
watch(
  [pluginUsername, pluginName],
  async ([username, name]) => {
    const request = ++detailRequest;
    loading.value = true;
    notFound.value = false;
    plugin.value = null;
    if (!username || !name) {
      notFound.value = true;
      loading.value = false;
      return;
    }
    try {
      const detail = await store.loadPluginByAuthor(username, name);
      if (request !== detailRequest) return;
      plugin.value = detail;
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
        <section class="plugin-intro" aria-labelledby="plugin-title">
          <div class="plugin-intro__identity">
            <img
              class="plugin-intro__logo"
              :src="resolvePluginLogoUrl(plugin, store.apiBaseUrl)"
              :alt="`${displayName} 插件图标`"
              width="88"
              height="88"
              referrerpolicy="no-referrer"
              @error="setDefaultPluginLogo"
            />
            <div class="plugin-intro__copy">
              <p class="plugin-kicker">AstrBot 社区插件</p>
              <h1 id="plugin-title" class="plugin-intro__title">{{ displayName }}</h1>
              <p class="plugin-id">
                {{ plugin.owner_username || plugin.owner_github_login }} / {{ plugin.name }}
              </p>
            </div>
          </div>
          <p class="plugin-description">{{ description }}</p>
          <div v-if="plugin.tags?.length" class="plugin-tags">
            <n-tag v-for="tag in plugin.tags" :key="tag" size="small" :bordered="false">
              {{ tag }}
            </n-tag>
          </div>
        </section>

        <aside class="plugin-sidebar" aria-label="插件信息">
          <n-card class="plugin-info-card" :bordered="false">
            <dl class="plugin-facts">
              <div class="plugin-fact-row">
                <dt class="plugin-fact-label">版本</dt>
                <dd class="plugin-fact-value">{{ plugin.version || "未知" }}</dd>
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

            <div class="plugin-metrics" aria-label="插件互动数据">
              <n-tooltip
                v-for="item in metricItems"
                :key="item.key"
                trigger="hover"
                placement="top"
              >
                <template #trigger>
                  <span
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

            <div class="plugin-sidebar-actions">
              <n-button v-if="likesEnabled" type="primary" :loading="liking" @click="toggleLike">
                <template #icon
                  ><n-icon><heart-outline /></n-icon
                ></template>
                {{ plugin.liked ? "取消喜欢" : "喜欢" }}
              </n-button>
              <span v-else class="sidebar-muted">点赞已关闭</span>
              <n-button
                v-if="plugin.repo"
                tag="a"
                :href="plugin.repo"
                target="_blank"
                rel="noopener noreferrer"
                secondary
                @click="handleExternalLinkClick(plugin.repo, $event)"
              >
                <template #icon>
                  <git-provider-icon :provider="repoProvider" :size="16" />
                </template>
                查看 {{ repoProviderLabel }} 仓库
              </n-button>
            </div>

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
                  <n-icon class="plugin-link-button__external" :size="13"><open-outline /></n-icon>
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
        </aside>

        <section class="plugin-readme-section" aria-label="README 与评论">
          <plugin-details embedded :plugin="plugin" @updated="updatePlugin" />
        </section>
      </div>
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
  padding: 42px 0 24px;
}

.back-link {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--text-tertiary);
  font-size: 12px;
  text-decoration: none;
  margin-bottom: 30px;
}

.plugin-state {
  min-height: 60vh;
  display: grid;
  place-items: center;
}

.plugin-layout {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(0, 1fr);
  grid-template-rows: auto 1fr;
  grid-template-areas:
    "intro sidebar"
    "body sidebar";
  column-gap: 46px;
  row-gap: 0;
  align-items: start;
}

.plugin-intro {
  grid-area: intro;
  min-width: 0;
  padding-bottom: 22px;
  border-bottom: 1px solid var(--border-base);
}

.plugin-intro__identity {
  display: flex;
  align-items: center;
  gap: 16px;
}

.plugin-intro__logo {
  border-radius: 8px;
  object-fit: cover;
  border: 1px solid var(--border-base);
  background: var(--logo-bg);
}

.plugin-intro__copy {
  min-width: 0;
}

.plugin-kicker,
.plugin-id {
  color: var(--text-tertiary);
  margin: 0;
  overflow-wrap: anywhere;
}

.plugin-intro__title {
  margin: 4px 0;
  color: var(--text-primary);
  font-size: 32px;
  line-height: 1.2;
}

.plugin-description {
  margin: 20px 0 0;
  color: var(--text-secondary);
  font-size: 14px;
  line-height: 1.8;
}

.plugin-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 18px;
}

.plugin-readme-section {
  grid-area: body;
  min-width: 0;
  padding-top: 24px;
}

.plugin-sidebar {
  grid-area: sidebar;
  position: sticky;
  top: 84px;
  min-width: 0;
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
  margin: 22px 0;
  padding: 16px 0;
  border-top: 1px solid var(--border-base);
  border-bottom: 1px solid var(--border-base);
}

.plugin-metric {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-weight: 700;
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

.plugin-sidebar-actions {
  display: grid;
  gap: 10px;
}

.sidebar-muted {
  color: var(--text-tertiary);
  font-size: 13px;
}

.direct-clone-hint {
  margin-top: 12px;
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
      "intro"
      "sidebar"
      "body";
    row-gap: 24px;
  }

  .plugin-sidebar {
    position: static;
  }

  .plugin-readme-section {
    padding-top: 0;
  }
}

@media (max-width: 640px) {
  .plugin-page {
    width: min(100% - 28px, 1256px);
    padding-top: 18px;
  }

  .plugin-intro__logo {
    width: 72px;
    height: 72px;
  }

  .plugin-intro__title {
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
