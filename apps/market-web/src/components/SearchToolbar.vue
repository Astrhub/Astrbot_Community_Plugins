<script setup lang="ts">
import { computed, shallowRef } from "vue";
import { NButton, NIcon, NSelect } from "naive-ui";
import type { SelectOption } from "naive-ui";
import {
  ArrowDownOutline,
  ArrowUpOutline,
  CloseCircle,
  SearchOutline,
  SyncOutline,
} from "@vicons/ionicons5";

const props = withDefaults(
  defineProps<{
    searchQuery?: string;
    currentPage?: number;
    sortBy?: string;
    sortDirection?: string;
    compact?: boolean;
    onHeader?: boolean;
    mobile?: boolean;
  }>(),
  {
    searchQuery: "",
    currentPage: 1,
    sortBy: "default",
    sortDirection: "asc",
    compact: false,
    onHeader: false,
    mobile: false,
  },
);

const emit = defineEmits<{
  "update:searchQuery": [value: string];
  "update:currentPage": [value: number];
  "update:sortBy": [value: string];
  "update:sortDirection": [value: string];
  refreshRandom: [];
}>();

const searchPlaceholder = computed(() =>
  props.mobile ? "搜索插件" : "搜索插件、标签、作者、描述...",
);
const isRandomSort = computed(() => props.sortBy === "random");
const sortOptions: SelectOption[] = [
  { label: "默认排序", value: "default" },
  { label: "随机推荐", value: "random" },
  { label: "按更新时间", value: "updated" },
  { label: "按上架时间", value: "listed" },
  { label: "按 Star", value: "stars" },
  { label: "按点赞", value: "likes" },
  { label: "按评论", value: "comments" },
];

const isComposing = shallowRef(false);

function resetPage(): void {
  if (props.currentPage > 1) emit("update:currentPage", 1);
}

function updateSearch(event: Event): void {
  if (isComposing.value) return;
  emit("update:searchQuery", (event.target as HTMLInputElement).value);
  resetPage();
}

function handleCompositionEnd(event: CompositionEvent): void {
  isComposing.value = false;
  emit("update:searchQuery", (event.target as HTMLInputElement).value);
  resetPage();
}

function clearSearch(): void {
  emit("update:searchQuery", "");
  resetPage();
}

function updateSort(value: string): void {
  emit("update:sortBy", value);
  resetPage();
}

function handleDirectionAction(): void {
  if (isRandomSort.value) {
    emit("refreshRandom");
    return;
  }
  emit("update:sortDirection", props.sortDirection === "asc" ? "desc" : "asc");
  resetPage();
}
</script>

<template>
  <div
    class="search-toolbar"
    :class="{
      'search-toolbar--compact': compact,
      'search-toolbar--header': onHeader,
      'search-toolbar--mobile': mobile,
    }"
  >
    <label class="search-field">
      <n-icon class="search-icon"><search-outline /></n-icon>
      <input
        :value="searchQuery"
        type="search"
        name="plugin-search"
        maxlength="128"
        :placeholder="searchPlaceholder"
        aria-label="搜索插件"
        autocomplete="off"
        spellcheck="false"
        @compositionstart="isComposing = true"
        @compositionend="handleCompositionEnd"
        @input="updateSearch"
      />
      <button
        v-if="searchQuery"
        type="button"
        class="clear-button"
        aria-label="清除搜索"
        @click="clearSearch"
      >
        <n-icon><close-circle /></n-icon>
      </button>
    </label>

    <n-select
      :value="sortBy"
      :options="sortOptions"
      aria-label="排序方式"
      class="toolbar-select sort-select"
      @update:value="updateSort"
    />
    <n-button
      quaternary
      class="direction-button"
      :title="
        isRandomSort ? '换一批随机推荐' : sortDirection === 'asc' ? '切换为倒序' : '切换为正序'
      "
      :aria-label="
        isRandomSort ? '换一批随机推荐' : sortDirection === 'asc' ? '切换为倒序' : '切换为正序'
      "
      @click="handleDirectionAction"
    >
      <template #icon>
        <n-icon>
          <sync-outline v-if="isRandomSort" />
          <arrow-up-outline v-else-if="sortDirection === 'asc'" />
          <arrow-down-outline v-else />
        </n-icon>
      </template>
    </n-button>
  </div>
</template>

<style scoped>
.search-toolbar {
  min-width: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 142px 52px;
  grid-template-areas: "search sort direction";
  align-items: stretch;
  background: var(--bg-card);
}

.sort-select {
  grid-area: sort;
}

.direction-button {
  grid-area: direction;
}

.search-field {
  grid-area: search;
  min-width: 0;
  height: 50px;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 18px;
  color: var(--text-tertiary);
  background: transparent;
}

.search-field:focus-within {
  color: var(--primary-color);
  box-shadow: inset 0 -2px var(--primary-color);
}

.search-icon {
  flex: 0 0 auto;
  font-size: 18px;
}

.search-field input {
  appearance: none;
  min-width: 0;
  width: 100%;
  height: 100%;
  padding: 0;
  color: var(--text-primary);
  font: inherit;
  font-size: 14px;
  background: transparent;
  border: 0;
  outline: 0;
}

.search-field input::-webkit-search-cancel-button {
  appearance: none;
  -webkit-appearance: none;
}

.search-field input::placeholder {
  color: var(--text-tertiary);
  opacity: 0.8;
}

.clear-button {
  width: 28px;
  height: 28px;
  display: inline-grid;
  flex: 0 0 auto;
  padding: 0;
  place-items: center;
  color: var(--text-tertiary);
  background: transparent;
  border: 0;
  cursor: pointer;
}

.clear-button:hover,
.clear-button:focus-visible {
  color: var(--primary-color);
  outline: 0;
}

.toolbar-select,
.direction-button {
  min-width: 0;
  height: 50px;
  border-left: 1px solid var(--border-base);
  border-radius: 0 !important;
}

.direction-button {
  color: var(--text-secondary);
}

:deep(.toolbar-select .n-base-selection),
:deep(.toolbar-select .n-base-selection-label),
:deep(.toolbar-select .n-base-selection-overlay) {
  height: 50px !important;
  min-height: 50px !important;
  background: transparent !important;
  border: 0 !important;
  border-radius: 0 !important;
  box-shadow: none !important;
}

:deep(.toolbar-select .n-base-selection-label) {
  padding: 0 16px !important;
}

:deep(.toolbar-select .n-base-selection__border),
:deep(.toolbar-select .n-base-selection__state-border) {
  display: none !important;
}

:deep(.toolbar-select .n-base-selection-input__content),
:deep(.toolbar-select .n-base-selection-placeholder) {
  color: var(--text-secondary) !important;
  font-size: 13px !important;
}

:deep(.toolbar-select:hover),
.direction-button:hover {
  background: var(--bg-hover) !important;
}

@media (max-width: 1180px) {
  .search-toolbar {
    grid-template-columns: minmax(0, 1fr) 124px 48px;
  }
}

@media (max-width: 820px) {
  .search-toolbar {
    grid-template-columns: minmax(0, 1fr) 46px;
    grid-template-areas:
      "search search"
      "sort direction";
    border: 1px solid var(--border-base);
  }

  .search-field {
    border-bottom: 1px solid var(--border-base);
  }

  .sort-select {
    border-top: 0;
    border-left: 0;
  }
}

@media (max-width: 520px) {
  .search-toolbar {
    grid-template-columns: minmax(0, 1fr) 44px;
  }

  .search-field {
    padding-right: 10px;
    padding-left: 12px;
  }
}
</style>
