<script setup lang="ts">
import { computed } from "vue";
import {
  NAlert,
  NButton,
  NCard,
  NDescriptions,
  NDescriptionsItem,
  NEmpty,
  NIcon,
  NSpin,
  NTag,
} from "naive-ui";
import { CodeSlashOutline } from "@vicons/ionicons5";
import type { ArtifactDetail, ArtifactFinding } from "@/types/artifacts";
import {
  EXTERNAL_REVIEW_STATE_LABELS,
  PUBLICATION_STATUS_LABELS,
  REVIEW_STATUS_LABELS,
  RISK_LABELS,
  externalReviewPhaseLabel,
  externalReviewPhaseTagType,
  externalReviewReasonLabel,
  formatArtifactTime,
  formatBytes,
  formatDurationBetween,
  isLegacyReviewRunType,
  reviewRunTypeLabel,
  reviewTagType,
  riskTagType,
} from "@/utils/artifacts";
import { reviewPolicyStageLabel } from "@/utils/reviewPolicy";
import { resolvePluginCredits } from "@/utils/pluginCredits";

const props = defineProps<{
  detail: ArtifactDetail | null;
  loading: boolean;
}>();
defineEmits<{
  openFinding: [finding: ArtifactFinding];
}>();

const pluginInfo = computed(() => {
  const metadata = props.detail?.plugin_metadata;
  const { authorName } = resolvePluginCredits(metadata ?? {});
  const signature = metadata?.author.trim() || "";
  const fromPackage = metadata?.source === "precheck";
  return {
    description: metadata?.desc || "暂无简介",
    author:
      signature && signature.toLowerCase() !== authorName.toLowerCase()
        ? `${authorName}（${fromPackage ? "包内署名" : "登记署名"}：${signature}）`
        : authorName || "暂无作者",
    source: metadata ? `资料来源：${fromPackage ? "候选包预检" : "市场登记"}` : "",
  };
});

const sortedFindings = computed(() => {
  const order = { critical: 5, high: 4, medium: 3, low: 2, info: 1 };
  return [...(props.detail?.findings || [])].sort(
    (left, right) => order[right.severity] - order[left.severity],
  );
});

const externalReview = computed(() => props.detail?.external_review ?? null);
const policyIncompatible = computed(
  () =>
    props.detail?.policy_compatible === false || externalReview.value?.policy_compatible === false,
);
const incompatibleStages = computed(() => {
  const topLevel = props.detail?.incompatible_stages || [];
  if (topLevel.length) return topLevel;
  return externalReview.value?.incompatible_stages || [];
});

const externalExecutionDuration = computed(() => {
  const review = externalReview.value;
  if (!review) return "—";
  if (review.started_at && review.finished_at) {
    return formatDurationBetween(review.started_at, review.finished_at);
  }
  if (review.queued_at && review.finished_at) {
    return formatDurationBetween(review.queued_at, review.finished_at);
  }
  return "—";
});

const routingCoverage = computed(() => {
  const coverage = asRecord(props.detail?.artifact.review_coverage);
  return asRecord(coverage.routing);
});

const routeReasons = computed(() =>
  Array.isArray(routingCoverage.value.reason_codes)
    ? routingCoverage.value.reason_codes.map(String)
    : [],
);

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function runTarget(run: ArtifactDetail["runs"][number]): string {
  const coverage = asRecord(run.coverage);
  if (coverage.stage_name === "runtime:shadow" || coverage.stage_name === "runtime:minimum") {
    const selection = asRecord(coverage.runtime_selection);
    const mode = coverage.stage_name === "runtime:shadow" ? "影子检查 · " : "";
    if (selection.error === "invalid_astrbot_specifier") {
      return `${mode}astrbot_version 格式无效，请使用 >=4.16 等 PEP 440 范围`;
    }
    const target = selection.reason === "baseline" ? "回退基线（非最低版）" : "最低匹配稳定版";
    const state = coverage.outcome === "degraded" ? " · 平台未能验证" : "";
    const diagnostic =
      selection.diagnostic === "non_string_ignored" ? " · 声明不是字符串，按未声明处理" : "";
    return `${mode}${target} ${selection.astrbot || "未选定"}${state}${diagnostic}`;
  }
  const target = coverage.target_status || coverage.stage_name || coverage.outcome;
  return target ? String(target) : "coverage 待生成";
}

function showRunAstrbotVersion(run: ArtifactDetail["runs"][number]): boolean {
  if (!run.astrbot_version) return false;
  const coverage = asRecord(run.coverage);
  if (coverage.stage_name !== "runtime:shadow" && coverage.stage_name !== "runtime:minimum") {
    return true;
  }
  const selection = asRecord(coverage.runtime_selection);
  return String(selection.astrbot || "") !== String(run.astrbot_version);
}

