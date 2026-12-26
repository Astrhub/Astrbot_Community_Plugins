<script setup lang="ts">
import { computed, ref } from "vue";
import { NAlert, NButton, NEmpty, NIcon, NSpin, NTag, useMessage } from "naive-ui";
import {
  ChevronDownOutline,
  ChevronUpOutline,
  CloudDownloadOutline,
  CopyOutline,
  GitCommitOutline,
  OpenOutline,
  RefreshOutline,
} from "@vicons/ionicons5";
import { useExternalOpenConfirm } from "@/composables/useExternalOpenConfirm";
import type { PluginDetail, PluginVersionsResponse } from "@/types";
import { getGitProviderLabel } from "@/utils/github";
import { formatBytes, formatShortDate } from "@/utils/markdown";
import PluginMarkdownView from "./PluginMarkdownView.vue";

const props = withDefaults(
  defineProps<{
    plugin: PluginDetail;
    versions: PluginVersionsResponse | null;
    loading?: boolean;
    error?: string;
  }>(),
  {
    loading: false,
    error: "",
  },
);

const emit = defineEmits<{
  refresh: [];
  retry: [];
  openChangelog: [];
}>();

const message = useMessage();
const { confirmExternalOpen } = useExternalOpenConfirm();
const expandedNotes = ref<Record<string, boolean>>({});

const isZipHosted = computed(() => props.plugin.hosting_mode === "zip");
const repoProviderLabel = computed(() =>
  getGitProviderLabel(props.plugin.repo_provider || "github"),
);

const normalizeVer = (value: string): string => value.trim().replace(/^v/i, "").toLowerCase();

const currentSummary = computed(() => {
  if (props.versions?.current) return props.versions.current;
  const version = String(props.plugin.version || "").trim();
  const repoVersion = String(props.plugin.repo_version || version).trim();
  const publishedVersion = String(props.plugin.published_version || "").trim();
  return {
    version,
    repo_version: repoVersion,
    published_version: publishedVersion,
    cdn_enabled: Boolean(props.plugin.cdn_enabled),
    cdn_synced: Boolean(
      props.plugin.cdn_enabled &&
      publishedVersion &&
      normalizeVer(publishedVersion) === normalizeVer(repoVersion),
    ),
    download_url: String(props.plugin.download_url || ""),
    version_updated_at: String(props.plugin.version_updated_at || props.plugin.updated_at || ""),
    astrbot_version: String(props.plugin.astrbot_version || ""),
    support_platforms: Array.isArray(props.plugin.support_platforms)
      ? props.plugin.support_platforms
      : [],
  };
});

function formatVersionLabel(value: string): string {
  const clean = value.trim();
  if (!clean) return "未知";
  return clean.startsWith("v") || clean.startsWith("V") ? clean : `v${clean}`;
}

function toggleNotes(versionKey: string): void {
  expandedNotes.value = {
    ...expandedNotes.value,
    [versionKey]: !expandedNotes.value[versionKey],
  };
}

