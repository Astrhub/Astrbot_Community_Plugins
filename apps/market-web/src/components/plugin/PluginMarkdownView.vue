<script setup lang="ts">
import { computed } from "vue";
import { useMessage } from "naive-ui";
import { useExternalOpenConfirm } from "@/composables/useExternalOpenConfirm";
import { renderSafePluginMarkdown } from "@/utils/markdown";

const props = withDefaults(
  defineProps<{
    markdown: string;
    repoUrl?: string;
    filePath?: string;
  }>(),
  {
    repoUrl: "",
    filePath: "",
  },
);

const message = useMessage();
const { confirmExternalOpen } = useExternalOpenConfirm();

const renderedHtml = computed(() =>
  renderSafePluginMarkdown(props.markdown, {
    repoUrl: props.repoUrl,
    filePath: props.filePath,
  }),
);

async function copyCodeBlock(button: HTMLElement): Promise<void> {
  const codeElement = button.parentElement?.querySelector("pre code");
  const text = codeElement?.textContent || "";
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    button.textContent = "已复制";
    window.setTimeout(() => {
      button.textContent = "复制";
    }, 1500);
  } catch {
    message.error("复制代码失败，请手动复制");
  }
}

function handleClick(event: MouseEvent): void {
  const target = event.target as HTMLElement | null;
  if (!target) return;
  const copyButton = target.closest("[data-copy-code='true']") as HTMLElement | null;
  if (copyButton) {
    event.preventDefault();
    void copyCodeBlock(copyButton);
    return;
  }

  const link = target.closest("a") as HTMLAnchorElement | null;
  if (!link) return;
  const href = link.getAttribute("href") || "";
  if (!href || href.startsWith("#") || /^mailto:/i.test(href)) return;
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) {
    return;
  }
  event.preventDefault();
  confirmExternalOpen(link.href || href);
}
</script>

<template>
  <div class="plugin-markdown-view" @click="handleClick" v-html="renderedHtml"></div>
</template>

