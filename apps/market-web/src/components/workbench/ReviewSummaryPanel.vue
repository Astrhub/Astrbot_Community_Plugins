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
  awaitingFirstProgress,
  externalReviewPhaseLabel,
  externalReviewPhaseTagType,
  externalReviewReasonLabel,
  formatArtifactTime,
  formatBytes,
  formatDurationBetween,
  isAdvisorySideRun,
  isFrameworkBaselineFinding,
  isLegacyReviewRunType,
  isPyrightFinding,
  isPyrightRun,
  pyrightConfigSourceLabel,
  pyrightModeLabel,
  pyrightVenvModeLabel,
  reviewRunTypeLabel,
  reviewTagType,
  resolveArtifactReviewProgress,
  riskTagType,
} from "@/utils/artifacts";
import { reviewPolicyStageLabel } from "@/utils/reviewPolicy";
import { resolvePluginCredits } from "@/utils/pluginCredits";

const props = defineProps<{
  detail: ArtifactDetail | null;
  loading: boolean;
  progressError?: string;
  progressFatal?: boolean;
}>();
defineEmits<{
  openFinding: [finding: ArtifactFinding];
  retryProgress: [];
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

const runById = computed(() => new Map((props.detail?.runs || []).map((run) => [run.id, run])));
const manualFindingCount = computed(() => {
  const reviewCoverage = asRecord(props.detail?.artifact.review_coverage);
  const routing = asRecord(reviewCoverage.routing);
  const summary = asRecord(routing.finding_summary);
  const count = summary.manual_count;
  return typeof count === "number" && Number.isFinite(count) ? count : 0;
});

const findingGroups = computed(() => {
  const blocking: ArtifactFinding[] = [];
  const suggestions: ArtifactFinding[] = [];
  for (const finding of sortedFindings.value) {
    const run = runById.value.get(finding.run_id);
    const actionableSeverity = ["low", "medium", "high", "critical"].includes(finding.severity);
    const highRiskFinding =
      ["high", "critical"].includes(finding.severity) &&
      (finding.deterministic || run?.type === "ocr_deep_review");
    const manualFinding = manualFindingCount.value > 0 && actionableSeverity;
    const important =
      finding.status === "open" &&
      (highRiskFinding || manualFinding) &&
      !isFrameworkBaselineFinding(finding) &&
      !isPyrightFinding(finding, run) &&
      !(run && isAdvisorySideRun(run));
    if (important) blocking.push(finding);
    else suggestions.push(finding);
  }
  return [
    { collapsed: false, items: blocking },
    { collapsed: true, items: suggestions },
  ].filter((group) => group.items.length);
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

const reviewProgress = computed(() =>
  props.detail
    ? resolveArtifactReviewProgress(props.detail.artifact, props.detail.external_review)
    : null,
);

function pollingHint(intervalMs: number | null): string {
  if (intervalMs === null) return "已停止自动更新";
  return `每 ${Math.round(intervalMs / 1000)} 秒自动更新`;
}

function findingSummary(finding: ArtifactFinding): string {
  if (isPyrightFinding(finding, runById.value.get(finding.run_id))) return "类型检查建议";
  const code = finding.rule_id || "";
  const label = externalReviewReasonLabel(code);
  return label && label !== code ? label : "查看检查说明";
}
function explain(value: string): string {
  const [code, ...location] = value.split(":");
  return [externalReviewReasonLabel(code || ""), ...location].join(":");
}

function runSummary(run: ArtifactDetail["runs"][number]): string {
  if (run.error_code) {
    const label = externalReviewReasonLabel(run.error_code);
    if (label !== run.error_code) return label;
  }
  if (run.type === "routing" && run.coverage.route)
    return externalReviewReasonLabel(String(run.coverage.route));
  if (run.type === "runtime") {
    const { install, smoke, network } = run.coverage;
    if (install && smoke && network)
      return [
        "安装：" + explain(String(install)),
        "加载：" + explain(String(smoke)),
        "网络：" + explain(String(network)),
      ].join(" · ");
  }
  if (run.summary && !run.summary.startsWith("外部审查阶段") && /[一-龥]/.test(run.summary))
    return run.summary;
  return reviewRunTypeLabel(run.type) + runStatusLabel(run.status);
}

function diagnosticLines(run: ArtifactDetail["runs"][number]): string[] {
  const d = asRecord(run.diagnostics);
  const coverage = run.coverage;
  const lines: string[] = [];
  for (const [label, value] of [
    ["安装信息", d.install_message],
    ["冒烟加载", d.smoke_message],
    ["验证错误", d.verification_errors],
    ["分析原因", d.diagnostic_reasons],
    ["模型错误", d.error_type],
    ["接口状态", d.http_status],
    ["模型配置", d.config_state],
    ["模型路由", d.route],
    ["运行目标解析", d.resolution_error],
    ["清理状态", d.cleanup],
    ["前置插件", d.plugin_dependencies],
    ["依赖变更", d.dependency_changes],
    ["实际 Python 版本", d.resolved_python_version],
    ["配置警告", d.config_warnings],
    ["扫描文件数", coverage.scanned_file_count],
    ["导入图节点数", coverage.node_count],
    ["导入关系数", coverage.edge_count],
    ["深审预算", d.max_tokens_budget],
    ["输入词元", coverage.input_tokens],
    ["输出词元", coverage.output_tokens],
  ] as const) {
    if (Array.isArray(value) && value.length)
      lines.push(label + "：" + value.map((v) => explain(String(v))).join("、"));
    else if (typeof value === "string" && value.trim()) lines.push(label + "：" + explain(value));
    else if (typeof value === "number") lines.push(label + "：" + value);
    else if (typeof value === "boolean") lines.push(label + "：" + (value ? "成功" : "失败"));
  }
  if (typeof coverage.expected_files === "number") {
    lines.push(
      `深审覆盖：${Number(coverage.reviewed_files || 0)} / ${coverage.expected_files} 个文件`,
    );
  }
  if (run.error_code) lines.push("错误码：" + run.error_code);
  return lines;
}

const runRows = computed(() =>
  (props.detail?.runs || []).map((run) => ({ run, diagnostics: diagnosticLines(run) })),
);

const externalExecutionDuration = computed(() => {
  const review = externalReview.value;
  if (!review) return "—";
  if (review.started_at && review.finished_at) {
    return formatDurationBetween(review.started_at, review.finished_at);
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
  if (isPyrightRun(run)) return pyrightTarget(run);
  if (coverage.stage_name === "runtime:shadow" || coverage.stage_name === "runtime:minimum") {
    const selection = asRecord(coverage.runtime_selection);
    const mode = coverage.stage_name === "runtime:shadow" ? "影子检查 · " : "";
    if (selection.error === "invalid_astrbot_specifier") {
      return `${mode}astrbot_version 格式无效，请使用 >=4.16 等 PEP 440 范围`;
    }
    const target =
      selection.reason === "latest"
        ? "最新稳定版"
        : selection.reason === "baseline"
          ? "回退基线（非最低版）"
          : "最低匹配稳定版";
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

function finiteCount(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function pyrightTarget(run: ArtifactDetail["runs"][number]): string {
  const coverage = asRecord(run.coverage);
  const parts: string[] = [];
  if (coverage.mode != null && coverage.mode !== "") {
    parts.push(`模式 ${pyrightModeLabel(coverage.mode)}`);
  }
  if (coverage.config_source != null && coverage.config_source !== "") {
    parts.push(pyrightConfigSourceLabel(coverage.config_source));
  }
  if (coverage.venv_mode != null && coverage.venv_mode !== "") {
    parts.push(pyrightVenvModeLabel(coverage.venv_mode));
  }
  return parts.length ? parts.join(" · ") : "静态类型侧照";
}

function pyrightCounts(run: ArtifactDetail["runs"][number]): string {
  if (!isPyrightRun(run)) return "";
  const coverage = asRecord(run.coverage);
  const files = finiteCount(coverage.checked_file_count) ?? 0;
  const errors = finiteCount(coverage.error_count) ?? 0;
  const warnings = finiteCount(coverage.warning_count) ?? 0;
  const information = finiteCount(coverage.information_count) ?? 0;
  return `检查 ${files} 个文件 · 错误 ${errors} · 警告 ${warnings} · 提示 ${information}`;
}

function pyrightNotice(run: ArtifactDetail["runs"][number]): string {
  if (!isPyrightRun(run)) return "";
  const coverage = asRecord(run.coverage);
  const notes: string[] = [];
  if (coverage.truncated === true) notes.push("诊断结果已截断，仅展示部分发现。");
  if (coverage.config_source === "repo_sanitized") {
    notes.push("仓库配置已净化，仅用于侧照参考。");
  } else if (coverage.config_source === "repo_upgraded_to_basic") {
    notes.push("仓库 off 配置已提档至 basic，仅用于侧照参考。");
  }
  const warnings = Array.isArray(coverage.config_warnings)
    ? coverage.config_warnings.filter(
        (item): item is string => typeof item === "string" && item.trim().length > 0,
      )
    : [];
  if (warnings.length) notes.push(`配置告警：${warnings.join("；")}`);
  const errorCode = typeof coverage.error_code === "string" ? coverage.error_code : "";
  if (errorCode && !run.error_code) notes.push(`侧照错误码：${errorCode}`);
  return notes.join(" ");
}

function formatOriginCounts(
  title: string,
  pluginCount: number | null,
  frameworkCount: number | null,
  frameworkLabel: string,
): string {
  const items: string[] = [];
  if (pluginCount !== null) items.push(`插件 ${pluginCount}`);
  if (frameworkCount !== null) items.push(`${frameworkLabel} ${frameworkCount}`);
  return items.length ? `${title}：${items.join(" · ")}` : "";
}

function dependencyOriginSummary(run: ArtifactDetail["runs"][number]): string {
  if (run.type !== "dependency") return "";
  const coverage = asRecord(run.coverage);
  const parts = [
    formatOriginCounts(
      "漏洞",
      finiteCount(coverage.plugin_vulnerability_count),
      finiteCount(coverage.framework_vulnerability_count),
      "框架自带",
    ),
    formatOriginCounts(
      "依赖包",
      finiteCount(coverage.plugin_package_count),
      finiteCount(coverage.framework_package_count),
      "框架",
    ),
  ].filter(Boolean);
  return parts.join("；");
}
</script>

<template>
  <NSpin :show="loading">
    <NAlert
      v-if="progressError"
      class="review-progress-error"
      :type="progressFatal ? 'error' : 'warning'"
      :bordered="false"
      role="alert"
    >
      <div class="review-progress-error__content">
        <span>{{ progressError }}</span>
        <NButton size="tiny" secondary @click="$emit('retryProgress')">重试</NButton>
      </div>
    </NAlert>
    <NEmpty v-if="!detail" class="summary-empty" description="选择一个版本查看审查结果" />
    <div v-else class="summary-grid">
      <NCard v-if="reviewProgress" class="review-progress-card" title="审查进度" size="small">
        <template #header-extra>
          <div class="summary-tags">
            <NTag :type="reviewProgress.tagType">{{ reviewProgress.label }}</NTag>
          </div>
        </template>
        <p class="review-progress__description" aria-live="polite">
          {{ reviewProgress.description }}
        </p>
        <dl class="review-progress__meta">
          <div v-if="reviewProgress.queuePosition != null" class="review-progress__meta-item">
            <dt>当前位置</dt>
            <dd>第 {{ reviewProgress.queuePosition }} 位</dd>
          </div>
          <div v-if="reviewProgress.attempt != null" class="review-progress__meta-item">
            <dt>当前任务</dt>
            <dd>第 {{ reviewProgress.attempt }} 次尝试</dd>
          </div>
          <div v-if="reviewProgress.lastHeartbeatAt" class="review-progress__meta-item">
            <dt>最近心跳</dt>
            <dd>{{ formatArtifactTime(reviewProgress.lastHeartbeatAt) }}</dd>
          </div>
          <div class="review-progress__meta-item">
            <dt>刷新频率</dt>
            <dd>{{ pollingHint(reviewProgress.pollIntervalMs) }}</dd>
          </div>
          <div v-if="reviewProgress.reviewedAt" class="review-progress__meta-item">
            <dt>判定时间</dt>
            <dd>{{ formatArtifactTime(reviewProgress.reviewedAt) }}</dd>
          </div>
        </dl>
      </NCard>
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
          审查结论：{{ externalReviewReasonLabel(String(routingCoverage.route)) }}
          <template v-if="routeReasons.length">
            · {{ routeReasons.map(explain).join("、") }}</template
          >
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
              {{
                awaitingFirstProgress(externalReview)
                  ? "已受理，等待进度"
                  : externalReviewPhaseLabel(externalReview.phase)
              }}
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
          <NDescriptionsItem
            v-if="reviewProgress?.queuePosition == null && externalReview.queue_position != null"
            label="历史排队位置"
          >
            第 {{ externalReview.queue_position }} 位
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
          :type="
            externalReview.phase === 'cancelled' || externalReview.phase === 'completed'
              ? 'info'
              : 'error'
          "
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
          <article v-for="{ run, diagnostics } in runRows" :key="run.id" class="run-item">
            <div class="run-item__title">
              <strong>{{ reviewRunTypeLabel(run.type) }}</strong>
              <NTag v-if="isLegacyReviewRunType(run.type)" size="small" :bordered="false">
                历史执行器
              </NTag>
              <NTag
                size="small"
                :type="isAdvisorySideRun(run) ? 'info' : run.advisory ? 'warning' : 'default'"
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
            <p>{{ runSummary(run) }}</p>
            <div class="run-item__metadata">
              <span>{{ runTool(run) }}</span>
              <span>{{ runTarget(run) }}</span>
              <span v-if="pyrightCounts(run)" class="pyright-counts">{{ pyrightCounts(run) }}</span>
              <span v-if="dependencyOriginSummary(run)" class="dependency-origin-summary">
                {{ dependencyOriginSummary(run) }}
              </span>
              <span v-if="showRunAstrbotVersion(run)">AstrBot {{ run.astrbot_version }}</span>
              <span v-if="run.python_version">Python {{ run.python_version }}</span>
            </div>
            <NAlert
              v-if="pyrightNotice(run)"
              class="run-item__notice"
              type="warning"
              :show-icon="false"
              :bordered="false"
            >
              {{ pyrightNotice(run) }}
            </NAlert>
            <details v-if="diagnostics.length" class="run-diagnostics">
              <summary>查看审查诊断</summary>
              <ul>
                <li v-for="line in diagnostics" :key="line">{{ line }}</li>
              </ul>
            </details>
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
        <component
          v-for="group in findingGroups"
          :is="group.collapsed ? 'details' : 'div'"
          :key="detail.artifact.id + ':' + group.collapsed"
          :class="{ 'advisory-findings': group.collapsed }"
        >
          <summary v-if="group.collapsed">非阻断建议（{{ group.items.length }} 条）</summary>
          <div class="finding-list">
            <article v-for="finding in group.items" :key="finding.id" class="finding-item">
              <div class="finding-item__title">
                <NTag
                  size="small"
                  :type="riskTagType(finding.severity === 'info' ? 'none' : finding.severity)"
                >
                  {{ finding.severity === "info" ? "提示" : RISK_LABELS[finding.severity] }}
                </NTag>
                <NTag size="small" :type="finding.advisory ? 'warning' : 'default'">
                  {{ finding.label }}
                </NTag>
                <NTag
                  v-if="isFrameworkBaselineFinding(finding)"
                  size="small"
                  type="info"
                  :bordered="false"
                >
                  框架自带依赖 · 不参与阻断
                </NTag>
                <NTag
                  v-if="isPyrightFinding(finding, runById.get(finding.run_id))"
                  size="small"
                  type="info"
                  :bordered="false"
                >
                  Pyright 侧照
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
              <p v-if="/[一-龥]/.test(finding.message)">{{ finding.message }}</p>
              <details v-else>
                <summary>{{ findingSummary(finding) }}</summary>
                <p>{{ finding.message }}</p>
              </details>
              <p v-if="finding.suggestion" class="finding-item__suggestion">
                建议：{{ finding.suggestion }}
              </p>
              <code v-if="finding.evidence_excerpt" class="finding-item__evidence">
                {{ finding.evidence_excerpt }}
              </code>
            </article>
          </div>
        </component>
        <NEmpty
          v-if="!findingGroups.length"
          description="当前没有结构化风险命中；此结果不构成安全背书"
        />
      </NCard>
    </div>
  </NSpin>
</template>

<style scoped>
.summary-empty {
  padding: 88px 16px;
}
.run-diagnostics,
.advisory-findings {
  margin: 10px 0;
  padding: 10px 12px;
  border: 1px solid var(--n-border-color, #e5e7eb);
  border-radius: 6px;
}

.run-diagnostics summary,
.advisory-findings summary {
  cursor: pointer;
  font-weight: 500;
}

.run-diagnostics li {
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.advisory-findings .finding-list {
  margin-top: 12px;
}

.summary-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  min-width: 0;
  gap: 18px;
}

.summary-grid > * {
  min-width: 0;
}

.summary-grid :deep(code),
.summary-grid :deep(.n-descriptions-item-content) {
  overflow-wrap: anywhere;
}

.review-progress-error {
  margin-bottom: 14px;
}

.review-progress-error__content {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
}

.review-progress-card :deep(.n-card-header) {
  flex-wrap: wrap;
  gap: 6px 12px;
}

.review-progress-card :deep(.n-card-header__main),
.review-progress-card :deep(.n-card-header__extra) {
  min-width: 0;
}

.review-progress__description {
  margin: 0 0 10px;
  overflow-wrap: anywhere;
}

.review-progress__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 18px;
  min-width: 0;
  margin: 0;
}

.review-progress__meta-item {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 6px;
  min-width: 0;
  font-size: 13px;
}

.review-progress__meta-item dt {
  flex-shrink: 0;
  color: var(--text-secondary);
}

.review-progress__meta-item dd {
  min-width: 0;
  margin: 0;
  overflow-wrap: anywhere;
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

.run-item__notice {
  margin-top: 8px;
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
