<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { NButton, NIcon, NInput, NInputNumber, NModal } from "naive-ui";
import { AddOutline, RefreshOutline, TrashOutline } from "@vicons/ionicons5";
import { buildMarkdownTable, type MarkdownTableAlign } from "@/utils/commentMarkdown";

const MIN_COLS = 1;
const MAX_COLS = 8;
const MIN_ROWS = 1;
const MAX_ROWS = 20;
const DEFAULT_COLS = 3;
const DEFAULT_ROWS = 2;

const ALIGN_ORDER: readonly MarkdownTableAlign[] = ["left", "center", "right"];
const ALIGN_LABELS: Record<MarkdownTableAlign, string> = {
  left: "左对齐",
  center: "居中",
  right: "右对齐",
};

const show = defineModel<boolean>("show", { default: false });

const emit = defineEmits<{
  insert: [markdown: string];
}>();

const headers = ref<string[]>([]);
const alignments = ref<MarkdownTableAlign[]>([]);
const rows = ref<string[][]>([]);

const colCount = computed(() => headers.value.length);
const rowCount = computed(() => rows.value.length);
const modalStyle = { width: "min(780px, calc(100vw - 24px))" };

function clampCount(value: number | null, min: number, max: number, fallback: number): number {
  if (typeof value !== "number" || !Number.isFinite(value)) return fallback;
  return Math.min(max, Math.max(min, Math.trunc(value)));
}

function resetTable(): void {
  headers.value = Array.from({ length: DEFAULT_COLS }, () => "");
  alignments.value = Array.from({ length: DEFAULT_COLS }, () => "left");
  rows.value = Array.from({ length: DEFAULT_ROWS }, () =>
    Array.from({ length: DEFAULT_COLS }, () => ""),
  );
}

resetTable();

watch(show, (open) => {
  if (open) {
    resetTable();
  }
});

function setColCount(next: number | null): void {
  const target = clampCount(next, MIN_COLS, MAX_COLS, colCount.value);
  if (target === colCount.value) return;

  if (target > colCount.value) {
    const added = target - colCount.value;
    headers.value = [...headers.value, ...Array.from({ length: added }, () => "")];
    alignments.value = [
      ...alignments.value,
      ...Array.from({ length: added }, () => "left" as const),
    ];
    rows.value = rows.value.map((row) => [...row, ...Array.from({ length: added }, () => "")]);
    return;
  }

  headers.value = headers.value.slice(0, target);
  alignments.value = alignments.value.slice(0, target);
  rows.value = rows.value.map((row) => row.slice(0, target));
}

function setRowCount(next: number | null): void {
  const target = clampCount(next, MIN_ROWS, MAX_ROWS, rowCount.value);
  if (target === rowCount.value) return;

  if (target > rowCount.value) {
    const added = target - rowCount.value;
    rows.value = [
      ...rows.value,
      ...Array.from({ length: added }, () => Array.from({ length: colCount.value }, () => "")),
    ];
    return;
  }

  rows.value = rows.value.slice(0, target);
}

function addColumn(): void {
  setColCount(colCount.value + 1);
}

function removeColumn(colIndex: number): void {
  if (colCount.value <= MIN_COLS) return;
  headers.value = headers.value.filter((_, index) => index !== colIndex);
  alignments.value = alignments.value.filter((_, index) => index !== colIndex);
  rows.value = rows.value.map((row) => row.filter((_, index) => index !== colIndex));
}

function addRow(): void {
  setRowCount(rowCount.value + 1);
}

function removeRow(rowIndex: number): void {
  if (rowCount.value <= MIN_ROWS) return;
  rows.value = rows.value.filter((_, index) => index !== rowIndex);
}

function cycleAlignment(colIndex: number): void {
  const current = alignments.value[colIndex] ?? "left";
  const nextIndex = (ALIGN_ORDER.indexOf(current) + 1) % ALIGN_ORDER.length;
  alignments.value = alignments.value.map((item, index) =>
    index === colIndex ? ALIGN_ORDER[nextIndex] : item,
  );
}

function clearCells(): void {
  headers.value = headers.value.map(() => "");
  rows.value = rows.value.map((row) => row.map(() => ""));
}

function handleConfirm(): void {
  const markdown = buildMarkdownTable({
    headers: headers.value,
    alignments: alignments.value,
    rows: rows.value,
  });
  emit("insert", markdown);
  show.value = false;
}

function handleCancel(): void {
  show.value = false;
}

