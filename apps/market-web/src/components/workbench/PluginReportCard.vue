<script setup lang="ts">
import { computed, shallowRef } from "vue";
import { NAlert, NButton, NCard, NFormItem, NInput, NSpace, NTag, useMessage } from "naive-ui";
import { usePluginStore } from "@/stores/plugins";
import { formatDateTime } from "@/utils/markdown";
import {
  checkReportText,
  reportCategories,
  reportStatuses,
  type ReportCategory,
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

const statusTagType = computed<"warning" | "success" | "default">(() => {
  if (props.report.status === "pending") return "warning";
  if (props.report.status === "upheld") return "success";
  return "default";
});

const CATEGORY_TAG_TYPES: Record<ReportCategory, "error" | "warning" | "info" | "default"> = {
  malicious_behavior: "error",
  security_vulnerability: "error",
  privacy: "warning",
  copyright: "warning",
  impersonation: "warning",
  spam: "info",
  other: "default",
};

const categoryTagType = computed<"error" | "warning" | "info" | "default">(
  () => CATEGORY_TAG_TYPES[props.report.category] ?? "default",
);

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
    <div class="report-card__body">
      <header class="report-card__header">
        <div class="report-card__identity">
          <h2 class="report-card__name">{{ report.plugin_name }}</h2>
          <p class="report-card__meta">
            <span class="report-card__plugin-id">插件 ID：{{ report.plugin_id }}</span>
            <span class="report-card__sep" aria-hidden="true">·</span>
            <RouterLink
              class="report-card__market-link"
              :to="{ name: 'Home', query: { q: report.plugin_id } }"
            >
              在市场中查找插件
            </RouterLink>
          </p>
        </div>
        <NSpace class="report-card__badges" align="center" :size="8">
          <NTag size="small" round :bordered="false" :type="categoryTagType">
            {{ reportCategories[report.category] }}
          </NTag>
          <NTag size="small" round :type="statusTagType">
            {{ reportStatuses[report.status] }}
          </NTag>
        </NSpace>
      </header>

      <div class="report-card__timestamps">
        <time :datetime="report.created_at">举报时间：{{ formatDateTime(report.created_at) }}</time>
        <template v-if="report.status !== 'pending'">
          <span class="report-card__sep" aria-hidden="true">·</span>
          <span>
            结案时间：
            <time :datetime="report.resolved_at ?? undefined">{{
              formatDateTime(report.resolved_at)
            }}</time>
          </span>
        </template>
      </div>

      <section class="report-card__reason-box" aria-label="举报内容">
        <p class="report-card__text">举报理由：{{ report.reason }}</p>
      </section>

      <section v-if="report.status === 'pending'" class="report-card__resolve">
        <NFormItem
          class="report-card__form-item"
          label="结案说明"
          :label-for="`note-${report.id}`"
          :show-feedback="false"
        >
          <NInput
            v-model:value="note"
            type="textarea"
            :autosize="{ minRows: 3, maxRows: 6 }"
            :input-props="{ id: `note-${report.id}`, 'aria-label': '结案说明' }"
            :disabled="busy || handled"
            placeholder="请说明核查结果和结案依据"
          />
        </NFormItem>
        <p class="report-card__hint">
          必填，原文 {{ text.total }} / 2000 个字符。结案不会下架插件或更改版本。
        </p>
        <NAlert v-if="note && text.error" type="warning" :bordered="false">{{ text.error }}</NAlert>
        <NAlert v-if="error" type="error" :bordered="false" role="alert">{{ error }}</NAlert>
        <NSpace class="report-card__actions" justify="end" :size="10">
          <NButton
            secondary
            :disabled="!!text.error || busy || handled"
            :loading="busy"
            @click="resolve('dismissed')"
          >
            不予采纳
          </NButton>
          <NButton
            type="primary"
            :disabled="!!text.error || busy || handled"
            :loading="busy"
            @click="resolve('upheld')"
          >
            举报成立
          </NButton>
        </NSpace>
      </section>

      <section v-else class="report-card__resolution" aria-label="结案结果">
        <p class="report-card__text">结案说明：{{ report.resolution_note }}</p>
      </section>
    </div>
  </NCard>
</template>

<style scoped>
.report-card {
  min-width: 0;
  border-radius: 10px;
  border: 1px solid var(--border-base);
  background: var(--bg-card);
  overflow-wrap: anywhere;
  transition: border-color 0.16s ease;
}

.report-card:hover {
  border-color: color-mix(in srgb, var(--primary-color) 32%, var(--border-base));
}

.report-card__body {
  display: grid;
  gap: 12px;
}

.report-card__header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 16px;
}

.report-card__identity {
  min-width: 0;
  flex: 1 1 260px;
}

.report-card__name {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
  line-height: 1.35;
  color: var(--text-primary);
}

.report-card__meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin: 4px 0 0;
  font-size: 13px;
  color: var(--text-secondary);
}

.report-card__plugin-id {
  font-family: var(--font-family-mono, monospace);
  font-size: 12.5px;
}

.report-card__sep {
  color: var(--text-tertiary);
}

.report-card__market-link {
  color: var(--primary-color);
  text-decoration: none;
  font-weight: 500;
}

.report-card__market-link:hover {
  color: var(--primary-hover);
  text-decoration: underline;
}

.report-card__badges {
  flex-shrink: 0;
}

.report-card__timestamps {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 12.5px;
  color: var(--text-tertiary);
}

.report-card__reason-box {
  padding: 12px 14px;
  background: var(--bg-hover);
  border: 1px solid var(--border-base);
  border-radius: 8px;
}

.report-card__resolution {
  padding: 12px 14px;
  background: color-mix(in srgb, var(--primary-color) 5%, var(--bg-card));
  border: 1px solid color-mix(in srgb, var(--primary-color) 22%, var(--border-base));
  border-radius: 8px;
}

.report-card__text {
  margin: 0;
  font-size: 14px;
  line-height: 1.65;
  color: var(--text-primary);
  white-space: pre-wrap;
}

.report-card__resolve {
  display: grid;
  gap: 10px;
  padding-top: 14px;
  border-top: 1px dashed var(--border-base);
}

.report-card__form-item :deep(.n-form-item-label) {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-secondary);
}

.report-card__hint {
  margin: 0;
  color: var(--text-tertiary);
  font-size: 12.5px;
  line-height: 1.5;
}

.report-card__actions {
  margin-top: 2px;
}
</style>
