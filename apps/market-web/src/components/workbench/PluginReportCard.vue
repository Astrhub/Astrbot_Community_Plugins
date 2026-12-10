<script setup lang="ts">
import { computed, shallowRef } from "vue";
import { NAlert, NButton, NCard, NFormItem, NInput, NSpace, NTag, useMessage } from "naive-ui";
import { usePluginStore } from "@/stores/plugins";
import { formatDateTime } from "@/utils/markdown";
import {
  checkReportText,
  reportCategories,
  reportStatuses,
  type ResolutionStatus,
} from "@/utils/pluginReports";
import {
  PluginReportApiError,
  reportErrorMessage,
  resolvePluginReport,
  type AdminPluginReport,
} from "@/utils/pluginReportApi";

const props = defineProps<{ report: AdminPluginReport }>();
const emit = defineEmits<{ resolved: [] }>();
const store = usePluginStore();
const message = useMessage();
const note = shallowRef("");
const text = computed(() => checkReportText(note.value, "resolution_note"));
const busy = shallowRef(false);
const handled = shallowRef(false);
const error = shallowRef("");

async function resolve(status: ResolutionStatus) {
  if (props.report.status !== "pending" || text.value.error || busy.value || handled.value) return;
  busy.value = true;
  error.value = "";
  try {
    await resolvePluginReport(store.apiBaseUrl, props.report.id, status, note.value);
    message.success(`已结案：${reportStatuses[status]}`);
  } catch (caught) {
    if (!(caught instanceof PluginReportApiError && caught.status === 409)) {
      error.value = reportErrorMessage(caught);
      return;
    }
    message.warning("该举报已经处理，正在刷新举报队列。");
  } finally {
    busy.value = false;
  }
  handled.value = true;
  emit("resolved");
}
</script>

<template>
  <NCard size="small" class="report-card">
    <h2 class="report-card__name">{{ report.plugin_name }}</h2>
    <p>
      插件 ID：{{ report.plugin_id }} ·
      <RouterLink :to="{ name: 'Home', query: { q: report.plugin_id } }">
        在市场中查找插件
      </RouterLink>
    </p>
    <NSpace align="center">
      <NTag size="small">{{ reportCategories[report.category] }}</NTag>
      <NTag size="small">{{ reportStatuses[report.status] }}</NTag>
      <time :datetime="report.created_at">举报时间：{{ formatDateTime(report.created_at) }}</time>
    </NSpace>
    <p class="report-card__text">举报理由：{{ report.reason }}</p>
    <template v-if="report.status === 'pending'">
      <NFormItem label="结案说明" :label-for="`note-${report.id}`" :show-feedback="false">
        <NInput
          v-model:value="note"
          type="textarea"
          :input-props="{ id: `note-${report.id}`, 'aria-label': '结案说明' }"
          :disabled="busy || handled"
          placeholder="请说明核查结果和结案依据"
        />
      </NFormItem>
      <p class="report-card__hint">
        必填，原文 {{ text.total }} / 2000 个字符。结案不会下架插件或更改版本。
      </p>
      <NAlert v-if="note && text.error" type="warning">{{ text.error }}</NAlert>
      <NAlert v-if="error" type="error" role="alert">{{ error }}</NAlert>
      <NSpace justify="end">
        <NButton :disabled="!!text.error || busy || handled" @click="resolve('dismissed')">
          不予采纳
        </NButton>
        <NButton
          type="primary"
          :disabled="!!text.error || busy || handled"
          @click="resolve('upheld')"
        >
          举报成立
        </NButton>
      </NSpace>
    </template>
    <template v-else>
      <p>
        结案时间：
        <time :datetime="report.resolved_at ?? undefined">{{
          formatDateTime(report.resolved_at)
        }}</time>
      </p>
      <p class="report-card__text">结案说明：{{ report.resolution_note }}</p>
    </template>
  </NCard>
</template>

<style scoped>
.report-card {
  min-width: 0;
  overflow-wrap: anywhere;
}

.report-card__name {
  margin: 0;
  font-size: 18px;
}

.report-card__text {
  white-space: pre-wrap;
}

.report-card__hint {
  color: var(--text-secondary);
  font-size: 13px;
}
</style>
