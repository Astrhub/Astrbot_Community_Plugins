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
  <PluginReviewHeader
    is-admin
    reports-mode
    :artifact="null"
    :item-count="null"
    :refreshing="loading"
    @back="goBack"
    @refresh="revision++"
  />
  <main class="report-queue">
    <nav class="report-queue__links" aria-label="举报状态">
      <RouterLink
        v-for="(label, value) in reportStatuses"
        :key="value"
        replace
        :to="location(value)"
        :aria-current="status === value ? 'page' : undefined"
      >
        {{ label }}
      </RouterLink>
    </nav>
    <NAlert v-if="error" type="error" title="举报队列加载失败" role="alert">
      {{ error }} <NButton size="small" @click="revision++">重试</NButton>
    </NAlert>
    <NSpin v-else-if="!result && loading" aria-label="正在加载举报" />
    <template v-if="result">
      <NEmpty v-if="!result.items.length" :description="`没有${reportStatuses[status]}的举报`" />
      <PluginReportCard
        v-for="report in result.items"
        :key="report.id"
        :report="report"
        @resolved="revision++"
      />
      <nav v-if="lastPage > 1" class="report-queue__links" aria-label="举报分页">
        <RouterLink v-if="page > 1" replace :to="location(status, page - 1)">上一页举报</RouterLink>
        <span>第 {{ page }} / {{ lastPage }} 页 · 共 {{ result.total }} 条</span>
        <RouterLink v-if="page < lastPage" replace :to="location(status, page + 1)">
          下一页举报
        </RouterLink>
      </nav>
    </template>
  </main>
</template>

<style scoped>
.report-queue {
  display: grid;
  gap: 16px;
  max-width: 960px;
  margin: 0 auto;
  padding: 20px 16px;
}

.report-queue__links {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 16px;
}

.report-queue__links a {
  color: var(--text-secondary);
}

.report-queue__links a[aria-current="page"] {
  color: var(--primary-color);
  font-weight: 600;
}
</style>
