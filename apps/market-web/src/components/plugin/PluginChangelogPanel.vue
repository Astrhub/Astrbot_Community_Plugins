<script setup lang="ts">
import { computed } from "vue";
import { NAlert, NButton, NEmpty, NIcon, NSpin, NTag } from "naive-ui";
import { OpenOutline, RefreshOutline } from "@vicons/ionicons5";
import { useExternalOpenConfirm } from "@/composables/useExternalOpenConfirm";
import type { PluginChangelogDocument } from "@/types";
import { getGitProviderLabel } from "@/utils/github";
import { formatDateTime, formatShortDate } from "@/utils/markdown";
import PluginMarkdownView from "./PluginMarkdownView.vue";

const props = withDefaults(
  defineProps<{
    changelog: PluginChangelogDocument | null;
    loading?: boolean;
    error?: string;
    repoUrl?: string;
    repoProvider?: string;
  }>(),
  {
    loading: false,
    error: "",
    repoUrl: "",
    repoProvider: "github",
  },
);

const emit = defineEmits<{
  refresh: [];
  retry: [];
}>();

const { confirmExternalOpen } = useExternalOpenConfirm();

const providerLabel = computed(() => getGitProviderLabel(props.repoProvider));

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
  <section class="changelog-panel" aria-label="更新日志">
    <div v-if="loading && !changelog" class="changelog-state">
      <n-spin size="medium">
        <template #description>正在加载更新日志...</template>
      </n-spin>
    </div>

    <div v-else-if="error && !changelog" class="changelog-state">
      <n-empty :description="error">
        <template #extra>
          <n-button size="small" @click="emit('retry')">重试</n-button>
        </template>
      </n-empty>
    </div>

    <template v-else-if="changelog">
      <div class="changelog-meta">
        <div class="changelog-meta__text">
          <n-tag
            v-if="changelog.source !== 'none'"
            size="small"
            :type="changelog.cached ? 'success' : 'info'"
            :bordered="false"
          >
            {{ changelog.cached ? "缓存命中" : "实时获取" }}
          </n-tag>
          <span v-if="changelog.source === 'file'" class="changelog-source-badge">
            来源：{{ changelog.file_path || "CHANGELOG.md" }}
          </span>
          <span v-else-if="changelog.source === 'releases'" class="changelog-source-badge">
            来源：{{ providerLabel }} Releases
          </span>
          <span v-if="changelog.fetched_at">
            {{ formatDateTime(changelog.fetched_at) }}
          </span>
        </div>
        <div class="changelog-meta__actions">
          <n-button
            size="small"
            tertiary
            :loading="loading"
            data-testid="refresh-changelog"
            @click="emit('refresh')"
          >
            <template #icon>
              <n-icon><refresh-outline /></n-icon>
            </template>
            刷新缓存
          </n-button>
          <n-button
            v-if="changelog.source_url || repoUrl"
            size="small"
            tertiary
            tag="a"
            :href="changelog.source_url || repoUrl"
            target="_blank"
            rel="noopener noreferrer"
            @click="handleExternalLinkClick(changelog.source_url || repoUrl, $event)"
          >
            <template #icon>
              <n-icon><open-outline /></n-icon>
            </template>
            在 {{ providerLabel }} 查看
          </n-button>
        </div>
      </div>

      <n-alert
        v-if="changelog.upstream_error"
        type="warning"
        :bordered="false"
        class="changelog-warning"
      >
        {{ changelog.upstream_error }}
      </n-alert>

      <plugin-markdown-view
        v-if="changelog.source === 'file'"
        :markdown="changelog.content"
        :repo-url="changelog.repo_url || repoUrl"
        :file-path="changelog.file_path"
      />

      <div v-else-if="changelog.source === 'releases'" class="release-notes-list">
        <article
          v-for="release in changelog.releases"
          :key="release.tag_name"
          class="release-note-card"
        >
          <header class="release-note-card__header">
            <div class="release-note-card__title">
              <h3>{{ release.name || release.tag_name }}</h3>
              <n-tag size="small" :bordered="false">{{ release.tag_name }}</n-tag>
              <n-tag v-if="release.prerelease" size="small" type="warning" :bordered="false">
                预发布
              </n-tag>
            </div>
            <div class="release-note-card__meta">
              <time v-if="release.published_at">{{ formatShortDate(release.published_at) }}</time>
              <a
                v-if="release.html_url"
                class="release-note-link"
                :href="release.html_url"
                target="_blank"
                rel="noopener noreferrer"
                @click="handleExternalLinkClick(release.html_url, $event)"
              >
                <span>查看 Release</span>
                <n-icon :size="13"><open-outline /></n-icon>
              </a>
            </div>
          </header>
          <plugin-markdown-view
            v-if="release.body"
            :markdown="release.body"
            :repo-url="changelog.repo_url || repoUrl"
          />
          <p v-else class="release-note-empty">该版本未填写更新说明。</p>
        </article>
      </div>

      <div v-else class="changelog-empty">
        <n-empty description="作者暂未提供 CHANGELOG.md 或 Release 更新说明">
          <template #extra>
            <div class="changelog-empty__actions">
              <n-button size="small" :loading="loading" @click="emit('refresh')">重新检查</n-button>
              <n-button
                v-if="repoUrl"
                size="small"
                secondary
                tag="a"
                :href="repoUrl"
                target="_blank"
                rel="noopener noreferrer"
                @click="handleExternalLinkClick(repoUrl, $event)"
              >
                前往 {{ providerLabel }} 仓库
              </n-button>
            </div>
          </template>
        </n-empty>
      </div>
    </template>
  </section>
</template>

<style scoped>
.changelog-panel {
  display: grid;
  gap: 16px;
  min-width: 0;
}

.changelog-state,
.changelog-empty {
  display: flex;
  justify-content: center;
  align-items: center;
  min-height: 220px;
}

.changelog-empty__actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 8px;
}

.changelog-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border-base);
}

.changelog-meta__text {
  min-width: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  color: var(--text-tertiary);
  font-size: 12px;
}

.changelog-source-badge {
  color: var(--text-secondary);
  font-weight: 500;
}

.changelog-meta__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.changelog-warning {
  font-size: 13px;
}

.release-notes-list {
  display: grid;
  gap: 16px;
}

.release-note-card {
  padding: 18px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 8px;
  display: grid;
  gap: 12px;
}

.release-note-card__header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border-base);
}

.release-note-card__title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.release-note-card__title h3 {
  margin: 0;
  font-size: 16px;
  color: var(--text-primary);
}

.release-note-card__meta {
  display: flex;
  align-items: center;
  gap: 12px;
  color: var(--text-tertiary);
  font-size: 12px;
}

.release-note-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--primary-color);
  text-decoration: none;
  font-weight: 500;
}

.release-note-link:hover {
  text-decoration: underline;
}

.release-note-empty {
  margin: 0;
  color: var(--text-tertiary);
  font-size: 13px;
}
</style>
