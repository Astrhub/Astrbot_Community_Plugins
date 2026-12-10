<script setup lang="ts">
import { computed, shallowRef, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { NAlert, NButton, NEmpty, NSpin } from "naive-ui";
import { useReviewSelection } from "@/composables/useReviewSelection";
import { usePluginStore } from "@/stores/plugins";
import {
  listPluginReports,
  reportErrorMessage,
  reportPageSize,
  type PluginReportPage,
} from "@/utils/pluginReportApi";
import { reportStatuses, type ReportStatus } from "@/utils/pluginReports";
import PluginReviewHeader from "./PluginReviewHeader.vue";
import PluginReportCard from "./PluginReportCard.vue";

const store = usePluginStore();
const route = useRoute();
const router = useRouter();
const { goBack } = useReviewSelection(route, router);
const status = computed<ReportStatus>(() => {
  const value = route.query.status;
  return value === "upheld" || value === "dismissed" ? value : "pending";
});
const page = computed(() => {
  const raw = route.query.page;
  if (typeof raw !== "string" || !/^\d+$/.test(raw)) return 1;
  const value = Number(raw);
  return value > 0 && Number.isSafeInteger(value * reportPageSize) ? value : 1;
});
const result = shallowRef<PluginReportPage | null>(null);
const loading = shallowRef(false);
const error = shallowRef("");
const revision = shallowRef(0);
const lastPage = computed(() =>
  Math.max(1, Math.ceil((result.value?.total ?? 0) / reportPageSize)),
);

function location(filter: ReportStatus, number = 1) {
  return {
    name: "PluginWorkbench",
    query: { view: "reports", status: filter, page: number > 1 ? String(number) : undefined },
  };
}

watch(
  [status, page, revision],
  async ([filter, number], previous, onCleanup) => {
    const controller = new AbortController();
    onCleanup(() => controller.abort());
    if (filter !== previous[0] || number !== previous[1]) result.value = null;
    loading.value = true;
    error.value = "";
    try {
      const data = await listPluginReports(store.apiBaseUrl, filter, number, controller.signal);
      if (controller.signal.aborted) return;
      const last = Math.max(1, Math.ceil(data.total / reportPageSize));
      if (number > last) {
        await router.replace(location(filter, last));
        return;
      }
      result.value = data;
    } catch (caught) {
      if (!controller.signal.aborted) {
        result.value = null;
        error.value = reportErrorMessage(caught);
      }
    } finally {
      if (!controller.signal.aborted) loading.value = false;
    }
  },
  { immediate: true },
);
</script>

<template>
  <div class="report-workbench">
    <div class="report-workbench__header">
      <PluginReviewHeader
        is-admin
        reports-mode
        :artifact="null"
        :item-count="result ? result.total : null"
        :refreshing="loading"
        @back="goBack"
        @refresh="revision++"
      />
    </div>
    <main class="report-queue">
      <div class="report-queue__toolbar">
        <nav class="report-queue__tabs" aria-label="举报状态">
          <RouterLink
            v-for="(label, value) in reportStatuses"
            :key="value"
            replace
            class="report-queue__tab"
            :to="location(value)"
            :aria-current="status === value ? 'page' : undefined"
          >
            {{ label }}
          </RouterLink>
        </nav>
        <span v-if="result" class="report-queue__summary">
          当前筛选共 {{ result.total }} 条记录
        </span>
      </div>

      <NAlert
        v-if="error"
        class="report-queue__alert"
        type="error"
        title="举报队列加载失败"
        role="alert"
      >
        <div class="report-queue__alert-body">
          <span>{{ error }}</span>
          <NButton size="small" secondary @click="revision++">重试</NButton>
        </div>
      </NAlert>

      <div v-else-if="!result && loading" class="report-queue__loading">
        <NSpin aria-label="正在加载举报" />
      </div>

      <template v-if="result">
        <div v-if="!result.items.length" class="report-queue__empty">
          <NEmpty :description="`没有${reportStatuses[status]}的举报`" />
        </div>
        <div v-else class="report-queue__list">
          <PluginReportCard
            v-for="report in result.items"
            :key="report.id"
            :report="report"
            @resolved="revision++"
          />
        </div>
        <nav v-if="lastPage > 1" class="report-queue__pager" aria-label="举报分页">
          <div class="report-queue__pager-slot">
            <RouterLink
              v-if="page > 1"
              replace
              class="report-queue__pager-link"
              :to="location(status, page - 1)"
            >
              上一页举报
            </RouterLink>
          </div>
          <span class="report-queue__pager-info">
            第 {{ page }} / {{ lastPage }} 页 · 共 {{ result.total }} 条
          </span>
          <div class="report-queue__pager-slot report-queue__pager-slot--end">
            <RouterLink
              v-if="page < lastPage"
              replace
              class="report-queue__pager-link"
              :to="location(status, page + 1)"
            >
              下一页举报
            </RouterLink>
          </div>
        </nav>
      </template>
    </main>
  </div>
</template>

<style scoped>
.report-workbench {
  min-height: 100vh;
  background: var(--bg-base);
  color: var(--text-primary);
}

.report-workbench__header {
  position: sticky;
  top: 0;
  z-index: 10;
}

.report-queue {
  box-sizing: border-box;
  display: grid;
  gap: 18px;
  max-width: 1040px;
  width: 100%;
  margin: 0 auto;
  padding: 24px 20px 48px;
}

.report-queue__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 12px 16px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 10px;
}

.report-queue__tabs {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.report-queue__tab {
  display: inline-flex;
  align-items: center;
  padding: 5px 13px;
  font-size: 13px;
  font-weight: 500;
  line-height: 1.4;
  color: var(--text-secondary);
  background: var(--bg-base);
  border: 1px solid var(--border-base);
  border-radius: 999px;
  text-decoration: none;
  transition:
    color 0.16s ease,
    border-color 0.16s ease,
    background-color 0.16s ease;
}

.report-queue__tab:hover {
  color: var(--primary-color);
  border-color: var(--border-hover);
}

.report-queue__tab[aria-current="page"] {
  color: var(--primary-color);
  background: var(--primary-light);
  border-color: color-mix(in srgb, var(--primary-color) 42%, transparent);
  font-weight: 600;
}

.report-queue__summary {
  font-size: 12.5px;
  color: var(--text-tertiary);
}

.report-queue__alert-body {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
}

.report-queue__loading,
.report-queue__empty {
  display: grid;
  place-items: center;
  padding: 64px 24px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 10px;
}

.report-queue__list {
  display: grid;
  gap: 14px;
}

.report-queue__pager {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  padding: 12px 16px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 10px;
}

.report-queue__pager-slot {
  display: flex;
  align-items: center;
  min-width: 96px;
}

.report-queue__pager-slot--end {
  justify-content: flex-end;
}

.report-queue__pager-info {
  font-size: 13px;
  color: var(--text-secondary);
}

.report-queue__pager-link {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 6px 14px;
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
  background: var(--bg-base);
  border: 1px solid var(--border-base);
  border-radius: 7px;
  text-decoration: none;
  transition:
    color 0.16s ease,
    border-color 0.16s ease,
    background-color 0.16s ease;
}

.report-queue__pager-link:hover {
  color: var(--primary-color);
  border-color: var(--primary-color);
  background: var(--primary-light);
}

@media (max-width: 640px) {
  .report-queue {
    padding: 16px 12px 36px;
    gap: 14px;
  }

  .report-queue__toolbar,
  .report-queue__pager {
    padding: 12px;
  }

  .report-queue__pager-slot {
    min-width: auto;
  }
}
</style>