function handleModalKeydown(event: KeyboardEvent): void {
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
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
    title="插入表格"
    :bordered="false"
    :auto-focus="false"
    :style="modalStyle"
    class="comment-table-modal"
  >
    <div class="comment-table-modal-body" @keydown="handleModalKeydown">
      <div class="comment-table-toolbar">
        <div class="comment-table-dimensions">
          <label class="comment-table-dim-field">
            <span class="comment-table-dim-label">列数</span>
            <NInputNumber
              :value="colCount"
              :min="MIN_COLS"
              :max="MAX_COLS"
              size="small"
              class="comment-table-dim-input"
              aria-label="表格列数"
              @update:value="setColCount"
            />
          </label>
          <label class="comment-table-dim-field">
            <span class="comment-table-dim-label">行数</span>
            <NInputNumber
              :value="rowCount"
              :min="MIN_ROWS"
              :max="MAX_ROWS"
              size="small"
              class="comment-table-dim-input"
              aria-label="表格行数"
              @update:value="setRowCount"
            />
          </label>
        </div>

        <div class="comment-table-actions">
          <NButton
            size="small"
            secondary
            :disabled="colCount >= MAX_COLS"
            data-testid="table-add-col"
            @click="addColumn"
          >
            <template #icon>
              <NIcon><AddOutline /></NIcon>
            </template>
            加一列
          </NButton>
          <NButton
            size="small"
            secondary
            :disabled="rowCount >= MAX_ROWS"
            data-testid="table-add-row"
            @click="addRow"
          >
            <template #icon>
              <NIcon><AddOutline /></NIcon>
            </template>
            加一行
          </NButton>
          <NButton size="small" tertiary data-testid="table-clear-cells" @click="clearCells">
            <template #icon>
              <NIcon><RefreshOutline /></NIcon>
            </template>
            清空内容
          </NButton>
        </div>
      </div>

      <p class="comment-table-hint">
        留空的表头将默认生成“列 1、列 2…”，支持按 Ctrl / Cmd + Enter 快速插入。
      </p>

      <div class="comment-table-grid-scroll">
        <table class="comment-table-grid">
          <thead>
            <tr>
              <th class="comment-table-corner" scope="col">#</th>
              <th v-for="(_, colIndex) in headers" :key="`col-${colIndex}`" scope="col">
                <div class="comment-table-col-meta">
                  <span class="comment-table-col-title">列 {{ colIndex + 1 }}</span>
                  <div class="comment-table-col-controls">
                    <NButton
                      size="tiny"
                      quaternary
                      :data-testid="`table-align-${colIndex}`"
                      @click="cycleAlignment(colIndex)"
                    >
                      {{ ALIGN_LABELS[alignments[colIndex] ?? "left"] }}
                    </NButton>
                    <NButton
                      size="tiny"
                      quaternary
                      type="error"
                      :disabled="colCount <= MIN_COLS"
                      :aria-label="`删除列 ${colIndex + 1}`"
                      :data-testid="`table-remove-col-${colIndex}`"
                      @click="removeColumn(colIndex)"
                    >
                      <template #icon>
                        <NIcon><TrashOutline /></NIcon>
                      </template>
                    </NButton>
                  </div>
                </div>
                <NInput
                  v-model:value="headers[colIndex]"
                  size="small"
                  :placeholder="`表头 ${colIndex + 1}`"
                  :data-testid="`table-header-input-${colIndex}`"
                />
              </th>
              <th class="comment-table-row-action-head" scope="col">
                <span class="comment-table-sr-only">操作</span>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, rowIndex) in rows" :key="`row-${rowIndex}`">
              <th class="comment-table-row-index" scope="row">{{ rowIndex + 1 }}</th>
              <td v-for="(__, colIndex) in headers" :key="`cell-${rowIndex}-${colIndex}`">
                <NInput
                  v-model:value="row[colIndex]"
                  size="small"
                  placeholder="输入内容"
                  :data-testid="`table-cell-input-${rowIndex}-${colIndex}`"
                />
              </td>
              <td class="comment-table-row-action">
                <NButton
                  size="tiny"
                  quaternary
                  type="error"
                  :disabled="rowCount <= MIN_ROWS"
                  :aria-label="`删除第 ${rowIndex + 1} 行`"
                  :data-testid="`table-remove-row-${rowIndex}`"
                  @click="removeRow(rowIndex)"
                >
                  <template #icon>
                    <NIcon><TrashOutline /></NIcon>
                  </template>
                </NButton>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <template #footer>
      <div class="comment-table-footer">
        <span class="comment-table-summary"
          >共 {{ colCount }} 列 × {{ rowCount }} 行（不含表头）</span
        >
        <div class="comment-table-footer-buttons">
          <NButton data-testid="table-cancel" @click="handleCancel">取消</NButton>
          <NButton type="primary" data-testid="table-confirm" @click="handleConfirm">
            插入表格
          </NButton>
        </div>
      </div>
    </template>
  </NModal>
</template>

<style scoped>
.comment-table-modal-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.comment-table-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 12px;
}

.comment-table-dimensions,
.comment-table-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.comment-table-dim-field {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.comment-table-dim-label {
  font-size: 13px;
  color: var(--text-secondary);
  white-space: nowrap;
}

.comment-table-dim-input {
  width: 92px;
}

.comment-table-hint {
  margin: 0;
  font-size: 12px;
  color: var(--text-tertiary);
}

.comment-table-grid-scroll {
  max-height: 360px;
  overflow: auto;
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: var(--bg-card);
}

.comment-table-grid {
  width: 100%;
  min-width: max-content;
  border-collapse: collapse;
}

.comment-table-grid th,
.comment-table-grid td {
  padding: 8px;
  border-right: 1px solid var(--border-base);
  border-bottom: 1px solid var(--border-base);
  vertical-align: middle;
}

.comment-table-grid thead th {
  background: var(--bg-hover);
  text-align: left;
  min-width: 148px;
}

.comment-table-grid tbody tr:last-child th,
.comment-table-grid tbody tr:last-child td {
  border-bottom: none;
}

.comment-table-grid tr th:last-child,
.comment-table-grid tr td:last-child {
  border-right: none;
}

.comment-table-grid thead th.comment-table-corner,
.comment-table-grid thead th.comment-table-row-action-head,
.comment-table-row-index,
.comment-table-row-action {
  width: 44px;
  min-width: 44px;
  text-align: center;
}

.comment-table-corner,
.comment-table-row-index {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-tertiary);
  background: var(--bg-hover);
}

.comment-table-col-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 6px;
}

.comment-table-col-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-primary);
}

.comment-table-col-controls {
  display: inline-flex;
  align-items: center;
  gap: 2px;
}

.comment-table-footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 12px;
}

.comment-table-summary {
  font-size: 12px;
  color: var(--text-tertiary);
}

.comment-table-footer-buttons {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

.comment-table-sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
}
</style>