async function copySha(sha: string): Promise<void> {
  if (!sha) return;
  try {
    await navigator.clipboard.writeText(sha);
    message.success("已复制 SHA256");
  } catch {
    message.error("复制失败，请手动复制");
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
</script>

<template>
  <section class="versions-panel" aria-label="版本与兼容信息">
    <div class="current-version-card">
      <div class="current-version-card__header">
        <div class="current-version-card__identity">
          <h2>当前版本</h2>
          <span class="current-version-badge">
            {{ formatVersionLabel(currentSummary.version) }}
          </span>
          <n-tag size="small" type="success" :bordered="false">最新</n-tag>
          <n-tag v-if="currentSummary.cdn_enabled" size="small" type="info" :bordered="false">
            {{ currentSummary.cdn_synced ? "CDN 已同步" : "CDN 已启用" }}
          </n-tag>
        </div>
        <div class="current-version-card__actions">
          <span v-if="currentSummary.version_updated_at" class="current-version-updated">
            更新于 {{ formatShortDate(currentSummary.version_updated_at) }}
          </span>
          <n-button
            size="small"
            tertiary
            :loading="loading"
            data-testid="refresh-versions"
            @click="emit('refresh')"
          >
            <template #icon>
              <n-icon><refresh-outline /></n-icon>
            </template>
            刷新版本
          </n-button>
        </div>
      </div>

      <div class="current-version-compat">
        <div class="compat-item">
          <span class="compat-item__label">适用 AstrBot</span>
          <span class="compat-item__value">
            {{ currentSummary.astrbot_version || "未声明限制" }}
          </span>
        </div>
        <div class="compat-item">
          <span class="compat-item__label">支持平台</span>
          <span class="compat-item__value">
            {{
              currentSummary.support_platforms.length
                ? currentSummary.support_platforms.join("、")
                : "未声明限制"
            }}
          </span>
        </div>
      </div>

      <n-alert
        v-if="
          currentSummary.cdn_enabled &&
          currentSummary.repo_version &&
          currentSummary.published_version &&
          !currentSummary.cdn_synced
        "
        type="info"
        :bordered="false"
        class="cdn-mismatch-alert"
      >
        仓库最新版本为 {{ formatVersionLabel(currentSummary.repo_version) }}，当前社区源 CDN
        分发版本为
        {{ formatVersionLabel(currentSummary.published_version) }}（新版本审核发布后将自动同步）。
      </n-alert>
    </div>

    <div class="version-history-header">
      <h3>历史版本</h3>
      <span v-if="versions" class="version-history-count">共 {{ versions.total }} 个</span>
    </div>

    <div v-if="loading && !versions" class="versions-state">
      <n-spin size="medium">
        <template #description>正在加载版本历史...</template>
      </n-spin>
    </div>

    <div v-else-if="error && !versions" class="versions-state">
      <n-empty :description="error">
        <template #extra>
          <n-button size="small" @click="emit('retry')">重试</n-button>
        </template>
      </n-empty>
    </div>

    <template v-else-if="versions">
      <n-alert
        v-if="versions.releases_error"
        type="warning"
        :bordered="false"
        class="releases-error-alert"
      >
        <div class="releases-error-alert__body">
          <span>{{ versions.releases_error }}</span>
          <n-button size="tiny" tertiary @click="emit('refresh')">重试</n-button>
        </div>
      </n-alert>

      <div v-if="versions.items.length" class="version-list">
        <article
          v-for="(item, index) in versions.items"
          :key="`${item.version}-${item.cdn?.artifact_id || index}`"
          class="version-card"
        >
          <div class="version-card__top">
            <div class="version-card__main">
              <div class="version-card__title-row">
                <strong class="version-card__name">{{ formatVersionLabel(item.version) }}</strong>
                <n-tag v-if="item.is_current" size="small" type="success" :bordered="false">
                  最新
                </n-tag>
                <n-tag
                  v-if="item.sources.includes('cdn')"
                  size="small"
                  type="info"
                  :bordered="false"
                >
                  CDN
                </n-tag>
                <n-tag v-if="item.prerelease" size="small" type="warning" :bordered="false">
                  预发布
                </n-tag>
                <span
                  v-if="item.title && item.title !== item.version"
                  class="version-card__subtitle"
                >
                  {{ item.title }}
                </span>
              </div>

              <div class="version-card__meta">
                <time v-if="item.published_at">{{ formatShortDate(item.published_at) }}</time>
                <span v-if="item.cdn?.size_bytes">{{ formatBytes(item.cdn.size_bytes) }}</span>
                <span v-if="!isZipHosted && item.commit_sha" class="version-card__sha">
                  <n-icon :size="13"><git-commit-outline /></n-icon>
                  <code>{{ item.commit_sha.slice(0, 7) }}</code>
                </span>
                <button
                  v-if="item.cdn?.archive_sha256"
                  type="button"
                  class="sha-copy-button"
                  :title="`复制完整 SHA256：${item.cdn.archive_sha256}`"
                  @click="copySha(item.cdn.archive_sha256)"
                >
                  <span>SHA256: {{ item.cdn.archive_sha256.slice(0, 8) }}...</span>
                  <n-icon :size="12"><copy-outline /></n-icon>
                </button>
              </div>
            </div>

            <div class="version-card__actions">
              <n-button
                v-if="item.cdn?.download_url"
                size="small"
                type="primary"
                secondary
                tag="a"
                :href="item.cdn.download_url"
              >
                <template #icon>
                  <n-icon><cloud-download-outline /></n-icon>
                </template>
                下载 ZIP
              </n-button>
              <n-button
                v-if="!isZipHosted && item.release_url"
                size="small"
                tertiary
                tag="a"
                :href="item.release_url"
                target="_blank"
                rel="noopener noreferrer"
                @click="handleExternalLinkClick(item.release_url, $event)"
              >
                <template #icon>
                  <n-icon><open-outline /></n-icon>
                </template>
                查看 Release
              </n-button>
              <n-button
                v-if="item.release_notes"
                size="small"
                quaternary
                @click="toggleNotes(`${item.version}-${index}`)"
              >
                <template #icon>
                  <n-icon>
                    <chevron-up-outline v-if="expandedNotes[`${item.version}-${index}`]" />
                    <chevron-down-outline v-else />
                  </n-icon>
                </template>
                {{ expandedNotes[`${item.version}-${index}`] ? "收起更新说明" : "展开更新说明" }}
              </n-button>
            </div>
          </div>

          <div
            v-if="item.release_notes && expandedNotes[`${item.version}-${index}`]"
            class="version-card__notes"
          >
            <plugin-markdown-view :markdown="item.release_notes" :repo-url="plugin.repo || ''" />
          </div>
        </article>
      </div>

      <div v-else class="versions-empty">
        <n-empty description="暂未发现历史 Release 或站内 CDN 归档版本">
          <template #extra>
            <div class="versions-empty__actions">
              <n-button size="small" @click="emit('openChangelog')">查看更新日志</n-button>
              <n-button
                v-if="plugin.repo"
                size="small"
                secondary
                tag="a"
                :href="plugin.repo"
                target="_blank"
                rel="noopener noreferrer"
                @click="handleExternalLinkClick(plugin.repo, $event)"
              >
                前往 {{ repoProviderLabel }} 仓库
              </n-button>
            </div>
          </template>
        </n-empty>
      </div>
    </template>
  </section>
</template>

<style scoped>
.versions-panel {
  display: grid;
  gap: 18px;
  min-width: 0;
}

.current-version-card {
  padding: 18px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 8px;
  display: grid;
  gap: 14px;
}

.current-version-card__header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.current-version-card__identity {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.current-version-card__identity h2 {
  margin: 0;
  font-size: 16px;
  color: var(--text-primary);
}

.current-version-badge {
  font-family: var(--font-family-mono, monospace);
  font-size: 14px;
  font-weight: 700;
  color: var(--text-primary);
}

.current-version-card__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}

.current-version-updated {
  color: var(--text-tertiary);
  font-size: 12px;
}

.current-version-compat {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--border-base);
}

.compat-item {
  display: grid;
  gap: 4px;
}

.compat-item__label {
  color: var(--text-tertiary);
  font-size: 12px;
}

.compat-item__value {
  color: var(--text-primary);
  font-size: 13px;
  font-weight: 500;
  overflow-wrap: anywhere;
}

.cdn-mismatch-alert,
.releases-error-alert {
  font-size: 13px;
}

.releases-error-alert__body {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.version-history-header {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
}

.version-history-header h3 {
  margin: 0;
  font-size: 15px;
  color: var(--text-primary);
}

.version-history-count {
  color: var(--text-tertiary);
  font-size: 12px;
}

.versions-state,
.versions-empty {
  display: flex;
  justify-content: center;
  align-items: center;
  min-height: 180px;
}

.versions-empty__actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
}

.version-list {
  display: grid;
  gap: 12px;
}

.version-card {
  padding: 16px 18px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 8px;
  display: grid;
  gap: 12px;
}

.version-card__top {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}

.version-card__main {
  display: grid;
  gap: 6px;
  min-width: 0;
}

.version-card__title-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.version-card__name {
  font-size: 15px;
  color: var(--text-primary);
}

.version-card__subtitle {
  color: var(--text-secondary);
  font-size: 13px;
}

.version-card__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  color: var(--text-tertiary);
  font-size: 12px;
}

.version-card__sha {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.sha-copy-button {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--text-tertiary);
  font-size: 12px;
  font-family: var(--font-family-mono, monospace);
  cursor: pointer;
}

.sha-copy-button:hover {
  color: var(--primary-color);
}

.version-card__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.version-card__notes {
  padding-top: 12px;
  border-top: 1px solid var(--border-base);
}

@media (max-width: 640px) {
  .current-version-compat {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