<style scoped>
.plugin-markdown-view {
  color: var(--markdown-text-color);
  line-height: 1.65;
  overflow-wrap: anywhere;
  --markdown-heading-color: var(--text-primary, #18181b);
  --markdown-text-color: var(--text-secondary, #52525b);
  --markdown-muted-color: var(--text-tertiary, #71717a);
  --markdown-surface-bg: var(--bg-card, #ffffff);
  --markdown-surface-border: var(--border-base, #dfe3e8);
  --markdown-link-color: #1d4ed8;
  --markdown-link-hover: #1e40af;
  --markdown-code-bg: #f1f5f9;
  --markdown-code-text: #0f172a;
  --markdown-code-border: #cbd5e1;
  --markdown-table-border: #94a3b8;
  --markdown-table-header: #eaf2ff;
  --markdown-table-row: rgba(37, 99, 235, 0.04);
  --markdown-alert-bg: rgba(15, 23, 42, 0.03);
  --markdown-alert-note: #0969da;
  --markdown-alert-tip: #1a7f37;
  --markdown-alert-important: #8250df;
  --markdown-alert-warning: #9a6700;
  --markdown-alert-caution: #cf222e;
}

:global(.dark) .plugin-markdown-view {
  --markdown-heading-color: var(--text-primary, #f4f4f5);
  --markdown-text-color: var(--text-secondary, #d4d4d8);
  --markdown-muted-color: var(--text-tertiary, #a1a1aa);
  --markdown-surface-bg: var(--bg-card, #13161b);
  --markdown-surface-border: var(--border-base, #2d323b);
  --markdown-link-color: #93c5fd;
  --markdown-link-hover: #bfdbfe;
  --markdown-code-bg: #0b1220;
  --markdown-code-text: #e2e8f0;
  --markdown-code-border: #334155;
  --markdown-table-border: #475569;
  --markdown-table-header: #1e293b;
  --markdown-table-row: rgba(96, 165, 250, 0.08);
  --markdown-alert-bg: rgba(148, 163, 184, 0.08);
  --markdown-alert-note: #60a5fa;
  --markdown-alert-tip: #4ade80;
  --markdown-alert-important: #c084fc;
  --markdown-alert-warning: #fbbf24;
  --markdown-alert-caution: #f87171;
}

.plugin-markdown-view :deep(h2),
.plugin-markdown-view :deep(h3),
.plugin-markdown-view :deep(h4),
.plugin-markdown-view :deep(h5),
.plugin-markdown-view :deep(h6) {
  margin: 1.4em 0 0.5em;
  color: var(--markdown-heading-color);
}

.plugin-markdown-view :deep(h2:first-child),
.plugin-markdown-view :deep(h3:first-child) {
  margin-top: 0;
}

.plugin-markdown-view :deep(p),
.plugin-markdown-view :deep(li) {
  color: var(--markdown-text-color);
}

.plugin-markdown-view :deep(p) {
  margin: 0.85em 0;
}

.plugin-markdown-view :deep(a) {
  color: var(--markdown-link-color);
  font-weight: 600;
  text-decoration: underline;
  text-underline-offset: 3px;
}

.plugin-markdown-view :deep(a:hover) {
  color: var(--markdown-link-hover);
}

.plugin-markdown-view :deep(img) {
  max-width: 100%;
  border-radius: 8px;
}

.plugin-markdown-view :deep(:not(pre) > code) {
  color: var(--markdown-code-text);
  background: var(--markdown-code-bg);
  border: 1px solid var(--markdown-code-border);
  padding: 0.15em 0.35em;
  border-radius: 3px;
  font-size: 0.9em;
  font-family: var(--font-family-mono, monospace);
}

.plugin-markdown-view :deep(.markdown-code-block) {
  position: relative;
  margin: 1em 0;
  border: 1px solid var(--markdown-code-border);
  border-radius: 8px;
  background: var(--markdown-code-bg);
}

.plugin-markdown-view :deep(.markdown-copy-code) {
  position: absolute;
  top: 8px;
  right: 8px;
  z-index: 1;
  border: 1px solid var(--markdown-code-border);
  border-radius: 5px;
  padding: 4px 8px;
  color: var(--markdown-heading-color);
  background: var(--markdown-surface-bg);
  cursor: pointer;
  font-size: 12px;
  line-height: 1.2;
}

.plugin-markdown-view :deep(.markdown-copy-code:hover) {
  border-color: var(--markdown-link-color);
  color: var(--markdown-link-color);
}

.plugin-markdown-view :deep(pre) {
  margin: 0;
  padding: 40px 16px 14px;
  color: var(--markdown-code-text);
  background: transparent;
  overflow-x: auto;
}

.plugin-markdown-view :deep(pre code) {
  color: inherit;
  background: none;
  padding: 0;
  border: 0;
  font-family: var(--font-family-mono, monospace);
  font-size: 0.9em;
}

.plugin-markdown-view :deep(blockquote) {
  margin: 1em 0;
  padding-left: 1em;
  border-left: 4px solid var(--markdown-surface-border);
  color: var(--markdown-muted-color);
}

.plugin-markdown-view :deep(.markdown-alert) {
  margin: 1em 0;
  padding: 12px 16px;
  border-left: 4px solid var(--markdown-surface-border);
  border-radius: 0 8px 8px 0;
  background: var(--markdown-alert-bg);
  color: var(--markdown-text-color);
}

.plugin-markdown-view :deep(.markdown-alert-title) {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 700;
  font-size: 0.95em;
  margin-bottom: 4px;
}

.plugin-markdown-view :deep(.markdown-alert-note) {
  border-left-color: var(--markdown-alert-note);
}
.plugin-markdown-view :deep(.markdown-alert-note .markdown-alert-title) {
  color: var(--markdown-alert-note);
}

.plugin-markdown-view :deep(.markdown-alert-tip) {
  border-left-color: var(--markdown-alert-tip);
}
.plugin-markdown-view :deep(.markdown-alert-tip .markdown-alert-title) {
  color: var(--markdown-alert-tip);
}

.plugin-markdown-view :deep(.markdown-alert-important) {
  border-left-color: var(--markdown-alert-important);
}
.plugin-markdown-view :deep(.markdown-alert-important .markdown-alert-title) {
  color: var(--markdown-alert-important);
}

.plugin-markdown-view :deep(.markdown-alert-warning) {
  border-left-color: var(--markdown-alert-warning);
}
.plugin-markdown-view :deep(.markdown-alert-warning .markdown-alert-title) {
  color: var(--markdown-alert-warning);
}

.plugin-markdown-view :deep(.markdown-alert-caution) {
  border-left-color: var(--markdown-alert-caution);
}
.plugin-markdown-view :deep(.markdown-alert-caution .markdown-alert-title) {
  color: var(--markdown-alert-caution);
}

.plugin-markdown-view :deep(ul),
.plugin-markdown-view :deep(ol) {
  padding-left: 1.8em;
  margin: 0.85em 0;
}

.plugin-markdown-view :deep(table) {
  border-collapse: collapse;
  min-width: 100%;
  margin: 1em 0;
  display: block;
  overflow-x: auto;
}

.plugin-markdown-view :deep(th),
.plugin-markdown-view :deep(td) {
  border: 1px solid var(--markdown-table-border);
  padding: 8px;
  text-align: left;
  color: var(--markdown-text-color);
}

.plugin-markdown-view :deep(th) {
  background: var(--markdown-table-header);
  color: var(--markdown-heading-color);
}

.plugin-markdown-view :deep(tr:nth-child(even) td) {
  background: var(--markdown-table-row);
}
</style>
