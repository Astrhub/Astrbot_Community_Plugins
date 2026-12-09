<script setup lang="ts">
import { shallowRef, watch } from "vue";
import { NButton, NInput, NModal } from "naive-ui";
import { buildMarkdownLink, validateCommentLinkUrl } from "@/utils/commentMarkdown";

const show = defineModel<boolean>("show", { default: false });

const { initialText = "" } = defineProps<{
  initialText?: string;
}>();

const emit = defineEmits<{
  insert: [markdown: string];
}>();

const labelText = shallowRef("");
const urlText = shallowRef("");
const errorMessage = shallowRef("");
const modalStyle = { width: "min(480px, calc(100vw - 24px))" };

watch(
  show,
  (open) => {
    if (open) {
      labelText.value = initialText.trim();
      urlText.value = "";
      errorMessage.value = "";
    }
  },
  { immediate: true },
);

function handleConfirm(): void {
  errorMessage.value = "";
  const label = labelText.value.trim();
  if (!label) {
    errorMessage.value = "请填写链接展示信息";
    return;
  }
  const safeUrl = validateCommentLinkUrl(urlText.value);
  if (!safeUrl) {
    errorMessage.value = "请输入有效的 http(s)、mailto 或页内锚点（#）地址";
    return;
  }
  emit("insert", buildMarkdownLink(label, safeUrl));
  show.value = false;
}

function handleCancel(): void {
  show.value = false;
}

function handleModalKeydown(event: KeyboardEvent): void {
  if (event.key !== "Enter") return;
  const target = event.target as HTMLElement | null;
  if (event.ctrlKey || event.metaKey || target?.tagName === "INPUT") {
    event.preventDefault();
    event.stopPropagation();
    handleConfirm();
  }
}
</script>

<template>
  <NModal
    v-model:show="show"
    preset="card"
    title="插入链接"
    :bordered="false"
    :auto-focus="false"
    :style="modalStyle"
    class="comment-link-modal"
  >
    <div class="comment-link-modal-body" @keydown="handleModalKeydown">
      <label class="comment-modal-field">
        <span class="comment-modal-label">展示信息</span>
        <NInput
          v-model:value="labelText"
          placeholder="例如：使用文档、更新说明"
          data-testid="link-label-input"
        />
      </label>

      <label class="comment-modal-field">
        <span class="comment-modal-label">链接地址</span>
        <NInput
          v-model:value="urlText"
          placeholder="https://example.com"
          data-testid="link-url-input"
        />
      </label>

      <p class="comment-modal-hint">支持 https://、http://、mailto: 或页内锚点（#section）。</p>
      <p v-if="errorMessage" class="comment-modal-error" role="alert" data-testid="link-error">
        {{ errorMessage }}
      </p>
    </div>

    <template #footer>
      <div class="comment-modal-footer">
        <NButton data-testid="link-cancel" @click="handleCancel">取消</NButton>
        <NButton type="primary" data-testid="link-confirm" @click="handleConfirm">插入链接</NButton>
      </div>
    </template>
  </NModal>
</template>

<style scoped>
.comment-link-modal-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.comment-modal-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.comment-modal-label {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-primary);
}

.comment-modal-hint {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}

.comment-modal-error {
  margin: 0;
  font-size: 12px;
  color: #dc2626;
}

.comment-modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
