<script setup lang="ts">
import { computed } from "vue";
import { NButton, NEmpty, NSelect, NSpin } from "naive-ui";
import type { ArtifactQueueStatus, ArtifactRiskLevel, PluginArtifact } from "@/types/artifacts";
import { useArtifactStore } from "@/stores/artifacts";
import { REVIEW_STATUS_LABELS, RISK_LABELS } from "@/utils/artifacts";
import ReviewQueuePager from "./ReviewQueuePager.vue";
import ReviewVersionList from "./ReviewVersionList.vue";

const props = defineProps<{
  artifacts: PluginArtifact[];
  selectedId: string;
  statusFilter: ArtifactQueueStatus | "";
  page: number;
  riskFilter: ArtifactRiskLevel | "";
  loading: boolean;
  isAdmin: boolean;
}>();

defineEmits<{
  select: [artifactId: string];
  statusChange: [status: ArtifactQueueStatus | ""];
  changePage: [page: number];
  retry: [];
  riskChange: [risk: ArtifactRiskLevel | ""];
}>();

const store = useArtifactStore();
const statusOptions = computed(() => [
  { label: "全部状态", value: props.isAdmin ? "all" : "" },
  ...(props.isAdmin ? [{ label: "异常版本", value: "exceptions" }] : []),
  ...Object.entries(REVIEW_STATUS_LABELS).map(([value, label]) => ({ value, label })),
]);
const riskOptions = [
  { label: "全部风险", value: "" },
  ...Object.entries(RISK_LABELS).map(([value, label]) => ({ value, label })),
];
const emptyMessage = computed(() => {
  if (props.page > 1) return "本页没有匹配的插件";
  if (props.statusFilter === "pending_review" && !props.riskFilter) return "暂无待人工审查的版本";
  return "没有符合筛选条件的插件";
});

function toggleGroup(pluginId: string) {
  if (store.expandedGroupId === pluginId) store.closeGroup();
  else void store.loadGroupVersions(pluginId);
}
</script>

<template>
  <section class="review-sidebar" aria-label="Artifact 列表">
    <div class="review-sidebar__toolbar">
      <strong>{{ isAdmin ? "插件队列" : "我的版本" }}</strong>
      <div class="review-sidebar__filters">
        <NSelect
          size="small"
          :value="statusFilter"
          :options="statusOptions"
          aria-label="筛选审查状态"
          @update:value="$emit('statusChange', $event as ArtifactQueueStatus | '')"
        />
        <NSelect
          v-if="isAdmin"
          size="small"
          :value="riskFilter"
          :options="riskOptions"
          aria-label="筛选风险等级"
          @update:value="$emit('riskChange', ($event || '') as ArtifactRiskLevel | '')"
        />
      </div>
    </div>
    <div class="review-sidebar__scroll">
      <NSpin :show="loading">
        <template v-if="isAdmin">
          <p v-if="loading && !store.groups" class="review-sidebar__empty" role="status">
            正在加载插件队列…
          </p>
          <NEmpty
            v-if="store.groupError"
            class="review-sidebar__empty"
            :description="store.groupError"
          >
            <template #extra><NButton size="small" @click="$emit('retry')">重试</NButton></template>
          </NEmpty>
          <section v-for="group in store.groups?.items" :key="group.plugin_id" class="plugin-group">
            <button
              type="button"
              class="plugin-group__toggle"
              :aria-expanded="store.expandedGroupId === group.plugin_id"
              @click="toggleGroup(group.plugin_id)"
            >
              <strong>{{ group.plugin_name || group.plugin_id }}</strong>
              <span>{{ group.plugin_repo || group.plugin_id }}</span>
              <span>
                {{ group.version_count }} 个匹配版本 ·
                {{ store.expandedGroupId === group.plugin_id ? "收起" : "展开" }}
              </span>
            </button>
            <div v-if="store.expandedGroupId === group.plugin_id" class="plugin-group__versions">
              <p v-if="store.loadingVersions" role="status">正在加载版本…</p>
              <NEmpty v-else-if="store.versionError" :description="store.versionError">
                <template #extra>
                  <NButton
                    size="small"
                    @click="store.loadGroupVersions(group.plugin_id, store.versionPage)"
                  >
                    重试
                  </NButton>
                </template>
              </NEmpty>
              <ReviewVersionList
                v-else-if="store.groupVersions?.items.length"
                :artifacts="store.groupVersions.items"
                :selected-id="selectedId"
                grouped
                @select="$emit('select', $event)"
              />
              <p v-else>本页没有匹配的版本</p>
              <ReviewQueuePager
                label="版本"
                :page="store.versionPage"
                :has-more="store.groupVersions?.has_more ?? false"
                :loading="store.loadingVersions"
                @change="store.loadGroupVersions(group.plugin_id, $event)"
              />
            </div>
          </section>
          <NEmpty
            v-if="!loading && !store.groupError && !store.groups?.items.length"
            class="review-sidebar__empty"
            :description="emptyMessage"
          >
            <template v-if="statusFilter !== 'all'" #extra>
              <NButton size="small" @click="$emit('statusChange', 'all')">查看全部状态</NButton>
            </template>
          </NEmpty>
        </template>
        <ReviewVersionList
          v-else-if="artifacts.length"
          :artifacts="artifacts"
          :selected-id="selectedId"
          @select="$emit('select', $event)"
        />
        <NEmpty v-else class="review-sidebar__empty" description="暂无版本记录" />
      </NSpin>
    </div>
    <ReviewQueuePager
      v-if="isAdmin"
      label="插件"
      :page="page"
      :has-more="store.groups?.has_more ?? false"
      :loading="loading"
      @change="$emit('changePage', $event)"
    />
  </section>
</template>

<style scoped>
.review-sidebar {
  position: sticky;
  top: 72px;
  display: flex;
  height: calc(100dvh - 72px);
  flex-direction: column;
  overflow: hidden;
}

.review-sidebar__toolbar {
  display: grid;
  flex: none;
  gap: 10px;
  padding: 18px;
  border-bottom: 1px solid var(--border-base);
}

.review-sidebar__filters {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
  gap: 8px;
}

.review-sidebar__scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
}

.plugin-group__toggle {
  display: grid;
  width: 100%;
  gap: 4px;
  padding: 12px 18px;
  border: 0;
  border-bottom: 1px solid var(--border-base);
  background: transparent;
  color: var(--text-primary);
  text-align: left;
  overflow-wrap: anywhere;
  cursor: pointer;
}

.plugin-group__toggle:hover,
.plugin-group__toggle[aria-expanded="true"] {
  background: var(--hover-color);
}

.plugin-group__toggle span,
.plugin-group__versions p {
  color: var(--text-secondary);
  font-size: 12px;
}

.plugin-group__versions {
  padding-inline-start: 12px;
  border-inline-start: 2px solid var(--border-base);
}

.review-sidebar__empty {
  padding: 48px 16px;
}

@media (max-width: 860px) {
  .review-sidebar {
    position: static;
    height: 100%;
  }
}
</style>
