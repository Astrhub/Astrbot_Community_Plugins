<script setup lang="ts">
import { computed, shallowRef } from "vue";
import { NAlert, NButton, NFormItem, NIcon, NInput, NModal, NSpace, useMessage } from "naive-ui";
import { FlagOutline } from "@vicons/ionicons5";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import { checkReportText, reportCategories, type ReportCategory } from "@/utils/pluginReports";
import {
  PluginReportApiError,
  reportErrorMessage,
  submitPluginReport,
} from "@/utils/pluginReportApi";

const props = withDefaults(
  defineProps<{
    pluginId: string | number;
    pluginName: string;
    size?: "tiny" | "small" | "medium" | "large";
  }>(),
  { size: "medium" },
);
const store = usePluginStore();
const authStore = useAuthStore();
const message = useMessage();
const open = shallowRef(false);
const category = shallowRef<ReportCategory | null>(null);
const reason = shallowRef("");
const busy = shallowRef(false);
const error = shallowRef("");
const receiptId = shallowRef("");
const text = computed(() => checkReportText(reason.value, "reason"));

function showForm() {
  if (!authStore.currentUser) {
    message.warning("请先登录后再举报插件。");
    return;
  }
  receiptId.value = "";
  open.value = true;
}

async function submit() {
  if (
    !authStore.currentUser ||
    busy.value ||
    !category.value ||
    text.value.error ||
    receiptId.value
  )
    return;
  busy.value = true;
  error.value = "";
  try {
    const receipt = await submitPluginReport(
      store.apiBaseUrl,
      props.pluginId,
      category.value,
      reason.value,
    );
    receiptId.value = receipt.id;
    category.value = null;
    reason.value = "";
  } catch (caught) {
    if (caught instanceof PluginReportApiError && caught.status === 429) {
      error.value = "今天的举报次数已达上限，请在北京时间次日 00:00 后重试。";
    } else {
      error.value = reportErrorMessage(caught);
    }
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <NButton tertiary :size="props.size" @click="showForm">
    <template #icon>
      <NIcon><FlagOutline /></NIcon>
    </template>
    举报插件
  </NButton>
  <NModal
    v-model:show="open"
    preset="card"
    title="举报插件"
    style="width: min(540px, 94vw)"
    :mask-closable="!busy"
    :close-on-esc="!busy"
    :closable="!busy"
  >
    <NAlert v-if="receiptId" type="success" title="举报已提交" role="status">
      举报编号：{{ receiptId }}。管理员将核查这条举报。
    </NAlert>
    <form v-else class="report-form" @submit.prevent="submit">
      <p class="report-form__target">
        举报对象：<strong>{{ pluginName }}</strong>。每个账号每天最多举报 5 次，按北京时间计算。
      </p>
      <fieldset class="report-categories" :disabled="busy">
        <legend class="report-categories__legend">举报分类（必选一项）</legend>
        <div class="report-categories__grid">
          <label
            v-for="(label, value) in reportCategories"
            :key="value"
            class="report-category-option"
            :class="{ 'is-selected': category === value }"
          >
            <input v-model="category" type="radio" name="report-category" :value="value" />
            <span>{{ label }}</span>
          </label>
        </div>
      </fieldset>
      <NFormItem
        class="report-form__reason"
        label="举报理由"
        label-for="plugin-report-reason"
        :show-feedback="false"
      >
        <NInput
          v-model:value="reason"
          type="textarea"
          :autosize="{ minRows: 4, maxRows: 8 }"
          :input-props="{
            id: 'plugin-report-reason',
            'aria-label': '举报理由',
            'aria-describedby': 'report-text-count',
          }"
          :disabled="busy"
          placeholder="请说明发现的问题及其影响"
        />
      </NFormItem>
      <p id="report-text-count" class="report-hint">
        非空白字符 {{ text.nonBlank }} 个（至少 25 个），原文 {{ text.total }} / 4000 个字符。
      </p>
      <NAlert v-if="reason && text.error" type="warning" :bordered="false">{{ text.error }}</NAlert>
      <NAlert v-if="error" type="error" :bordered="false" role="alert">{{ error }}</NAlert>
      <NSpace justify="end" class="report-actions" :size="10">
        <NButton secondary :disabled="busy" @click="open = false">取消</NButton>
        <NButton
          attr-type="submit"
          type="primary"
          :disabled="!category || !!text.error || busy"
          :loading="busy"
        >
          提交举报
        </NButton>
      </NSpace>
    </form>
    <template v-if="receiptId" #footer>
      <NSpace justify="end"><NButton type="primary" @click="open = false">完成</NButton></NSpace>
    </template>
  </NModal>
</template>

<style scoped>
.report-form {
  display: grid;
  gap: 14px;
}

.report-form__target {
  margin: 0;
  padding: 10px 12px;
  font-size: 13px;
  line-height: 1.55;
  color: var(--text-secondary);
  background: var(--bg-hover);
  border: 1px solid var(--border-base);
  border-radius: 8px;
}

.report-form__target strong {
  color: var(--text-primary);
  font-weight: 600;
}

.report-categories {
  margin: 0;
  padding: 0;
  border: 0;
}

.report-categories__legend {
  margin-bottom: 8px;
  padding: 0;
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
}

.report-categories__grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(11em, 1fr));
  gap: 8px;
}

.report-category-option {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 11px;
  font-size: 13px;
  color: var(--text-secondary);
  background: var(--bg-base);
  border: 1px solid var(--border-base);
  border-radius: 8px;
  cursor: pointer;
  transition:
    color 0.16s ease,
    border-color 0.16s ease,
    background-color 0.16s ease;
}

.report-category-option:hover {
  color: var(--text-primary);
  border-color: var(--border-hover);
}

.report-category-option.is-selected {
  color: var(--primary-color);
  background: var(--primary-light);
  border-color: color-mix(in srgb, var(--primary-color) 46%, transparent);
  font-weight: 500;
}

.report-category-option input[type="radio"] {
  margin: 0;
  accent-color: var(--primary-color);
}

.report-form__reason :deep(.n-form-item-label) {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-primary);
}

.report-hint {
  margin: -4px 0 0;
  color: var(--text-tertiary);
  font-size: 12.5px;
  line-height: 1.5;
}

.report-actions {
  margin-top: 4px;
}
</style>