function runTool(run: ArtifactDetail["runs"][number]): string {
  const name = run.tool_name || run.model || "未记录工具";
  const version = run.tool_version || "";
  return version ? `${name} ${version}` : name;
}

function runStatusLabel(status: ArtifactDetail["runs"][number]["status"]): string {
  return {
    queued: "排队中",
    running: "执行中",
    succeeded: "已完成",
    failed: "失败",
    timed_out: "超时",
    cancelled: "已取消",
  }[status];
}

function isShadowRun(run: ArtifactDetail["runs"][number]): boolean {
  const coverage = asRecord(run.coverage);
  return (
    coverage.stage_name === "runtime:shadow" ||
    run.label === "影子检查（不参与审核）" ||
    run.tool_name === "runtime-shadow"
  );
}
</script>

<template>
  <NSpin :show="loading">
    <NEmpty v-if="!detail" class="summary-empty" description="选择一个版本查看审查结果" />
    <div v-else class="summary-grid">
      <NCard title="版本摘要" size="small">
        <template #header-extra>
          <div class="summary-tags">
            <NTag :type="reviewTagType(detail.artifact.review_status)">
              {{ REVIEW_STATUS_LABELS[detail.artifact.review_status] }}
            </NTag>
            <NTag :type="riskTagType(detail.artifact.risk_level)">
              {{ RISK_LABELS[detail.artifact.risk_level] }}
            </NTag>
          </div>
        </template>
        <NDescriptions label-placement="left" :column="2" bordered size="small">
          <NDescriptionsItem label="插件">
            {{ detail.artifact.plugin_name || detail.artifact.plugin_id }}
          </NDescriptionsItem>
          <NDescriptionsItem label="候选版本">
            {{ detail.artifact.version || "待解析" }}
          </NDescriptionsItem>
          <NDescriptionsItem label="仓库最新版本">
            {{ detail.artifact.repo_version || "尚未同步" }}
          </NDescriptionsItem>
          <NDescriptionsItem label="当前 CDN 版本">
            {{ detail.artifact.published_version || "未发布" }}
          </NDescriptionsItem>
          <NDescriptionsItem label="来源">
            {{ detail.artifact.source_type }}
            <span v-if="detail.artifact.source_ref"> · {{ detail.artifact.source_ref }}</span>
          </NDescriptionsItem>
          <NDescriptionsItem label="包大小">
            {{ formatBytes(detail.artifact.size_bytes) }}
          </NDescriptionsItem>
          <NDescriptionsItem label="发布状态">
            {{ PUBLICATION_STATUS_LABELS[detail.artifact.publication_status] }}
            <template v-if="detail.artifact.publication_status === 'published'">
              （{{
                detail.artifact.id === detail.artifact.current_artifact_id ? "当前 CDN" : "历史包"
              }}）
            </template>
            <template v-if="detail.artifact.can_retry_publish">（发布任务失败，可重试）</template>
          </NDescriptionsItem>
          <NDescriptionsItem label="提交时间">
            {{ formatArtifactTime(detail.artifact.created_at) }}
          </NDescriptionsItem>
          <NDescriptionsItem label="简介" :span="2">
            <span class="plugin-description">{{ pluginInfo.description }}</span>
            <small v-if="pluginInfo.source" class="plugin-source">{{ pluginInfo.source }}</small>
          </NDescriptionsItem>
          <NDescriptionsItem label="作者" :span="2">{{ pluginInfo.author }}</NDescriptionsItem>
        </NDescriptions>
        <NAlert
          v-if="detail.artifact.matches_repo_version === false"
          class="version-warning"
          type="warning"
          :bordered="false"
        >
          本包版本与仓库最新版本不同。审查使用选中的包，发布历史版本不会替换当前 CDN 版本。
        </NAlert>
        <NAlert
          v-if="detail.artifact.suggested_category"
          class="version-warning"
          type="info"
          :bordered="false"
        >
          <strong>自动审查建议：</strong>
          分类 {{ detail.artifact.suggested_category }}
          <template v-if="detail.artifact.category_confidence != null">
            （置信度 {{ Math.round(detail.artifact.category_confidence * 100) }}%）
          </template>
          <span v-if="detail.artifact.category_reason">
            · {{ detail.artifact.category_reason }}</span
          >
        </NAlert>
        <NAlert
          v-if="routingCoverage.route"
          class="version-warning"
          :type="routingCoverage.route === 'auto_reject' ? 'error' : 'info'"
          :bordered="false"
        >
          路由结果：{{ routingCoverage.route }} →
          {{ routingCoverage.target_status || detail.artifact.review_status }}
          <template v-if="routeReasons.length"> · {{ routeReasons.join("、") }}</template>
        </NAlert>
        <NAlert
          v-if="!externalReview && policyIncompatible"
          class="version-warning"
          type="warning"
          :bordered="false"
        >
          当前绑定策略包含已退役阶段<template v-if="incompatibleStages.length"
            >（{{ incompatibleStages.map(reviewPolicyStageLabel).join("、") }}）</template
          >，不能按新外部审查路径直接重派；需由核心管理员先迁移至现行生效策略。
        </NAlert>
      </NCard>

      <NCard v-if="externalReview" title="外部审查状态" size="small">
        <template #header-extra>
          <div class="summary-tags">
            <NTag :type="externalReviewPhaseTagType(externalReview.phase)">
              {{ externalReviewPhaseLabel(externalReview.phase) }}
            </NTag>
            <NTag size="small" :bordered="false">
              {{ EXTERNAL_REVIEW_STATE_LABELS[externalReview.request_state] }}
            </NTag>
          </div>
        </template>
        <NDescriptions label-placement="left" :column="2" bordered size="small">
          <NDescriptionsItem label="请求编号">
            <code>{{ externalReview.request_id }}</code> · 第 {{ externalReview.attempt }} 次尝试
          </NDescriptionsItem>
          <NDescriptionsItem label="审查器与策略">
            {{ externalReview.reviewer_id || "—" }} ·
            {{ externalReview.policy_version_id || "—" }}
          </NDescriptionsItem>
          <NDescriptionsItem label="排队位置">
            <template v-if="externalReview.queue_position != null">
              第 {{ externalReview.queue_position }} 位
            </template>
            <template v-else>—</template>
          </NDescriptionsItem>
          <NDescriptionsItem label="执行耗时">
            {{ externalExecutionDuration }}
          </NDescriptionsItem>
          <NDescriptionsItem label="排队时间">
            {{ formatArtifactTime(externalReview.queued_at) }}
          </NDescriptionsItem>
          <NDescriptionsItem label="开始时间">
            {{ formatArtifactTime(externalReview.started_at) }}
          </NDescriptionsItem>
          <NDescriptionsItem label="最近心跳">
            {{ formatArtifactTime(externalReview.last_heartbeat_at) }}
          </NDescriptionsItem>
          <NDescriptionsItem label="完成时间">
            {{ formatArtifactTime(externalReview.finished_at) }}
          </NDescriptionsItem>
          <NDescriptionsItem label="总截止时间">
            {{ formatArtifactTime(externalReview.deadline_at) }}
          </NDescriptionsItem>
          <NDescriptionsItem label="终结状态">
            {{ externalReview.terminal_status || "—" }}
          </NDescriptionsItem>
        </NDescriptions>
        <NAlert
          v-if="externalReview.policy_compatible === false"
          class="version-warning"
          type="warning"
          :bordered="false"
        >
          当前绑定策略包含已退役阶段<template v-if="externalReview.incompatible_stages?.length"
            >（{{
              externalReview.incompatible_stages.map(reviewPolicyStageLabel).join("、")
            }}）</template
          >，不能按新外部审查路径直接重派；需由核心管理员先迁移至现行生效策略。
        </NAlert>
        <NAlert
          v-if="externalReview.terminal_reason"
          class="version-warning"
          :type="externalReview.phase === 'completed' ? 'info' : 'error'"
          :bordered="false"
        >
          终结原因：{{ externalReviewReasonLabel(externalReview.terminal_reason) }}（{{
            externalReview.terminal_reason
          }}）
        </NAlert>
        <NAlert
          v-if="externalReview.degradation_reasons?.length"
          class="version-warning"
          type="warning"
          :bordered="false"
        >
          降级原因：{{
            externalReview.degradation_reasons.map(externalReviewReasonLabel).join("、")
          }}
        </NAlert>
      </NCard>

      <NCard title="自动审查运行" size="small">
        <div v-if="detail.runs.length" class="run-list">
          <article v-for="run in detail.runs" :key="run.id" class="run-item">
            <div class="run-item__title">
              <strong>{{ reviewRunTypeLabel(run.type) }}</strong>
              <code class="run-item__type">{{ run.type }}</code>
              <NTag v-if="isLegacyReviewRunType(run.type)" size="small" :bordered="false">
                历史执行器
              </NTag>
              <NTag
                size="small"
                :type="isShadowRun(run) ? 'default' : run.advisory ? 'warning' : 'default'"
              >
                {{ run.label }}
              </NTag>
              <NTag
                size="small"
                :type="
                  run.status === 'succeeded'
                    ? 'success'
                    : run.status === 'failed' || run.status === 'timed_out'
                      ? 'error'
                      : 'info'
                "
              >
                {{ runStatusLabel(run.status) }}
              </NTag>
            </div>
            <p>{{ run.summary || "暂无摘要" }}</p>
            <div class="run-item__metadata">
              <span>{{ runTool(run) }}</span>
              <span>{{ runTarget(run) }}</span>
              <span v-if="showRunAstrbotVersion(run)">AstrBot {{ run.astrbot_version }}</span>
              <span v-if="run.python_version">Python {{ run.python_version }}</span>
              <span v-if="run.error_code">错误码 {{ run.error_code }}</span>
            </div>
            <small>
              {{ formatArtifactTime(run.completed_at || run.created_at) }}
              <template v-if="run.started_at && run.completed_at">
                · 耗时 {{ formatDurationBetween(run.started_at, run.completed_at) }}
              </template>
            </small>
          </article>
        </div>
        <NEmpty v-else description="自动审查尚未开始" />
      </NCard>

      <NCard class="findings-card" title="结构化风险发现" size="small">
        <details :key="detail.artifact.id" class="finding-purpose">
          <summary class="finding-purpose__toggle">插件用途</summary>
          <p>
            <span class="plugin-description">{{ pluginInfo.description }}</span>
            <small v-if="pluginInfo.source" class="plugin-source">{{ pluginInfo.source }}</small>
          </p>
        </details>
        <div v-if="sortedFindings.length" class="finding-list">
          <article v-for="finding in sortedFindings" :key="finding.id" class="finding-item">
            <div class="finding-item__title">
              <NTag
                size="small"
                :type="riskTagType(finding.severity === 'info' ? 'none' : finding.severity)"
              >
                {{ finding.severity }}
              </NTag>
              <NTag size="small" :type="finding.advisory ? 'warning' : 'default'">
                {{ finding.label }}
              </NTag>
              <code>{{ finding.rule_id || finding.category || "RULE" }}</code>
              <span
                >{{ finding.file_path || "包级发现"
                }}<template v-if="finding.line_start">:{{ finding.line_start }}</template></span
              >
              <NButton
                v-if="finding.file_path"
                class="finding-item__locate"
                quaternary
                size="tiny"
                aria-label="在文件浏览器中定位风险发现"
                @click="$emit('openFinding', finding)"
              >
                <template #icon
                  ><NIcon><CodeSlashOutline /></NIcon
                ></template>
                定位
              </NButton>
            </div>
            <p>{{ finding.message }}</p>
            <p v-if="finding.suggestion" class="finding-item__suggestion">
              建议：{{ finding.suggestion }}
            </p>
            <code v-if="finding.evidence_excerpt" class="finding-item__evidence">
              {{ finding.evidence_excerpt }}
            </code>
          </article>
        </div>
        <NEmpty v-else description="当前没有结构化风险命中；此结果不构成安全背书" />
      </NCard>
    </div>
  </NSpin>
