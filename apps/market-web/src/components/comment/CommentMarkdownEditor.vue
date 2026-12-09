<script setup lang="ts">
import { storeToRefs } from "pinia";
import { MdEditor } from "md-editor-v3";
import "md-editor-v3/lib/style.css";
import "./commentMarkdownTheme.css";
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

function handleKeydown(event: KeyboardEvent): void {
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && !disabled) {
    event.preventDefault();
    emit("submit");
  }
}
</script>

<template>
  <div class="comment-md-scope comment-md-editor-wrap" @keydown="handleKeydown">
    <MdEditor
      :id="editorId"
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
    />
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
