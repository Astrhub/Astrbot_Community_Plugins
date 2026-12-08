<script setup lang="ts">
import { computed } from "vue";
import type { RouteLocationRaw } from "vue-router";

export interface CategoryFilterOption {
  label: string;
  value: string;
  count?: number;
  to?: RouteLocationRaw;
}

const props = defineProps<{
  modelValue: string;
  options: CategoryFilterOption[];
}>();

const emit = defineEmits<{
  "update:modelValue": [value: string];
}>();

const hasCategories = computed(() => props.options.some((option) => option.value !== "all"));
</script>

<template>
  <nav v-if="hasCategories" class="category-filter" aria-label="插件官方分类筛选">
    <div class="category-filter__list">
      <template v-for="option in options" :key="option.value">
        <router-link
          v-if="option.to"
          :to="option.to"
          class="category-chip"
          :class="{ 'is-active': option.value === modelValue }"
          :aria-current="option.value === modelValue ? 'true' : undefined"
        >
          <span class="category-chip__label">{{ option.label }}</span>
          <small v-if="option.count !== undefined" class="category-chip__count">{{
            option.count
          }}</small>
        </router-link>
        <button
          v-else
          type="button"
          class="category-chip"
          :class="{ 'is-active': option.value === modelValue }"
          :aria-pressed="option.value === modelValue"
          @click="emit('update:modelValue', option.value)"
        >
          <span class="category-chip__label">{{ option.label }}</span>
          <small v-if="option.count !== undefined" class="category-chip__count">{{
            option.count
          }}</small>
        </button>
      </template>
    </div>
  </nav>
</template>

<style scoped>
.category-filter {
  padding: 12px 24px;
  background: var(--bg-card);
  border-bottom: 1px solid var(--border-base);
}

.category-filter__list {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.category-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 32px;
  padding: 5px 12px;
  border: 1px solid var(--border-base);
  border-radius: 999px;
  background: var(--bg-base);
  color: var(--text-secondary);
  font: inherit;
  font-size: 12.5px;
  line-height: 1.3;
  text-decoration: none;
  white-space: nowrap;
  cursor: pointer;
  transition:
    color 0.16s ease,
    border-color 0.16s ease,
    background-color 0.16s ease;
}

.category-chip:hover {
  color: var(--primary-color);
  border-color: var(--border-hover);
}

.category-chip:focus-visible {
  outline: 2px solid var(--primary-color);
  outline-offset: 2px;
}

.category-chip.is-active {
  color: var(--primary-color);
  background: var(--primary-light);
  border-color: var(--primary-color);
  font-weight: 600;
}

.category-chip__count {
  opacity: 0.72;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}

@media (max-width: 680px) {
  .category-filter {
    padding: 10px 16px;
  }

  .category-filter__list {
    flex-wrap: nowrap;
    overflow-x: auto;
    scrollbar-width: none;
    -webkit-overflow-scrolling: touch;
  }

  .category-filter__list::-webkit-scrollbar {
    display: none;
  }

  .category-chip {
    flex: 0 0 auto;
  }
}
</style>
