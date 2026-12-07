<script setup lang="ts">
import { NTag } from "naive-ui";
import { useRoute, useRouter } from "vue-router";
import { reviewArtifactLocation } from "@/composables/useReviewSelection";
import type { PluginArtifact } from "@/types/artifacts";
import {
  PUBLICATION_STATUS_LABELS,
  REVIEW_STATUS_LABELS,
  RISK_LABELS,
  formatArtifactTime,
  reviewTagType,
  riskTagType,
} from "@/utils/artifacts";

const props = defineProps<{ artifacts: PluginArtifact[]; selectedId: string; grouped?: boolean }>();
const emit = defineEmits<{ select: [artifactId: string] }>();
const route = useRoute();
const router = useRouter();

function versionHref(id: string): string {
  const target = id === props.selectedId ? route.fullPath : reviewArtifactLocation(route, id);
  return router.resolve(target).href;
}

function select(event: MouseEvent, id: string) {
  if (props.grouped) {
    const modified = event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
    if (event.defaultPrevented || event.button !== 0 || modified) return;
    event.preventDefault();
  }
  emit("select", id);
}
</script>

<template>
  <component
    :is="grouped ? 'a' : 'button'"
    v-for="artifact in artifacts"
    :key="artifact.id"
    :href="grouped ? versionHref(artifact.id) : undefined"
    :type="grouped ? undefined : 'button'"
    class="artifact-row"
    :class="{ 'artifact-row--selected': artifact.id === selectedId }"
    :aria-current="artifact.id === selectedId ? 'true' : undefined"
    @click="select($event, artifact.id)"
  >
    <strong>
      {{ grouped ? artifact.version || "版本待解析" : artifact.plugin_name || artifact.plugin_id }}
    </strong>
    <span class="artifact-row__version">
      <template v-if="!grouped">{{ artifact.version || "版本待解析" }} · </template>
      {{ artifact.source_type }}
    </span>
    <span class="artifact-row__tags">
      <NTag size="tiny" :type="reviewTagType(artifact.review_status)">
        {{ REVIEW_STATUS_LABELS[artifact.review_status] }}
      </NTag>
      <NTag size="tiny" :type="riskTagType(artifact.risk_level)">
        {{ RISK_LABELS[artifact.risk_level] }}
      </NTag>
      <NTag
        v-if="['publish_failed', 'revoke_failed'].includes(artifact.publication_status)"
        size="tiny"
        type="error"
      >
        {{ PUBLICATION_STATUS_LABELS[artifact.publication_status] }}
      </NTag>
    </span>
    <time>{{ formatArtifactTime(artifact.created_at) }}</time>
  </component>
</template>

<style scoped>
.artifact-row {
  display: grid;
  width: 100%;
  gap: 6px;
  padding: 12px 18px;
  border: 0;
  border-bottom: 1px solid var(--border-base);
  background: transparent;
  color: var(--text-primary);
  text-align: left;
  box-sizing: border-box;
  text-decoration: none;
  overflow-wrap: anywhere;
  cursor: pointer;
}
.artifact-row:hover,
.artifact-row--selected {
  background: var(--hover-color);
}
.artifact-row--selected {
  box-shadow: inset 3px 0 var(--primary-color);
}
.artifact-row__version,
.artifact-row time {
  color: var(--text-secondary);
  font-size: 12px;
}
.artifact-row__tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
</style>
