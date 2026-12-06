<script setup lang="ts">
import { NButton } from "naive-ui";

defineProps<{ label: string; page: number; hasMore: boolean; loading: boolean }>();
defineEmits<{ change: [page: number] }>();
</script>

<template>
  <nav v-if="page > 1 || hasMore" class="queue-pager" :aria-label="`${label}分页`">
    <NButton
      size="small"
      quaternary
      :aria-label="`上一页${label}`"
      :disabled="loading || page === 1"
      @click="$emit('change', page - 1)"
    >
      上一页
    </NButton>
    <span>第 {{ page }} 页</span>
    <NButton
      size="small"
      quaternary
      :aria-label="`下一页${label}`"
      :disabled="loading || !hasMore"
      @click="$emit('change', page + 1)"
    >
      下一页
    </NButton>
  </nav>
</template>

<style scoped>
.queue-pager {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: space-between;
  gap: 4px;
  padding: 6px 10px;
  border-top: 1px solid var(--border-base);
  color: var(--text-secondary);
  font-size: 12px;
}
</style>
