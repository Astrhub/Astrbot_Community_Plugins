<script setup lang="ts">
import { computed } from "vue";
import { NButton, NIcon, NLayoutHeader, NTag } from "naive-ui";
import { ArrowBack, RefreshOutline } from "@vicons/ionicons5";
import ThemeModeButton from "@/components/ThemeModeButton.vue";
import type { PluginArtifact } from "@/types/artifacts";

import type { ReviewMode } from "@/schemas/site";
import { REVIEW_MODE_LABELS } from "@/utils/reviewMode";
const props = defineProps<{
  isAdmin: boolean;
  itemCount: number | null;
  refreshing?: boolean;
  artifact: PluginArtifact | null;
  healthMode?: boolean;
  reviewMode?: ReviewMode;
  reportsMode?: boolean;
}>();

const title = computed(() => {
  if (props.reportsMode) return "插件举报";
  if (props.healthMode) return "审查健康";
  return props.isAdmin ? "版本审查队列" : "版本与发布";
});

const reviewModeLabel = computed(() =>
  props.reviewMode ? `审查：${REVIEW_MODE_LABELS[props.reviewMode]}` : "审查模式未设置",
);

defineEmits<{
  back: [];
  refresh: [];
}>();
</script>

<template>
  <NLayoutHeader class="workbench-header">
    <div class="workbench-header__left">
      <NButton quaternary circle aria-label="返回" @click="$emit('back')">
        <template #icon
          ><NIcon><ArrowBack /></NIcon
        ></template>
      </NButton>
      <div>
        <p class="workbench-header__eyebrow">插件工作台</p>
        <h1 class="workbench-header__title">{{ title }}</h1>
      </div>
      <NTag v-if="reviewMode && !reportsMode" size="small" type="info" :bordered="false">
        {{ reviewModeLabel }}
      </NTag>
      <NTag
        v-if="!healthMode && itemCount !== null"
        class="workbench-header__count"
        size="small"
        round
        :bordered="false"
      >
        {{
          reportsMode
            ? `共 ${itemCount} 条举报`
            : isAdmin
              ? `本页 ${itemCount} 个插件`
              : `${itemCount} 个版本`
        }}
      </NTag>
      <div v-if="artifact && !healthMode" class="workbench-header__context">
        <NTag size="small" type="info">候选 {{ artifact.version || "待解析" }}</NTag>
        <span :title="artifact.source_commit_sha || artifact.source_ref || ''">
          {{ artifact.source_type }} ·
          {{ (artifact.source_commit_sha || artifact.source_ref || "本地上传").slice(0, 12) }}
        </span>
        <span :title="artifact.policy_version_id || ''">
          policy {{ (artifact.policy_version_id || "未固定").slice(0, 12) }}
        </span>
        <span>仓库最新 {{ artifact.repo_version || "尚未同步" }}</span>
        <span>当前 CDN {{ artifact.published_version || "未发布" }}</span>
      </div>
    </div>
    <div class="workbench-header__actions">
      <RouterLink
        v-if="isAdmin"
        replace
        class="workbench-header__view-link"
        :to="{ name: 'PluginWorkbench', query: reportsMode ? {} : { view: 'reports' } }"
      >
        {{ reportsMode ? "版本审查队列" : "插件举报" }}
      </RouterLink>
      <NButton quaternary :loading="refreshing" @click="$emit('refresh')">
        <template #icon
          ><NIcon><RefreshOutline /></NIcon
        ></template>
        刷新
      </NButton>
      <ThemeModeButton circle />
    </div>
  </NLayoutHeader>
</template>

<style scoped>
.workbench-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-height: 72px;
  padding: 12px 20px;
  border-bottom: 1px solid var(--border-base);
  background: color-mix(in srgb, var(--card-color) 94%, transparent);
  backdrop-filter: blur(12px);
}

.workbench-header__left,
.workbench-header__actions {
  display: flex;
  align-items: center;
  gap: 12px;
}

.workbench-header__left {
  min-width: 0;
  flex: 1;
}

.workbench-header__actions {
  flex-shrink: 0;
}

.workbench-header__view-link {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 6px 12px;
  font-size: 13px;
  font-weight: 500;
  line-height: 1.2;
  color: var(--text-primary);
  background: var(--bg-base);
  border: 1px solid var(--border-base);
  border-radius: 7px;
  text-decoration: none;
  white-space: nowrap;
  transition:
    color 0.16s ease,
    border-color 0.16s ease,
    background-color 0.16s ease;
}

.workbench-header__view-link:hover {
  color: var(--primary-color);
  border-color: var(--primary-color);
  background: var(--primary-light);
}

.workbench-header__context {
  display: flex;
  min-width: 0;
  align-items: center;
  gap: 8px;
  color: var(--text-secondary);
  font-size: 12px;
  white-space: nowrap;
}

.workbench-header__context span {
  max-width: 150px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.workbench-header__eyebrow,
.workbench-header__title {
  margin: 0;
}

.workbench-header__eyebrow {
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.08em;
}

.workbench-header__title {
  color: var(--text-primary);
  font-size: 20px;
}

@media (max-width: 1080px) {
  .workbench-header__context span {
    display: none;
  }
}

@media (max-width: 640px) {
  .workbench-header {
    padding: 10px 12px;
  }

  .workbench-header__count {
    display: none;
  }

  .workbench-header__actions :deep(.n-button__content) {
    font-size: 0;
  }
}
</style>
