<script setup lang="ts">
import { computed } from "vue";
import { NAlert, NButton, NCard, NIcon, NSpin, NTable, NTag } from "naive-ui";
import { RefreshOutline } from "@vicons/ionicons5";
import type { ReviewOperationsResponse } from "@/types/artifacts";
import {
  REVIEW_FRESHNESS_LABELS,
  REVIEW_HEALTH_STATUS_LABELS,
  reviewHealthReasonLabel,
  reviewToolLabel,
  reviewWorkerLabel,
} from "@/utils/reviewPolicy";
import { reviewRunTypeLabel } from "@/utils/artifacts";

const props = defineProps<{
  operations: ReviewOperationsResponse | null;
  loading: boolean;
  error?: string;
}>();

defineEmits<{ refresh: [] }>();

const queueCount = computed(
  () => props.operations?.metrics.queue.reduce((sum, item) => sum + item.count, 0) || 0,
);
const routingCount = computed(
  () => props.operations?.metrics.routing.reduce((sum, item) => sum + item.count, 0) || 0,
);

function healthType(status: string): "default" | "success" | "error" | "warning" {
  if (status === "ready" || status === "current") return "success";
  if (status === "degraded" || status === "stale") return "error";
  return "default";
}

function formatTime(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "-";
}

function formatDuration(milliseconds: number): string {
  return milliseconds >= 1000
    ? `${(milliseconds / 1000).toFixed(1)} s`
    : `${milliseconds.toFixed(0)} ms`;
}
</script>

<template>
  <section class="health-panel" aria-labelledby="review-health-title">
    <header class="health-panel__toolbar">
      <div>
        <p class="health-panel__eyebrow">审查工作台</p>
        <h2 id="review-health-title">审查健康</h2>
      </div>
      <NButton
        quaternary
        circle
        :loading="loading"
        aria-label="刷新审查健康"
        @click="$emit('refresh')"
      >
        <template #icon
          ><NIcon><RefreshOutline /></NIcon
        ></template>
      </NButton>
    </header>

    <NAlert v-if="error" type="error" :show-icon="false">{{ error }}</NAlert>

    <NSpin :show="loading">
      <template v-if="operations">
        <section class="health-section" aria-labelledby="worker-health-title">
          <h3 id="worker-health-title">Worker 与远端审查器状态</h3>
          <div class="worker-grid">
            <div
              v-for="worker in operations.health.workers"
              :key="worker.kind"
              class="worker-row"
              :class="{ 'worker-row--highlight': worker.kind === 'external_reviewer' }"
            >
              <div>
                <div class="worker-row__title">
                  <strong>{{ reviewWorkerLabel(worker.kind) }}</strong>
                  <NTag
                    v-if="worker.kind === 'external_reviewer'"
                    size="tiny"
                    type="info"
                    :bordered="false"
                  >
                    远端独立执行器
                  </NTag>
                </div>
                <span>活动执行 {{ worker.active_count }} / 容量 {{ worker.capacity }}</span>
                <span
                  >{{
                    worker.queue_length > 0 ? `${worker.queue_length} 排队` : "0 排队"
                  }}（排队数不计入活动执行数）</span
                >
                <span v-if="worker.reasons.length" class="cell-note">
                  原因：{{ worker.reasons.map(reviewHealthReasonLabel).join("、") }}
                </span>
              </div>
              <div class="worker-row__state">
                <NTag size="small" :type="healthType(worker.status)" :bordered="false">
                  {{ REVIEW_HEALTH_STATUS_LABELS[worker.status] }}（{{ worker.status }}）
                </NTag>
                <span>{{ worker.live_instances }} 在线 · {{ worker.stale_instances }} 失联</span>
                <span>{{ formatTime(worker.last_observed_at) }}</span>
              </div>
            </div>
          </div>
        </section>

        <section class="health-section" aria-labelledby="tool-health-title">
          <h3 id="tool-health-title">工具与规则库健康</h3>
          <div class="table-scroll">
            <NTable size="small" :single-line="false">
              <thead>
                <tr>
                  <th>组件</th>
                  <th>状态</th>
                  <th>版本</th>
                  <th>新鲜度与数据更新</th>
                  <th>观测时间</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="tool in operations.health.tools" :key="tool.name">
                  <td>
                    <strong>{{ reviewToolLabel(tool.name) }}</strong>
                    <span class="cell-note mono-cell">{{ tool.name }}</span>
                  </td>
                  <td>
                    <NTag size="small" :type="healthType(tool.status)" :bordered="false">
                      {{ REVIEW_HEALTH_STATUS_LABELS[tool.status] }}
                    </NTag>
                    <span v-if="tool.reasons.length" class="cell-note">
                      {{ tool.reasons.map(reviewHealthReasonLabel).join("、") }}
                    </span>
                  </td>
                  <td class="mono-cell">{{ tool.version || "-" }}</td>
                  <td>
                    <NTag size="small" :type="healthType(tool.freshness)" :bordered="false">
                      {{ REVIEW_FRESHNESS_LABELS[tool.freshness] }}
                    </NTag>
                    <span class="cell-note">数据更新：{{ formatTime(tool.data_updated_at) }}</span>
                  </td>
                  <td>{{ formatTime(tool.observed_at) }}</td>
                </tr>
              </tbody>
            </NTable>
          </div>
        </section>

        <section
          v-if="operations.metrics.available"
          class="health-section"
          aria-labelledby="metrics-title"
        >
          <h3 id="metrics-title">24 小时指标</h3>
          <div class="metrics-strip">
            <div>
              <span>人工等待</span
              ><strong>{{ operations.metrics.manual_wait.waiting_count }}</strong>
            </div>
            <div>
              <span>平均等待</span>
              <strong
                >{{ Math.round(operations.metrics.manual_wait.average_wait_seconds / 60) }}
                min</strong
              >
            </div>
            <div><span>队列项</span><strong>{{ queueCount }}</strong></div>
            <div><span>路由决定</span><strong>{{ routingCount }}</strong></div>
          </div>
          <div v-if="operations.metrics.stages.length" class="table-scroll">
            <NTable size="small">
              <thead>
                <tr>
                  <th>阶段</th>
                  <th>样本</th>
                  <th>失败</th>
                  <th>超时</th>
                  <th>平均</th>
                  <th>P95</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="stage in operations.metrics.stages" :key="stage.run_type">
                  <td>
                    <span>{{ reviewRunTypeLabel(stage.run_type) }}</span>
                    <span class="cell-note mono-cell">{{ stage.run_type }}</span>
                  </td>
                  <td>{{ stage.sample_count }}</td>
                  <td>{{ stage.failure_count }}</td>
                  <td>{{ stage.timeout_count }}</td>
                  <td>{{ formatDuration(stage.average_duration_ms) }}</td>
                  <td>{{ formatDuration(stage.p95_duration_ms) }}</td>
                </tr>
              </tbody>
            </NTable>
          </div>
        </section>
        <p v-else class="cell-note">当前指标不可用。</p>
      </template>
      <NCard v-else-if="!loading" size="small" :bordered="false">
        暂无审查健康数据，请刷新后重试。
      </NCard>
    </NSpin>
  </section>
