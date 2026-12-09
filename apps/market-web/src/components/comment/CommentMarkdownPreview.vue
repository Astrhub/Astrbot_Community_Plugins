<script setup lang="ts">
import { storeToRefs } from "pinia";
import { MdPreview } from "md-editor-v3";
import "md-editor-v3/lib/preview.css";
import "./commentMarkdownTheme.css";
import { useExternalOpenConfirm } from "@/composables/useExternalOpenConfirm";
import { usePluginStore } from "@/stores/plugins";
import { configureCommentMarkdown, sanitizeCommentHtml } from "@/utils/commentMarkdown";

configureCommentMarkdown();

const { content, editorId } = defineProps<{
  content: string;
  editorId: string;
}>();

const { isDarkMode } = storeToRefs(usePluginStore());
const { confirmExternalOpen } = useExternalOpenConfirm();

function handlePreviewClick(event: MouseEvent): void {
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  const target = event.target as HTMLElement | null;
  const anchor = target?.closest("a");
  if (!anchor) return;
  const rawHref = anchor.getAttribute("href") || "";
  if (!rawHref || rawHref.startsWith("#") || rawHref.startsWith("mailto:")) return;
  if (anchor.href && (anchor.protocol === "http:" || anchor.protocol === "https:")) {
    event.preventDefault();
    confirmExternalOpen(anchor.href);
  }
}
</script>

<template>
  <div class="comment-md-scope comment-md-preview-wrap" @click="handlePreviewClick">
    <MdPreview
      :id="editorId"
      :model-value="content"
      :theme="isDarkMode ? 'dark' : 'light'"
      language="zh-CN"
      :sanitize="sanitizeCommentHtml"
      :no-katex="true"
      :no-mermaid="true"
      :no-echarts="true"
      :no-img-zoom-in="false"
      :code-style-reverse="false"
      :show-code-row-number="false"
      class="comment-md-preview"
    />
  </div>
</template>

<style scoped>
.comment-md-preview-wrap {
  min-width: 0;
}

.comment-md-preview {
  height: auto;
  border: 0;
  background: transparent;
}
</style>