</template>

<style scoped>
.summary-empty {
  padding: 88px 16px;
}

.summary-grid {
  display: grid;
  gap: 18px;
}

.summary-tags,
.run-item__title,
.finding-item__title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.version-warning {
  margin-top: 14px;
}

.run-list,
.finding-list {
  display: grid;
  gap: 10px;
}

.run-item,
.finding-item {
  padding: 12px;
  border: 1px solid var(--border-base);
  border-radius: 8px;
}

.finding-purpose p,
.run-item p,
.finding-item p {
  margin: 8px 0 0;
}

.run-item small,
.finding-item__suggestion {
  color: var(--text-secondary);
}

.run-item__type {
  font-size: 12px;
  color: var(--text-secondary);
}

.run-item__metadata {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 12px;
  margin: 7px 0;
  color: var(--text-secondary);
  font-size: 12px;
}

.plugin-description {
  overflow-wrap: anywhere;
  white-space: pre-line;
}

.plugin-source {
  display: inline-block;
  margin-inline-start: 0.5em;
  color: var(--text-secondary);
}

.finding-purpose {
  margin-bottom: 10px;
}

.finding-purpose__toggle {
  cursor: pointer;
}

.finding-item__evidence {
  display: block;
  margin-top: 10px;
  padding: 8px;
  overflow-wrap: anywhere;
  border-radius: 6px;
  background: var(--code-color);
  white-space: pre-wrap;
}

.finding-item__locate {
  margin-left: auto;
}

@media (max-width: 720px) {
  :deep(.n-descriptions-table-wrapper) {
    overflow-x: auto;
  }
}
</style>
