<script setup lang="ts">
import { computed, shallowRef } from "vue";
import { NAlert, NButton, NFormItem, NIcon, NInput, NModal, NSpace, useMessage } from "naive-ui";
import { FlagOutline } from "@vicons/ionicons5";
import { usePluginStore } from "@/stores/plugins";
import { checkReportText, reportCategories, type ReportCategory } from "@/utils/pluginReports";
import {
  PluginReportApiError,
  reportErrorMessage,
  submitPluginReport,
} from "@/utils/pluginReportApi";

const props = defineProps<{ pluginId: string | number; pluginName: string }>();
const store = usePluginStore();
const message = useMessage();
const open = shallowRef(false);
const category = shallowRef<ReportCategory | null>(null);
const reason = shallowRef("");
const busy = shallowRef(false);
const error = shallowRef("");
const receiptId = shallowRef("");
const text = computed(() => checkReportText(reason.value, "reason"));

function showForm() {
  if (!store.currentUser) {
    message.warning("请先登录后再举报插件。");
    return;
  }
  receiptId.value = "";
  open.value = true;
}

async function submit() {
  if (!store.currentUser || busy.value || !category.value || text.value.error || receiptId.value)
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
  <NButton tertiary @click="showForm">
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
    <form v-else @submit.prevent="submit">
      <p>举报对象：{{ pluginName }}。每个账号每天最多举报 5 次，按北京时间计算。</p>
      <fieldset class="report-categories" :disabled="busy">
        <legend>举报分类（必选一项）</legend>
        <label v-for="(label, value) in reportCategories" :key="value">
          <input v-model="category" type="radio" name="report-category" :value="value" />
          {{ label }}
        </label>
      </fieldset>
      <NFormItem label="举报理由" label-for="plugin-report-reason" :show-feedback="false">
        <NInput
          v-model:value="reason"
          type="textarea"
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
      <NAlert v-if="reason && text.error" type="warning">{{ text.error }}</NAlert>
      <NAlert v-if="error" type="error" role="alert">{{ error }}</NAlert>
      <NSpace justify="end" class="report-actions">
        <NButton :disabled="busy" @click="open = false">取消</NButton>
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
      <NSpace justify="end"><NButton @click="open = false">完成</NButton></NSpace>
    </template>
  </NModal>
</template>

<style scoped>
.report-categories {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(10em, 1fr));
  gap: 8px;
  margin: 16px 0;
  padding: 10px 0;
  border: 0;
}

.report-hint {
  color: var(--text-secondary);
  font-size: 13px;
}

.report-actions {
  margin-top: 16px;
}
</style>
