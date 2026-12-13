<script setup lang="ts">
import { computed } from "vue";
import { useExternalOpenConfirm } from "@/composables/useExternalOpenConfirm";
import { extractExternalBioLinkHref, renderSafeUserBioMarkdown } from "@/utils/userBioMarkdown";

const props = defineProps<{
  bio: string;
}>();

const { confirmExternalOpen } = useExternalOpenConfirm();

const renderedHtml = computed(() => renderSafeUserBioMarkdown(props.bio));

function handleClick(event: MouseEvent): void {
  const externalHref = extractExternalBioLinkHref(event);
  if (!externalHref) return;
  event.preventDefault();
  confirmExternalOpen(externalHref);
}
</script>

<template>
  <div v-if="renderedHtml" class="user-bio-markdown" @click="handleClick" v-html="renderedHtml" />
</template>

<style scoped>
.user-bio-markdown {
  color: var(--bio-text-color);
  font-size: 14px;
  line-height: 1.65;
  overflow-wrap: anywhere;
  --bio-text-color: var(--text-secondary, #52525b);
  --bio-muted-color: var(--text-tertiary, #71717a);
  --bio-border-color: var(--border-base, #dfe3e8);
  --bio-link-color: #1d4ed8;
  --bio-link-hover: #1e40af;
  --bio-code-bg: #f1f5f9;
  --bio-code-text: #0f172a;
  --bio-code-border: #cbd5e1;
}

:global(.dark) .user-bio-markdown {
  --bio-text-color: var(--text-secondary, #d4d4d8);
  --bio-muted-color: var(--text-tertiary, #a1a1aa);
  --bio-border-color: var(--border-base, #2d323b);
  --bio-link-color: #93c5fd;
  --bio-link-hover: #bfdbfe;
  --bio-code-bg: #0b1220;
  --bio-code-text: #e2e8f0;
  --bio-code-border: #334155;
}

.user-bio-markdown :deep(> :first-child) {
  margin-top: 0;
}

.user-bio-markdown :deep(> :last-child) {
  margin-bottom: 0;
}

.user-bio-markdown :deep(p) {
  margin: 0.55em 0;
}

.user-bio-markdown :deep(ul),
.user-bio-markdown :deep(ol) {
  margin: 0.55em 0;
  padding-left: 1.5em;
}

.user-bio-markdown :deep(li + li) {
  margin-top: 0.25em;
}

.user-bio-markdown :deep(blockquote) {
  margin: 0.55em 0;
  padding-left: 0.9em;
  border-left: 3px solid var(--bio-border-color);
  color: var(--bio-muted-color);
}

.user-bio-markdown :deep(a) {
  color: var(--bio-link-color);
  font-weight: 500;
  text-decoration: underline;
  text-underline-offset: 3px;
}

.user-bio-markdown :deep(a:hover) {
  color: var(--bio-link-hover);
}

.user-bio-markdown :deep(code) {
  color: var(--bio-code-text);
  background: var(--bio-code-bg);
  border: 1px solid var(--bio-code-border);
  padding: 0.1em 0.35em;
  border-radius: 3px;
  font-size: 0.9em;
  font-family: var(--font-family-mono, monospace);
}
</style>
