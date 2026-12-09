<script setup lang="ts">
import { shallowRef, useTemplateRef } from "vue";
import { storeToRefs } from "pinia";
import { MdEditor, NormalToolbar, type ExposeParam } from "md-editor-v3";
import "md-editor-v3/lib/style.css";
import "./commentMarkdownTheme.css";
import CommentImageModal from "./CommentImageModal.vue";
import CommentLinkModal from "./CommentLinkModal.vue";
import CommentTableModal from "./CommentTableModal.vue";
import { usePluginStore } from "@/stores/plugins";
import {
  COMMENT_TOOLBARS,
  REPLY_TOOLBARS,
  configureCommentMarkdown,
  sanitizeCommentHtml,
} from "@/utils/commentMarkdown";

configureCommentMarkdown();

const modelValue = defineModel<string>({ default: "" });

const {
  editorId,
  placeholder = "写下你的评价，支持 Markdown 语法...",
  compact = false,
  disabled = false,
  maxLength = 10000,
} = defineProps<{
  editorId: string;
  placeholder?: string;
  compact?: boolean;
  disabled?: boolean;
  maxLength?: number;
}>();

const emit = defineEmits<{
  submit: [];
}>();

const { isDarkMode } = storeToRefs(usePluginStore());
const editorRef = useTemplateRef<ExposeParam>("editorRef");
const linkModalOpen = shallowRef(false);
const linkInitialText = shallowRef("");
const imageModalOpen = shallowRef(false);
const tableModalOpen = shallowRef(false);

function handleKeydown(event: KeyboardEvent): void {
  if (linkModalOpen.value || imageModalOpen.value || tableModalOpen.value) return;
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && !disabled) {
    event.preventDefault();
    emit("submit");
  }
}

function readSelectedText(): string {
  const view = editorRef.value?.getEditorView?.();
  if (!view) return "";
  const { from, to } = view.state.selection.main;
  if (from >= to) return "";
  return view.state.sliceDoc(from, to).trim();
}

function openLinkModal(): void {
  if (disabled) return;
  linkInitialText.value = readSelectedText();
  linkModalOpen.value = true;
}

function openImageModal(): void {
  if (!disabled) {
    imageModalOpen.value = true;
  }
}

function openTableModal(): void {
  if (!disabled) {
    tableModalOpen.value = true;
  }
}

function insertText(targetValue: string, fallbackValue: string): void {
  if (editorRef.value?.insert) {
    editorRef.value.insert(() => ({
      targetValue,
      select: false,
      deviationStart: 0,
      deviationEnd: 0,
    }));
    editorRef.value.focus();
    return;
  }
  modelValue.value = fallbackValue;
}

function handleInsertLink(markdown: string): void {
  linkModalOpen.value = false;
  if (disabled) return;
  const fallback = modelValue.value ? `${modelValue.value}${markdown}` : markdown;
  insertText(markdown, fallback);
}

function handleInsertImage(markdown: string): void {
  imageModalOpen.value = false;
  if (disabled) return;
  const hasContent = modelValue.value.trim().length > 0;
  const targetValue = hasContent ? `\n${markdown}\n` : `${markdown}\n`;
  const fallback = hasContent ? `${modelValue.value.trimEnd()}\n${markdown}\n` : `${markdown}\n`;
  insertText(targetValue, fallback);
}

function handleInsertTable(markdown: string): void {
  tableModalOpen.value = false;
  if (disabled) return;
  const hasContent = modelValue.value.trim().length > 0;
  const targetValue = hasContent ? `\n\n${markdown}\n\n` : `${markdown}\n`;
  const fallback = hasContent ? `${modelValue.value.trimEnd()}\n\n${markdown}\n` : `${markdown}\n`;
  insertText(targetValue, fallback);
}
</script>

<template>
  <div class="comment-md-scope comment-md-editor-wrap" @keydown="handleKeydown">
    <MdEditor
      :id="editorId"
      ref="editorRef"
      v-model="modelValue"
      :theme="isDarkMode ? 'dark' : 'light'"
      language="zh-CN"
      :preview="false"
      :toolbars="compact ? REPLY_TOOLBARS : COMMENT_TOOLBARS"
      :footers="compact ? [] : ['markdownTotal']"
      :sanitize="sanitizeCommentHtml"
      :no-katex="true"
      :no-mermaid="true"
      :no-echarts="true"
      :no-prettier="true"
      :no-upload-img="true"
      :no-img-zoom-in="true"
      :code-style-reverse="false"
      :show-code-row-number="false"
      :placeholder="placeholder"
      :disabled="disabled"
      :max-length="maxLength"
      :class="['comment-md-editor', { 'comment-md-editor--compact': compact }]"
    >
      <template #defToolbars>
        <NormalToolbar title="插入链接" :disabled="disabled" @on-click="openLinkModal">
          <svg
            class="md-editor-icon"
            aria-hidden="true"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <path d="M9 17H7A5 5 0 0 1 7 7h2" />
            <path d="M15 7h2a5 5 0 1 1 0 10h-2" />
            <line x1="8" x2="16" y1="12" y2="12" />
          </svg>
        </NormalToolbar>
        <NormalToolbar title="插入图片" :disabled="disabled" @on-click="openImageModal">
          <svg
            class="md-editor-icon"
            aria-hidden="true"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <rect width="18" height="18" x="3" y="3" rx="2" ry="2" />
            <circle cx="9" cy="9" r="2" />
            <path d="m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21" />
          </svg>
        </NormalToolbar>
        <NormalToolbar title="插入表格" :disabled="disabled" @on-click="openTableModal">
          <svg
            class="md-editor-icon"
            aria-hidden="true"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round"
          >
            <path d="M12 3v18" />
            <rect width="18" height="18" x="3" y="3" rx="2" />
            <path d="M3 9h18" />
            <path d="M3 15h18" />
          </svg>
        </NormalToolbar>
      </template>
    </MdEditor>
    <CommentLinkModal
      v-model:show="linkModalOpen"
      :initial-text="linkInitialText"
      @insert="handleInsertLink"
    />
    <CommentImageModal v-model:show="imageModalOpen" @insert="handleInsertImage" />
    <CommentTableModal v-model:show="tableModalOpen" @insert="handleInsertTable" />
  </div>
</template>

<style scoped>
.comment-md-editor-wrap {
  width: 100%;
  max-width: 100%;
  min-width: 0;
  overflow: hidden;
}

.comment-md-editor {
  width: 100%;
  max-width: 100%;
  height: 210px;
  border-radius: 8px;
  border-color: var(--border-base);
}

.comment-md-editor--compact {
  height: 165px;
}

.comment-md-editor-wrap :deep(.md-editor-toolbar-wrapper) {
  max-width: 100%;
  box-sizing: border-box;
  padding: 2px 6px;
}

.comment-md-editor-wrap :deep(.md-editor-footer) {
  height: 26px;
  font-size: 12px;
}
</style>