</template>

<style scoped>
.health-panel {
  display: grid;
  gap: 18px;
  min-width: 0;
}

.health-panel__toolbar,
.worker-row__title {
  display: flex;
  align-items: center;
  gap: 12px;
}

.health-panel__toolbar {
  justify-content: space-between;
  min-height: 52px;
}

.health-panel__toolbar h2,
.health-panel__toolbar p,
.health-section h3 {
  margin: 0;
}

.health-panel__eyebrow,
.worker-row span,
.cell-note {
  color: var(--text-secondary);
  font-size: 12px;
}

.health-panel__eyebrow {
  font-weight: 700;
}

.health-section {
  display: grid;
  gap: 14px;
  padding: 18px 0;
  border-top: 1px solid var(--border-base);
}

.worker-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 10px;
}

.worker-row {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  padding: 14px;
  border: 1px solid var(--border-base);
  border-radius: 6px;
}

.worker-row--highlight {
  border-color: color-mix(in srgb, var(--primary-color) 45%, var(--border-base));
  background: color-mix(in srgb, var(--primary-color) 4%, transparent);
}

.worker-row > div,
.worker-row__state {
  display: grid;
  gap: 4px;
}

.worker-row__state {
  justify-items: end;
  text-align: right;
}

.table-scroll {
  min-width: 0;
  overflow-x: auto;
}

.table-scroll table {
  min-width: 720px;
}

.cell-note {
  display: block;
  margin-top: 3px;
}

.mono-cell {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}

.metrics-strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(120px, 1fr));
  border: 1px solid var(--border-base);
  border-radius: 6px;
}

.metrics-strip > div {
  display: grid;
  gap: 4px;
  padding: 14px;
}

.metrics-strip > div + div {
  border-left: 1px solid var(--border-base);
}

.metrics-strip span {
  color: var(--text-secondary);
  font-size: 12px;
}

.metrics-strip strong {
  font-size: 22px;
}

@media (max-width: 900px) {
  .worker-grid,
  .metrics-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 600px) {
  .metrics-strip {
    grid-template-columns: 1fr;
  }

  .metrics-strip > div + div {
    border-top: 1px solid var(--border-base);
    border-left: 0;
  }

  .worker-row {
    display: grid;
  }

  .worker-row__state {
    justify-items: start;
    text-align: left;
  }
}
</style>
