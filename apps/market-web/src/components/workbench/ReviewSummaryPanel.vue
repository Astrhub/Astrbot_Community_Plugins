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
  PUBLICATION_STATUS_LABELS,
  REVIEW_STATUS_LABELS,
  RISK_LABELS,
  formatArtifactTime,
  formatBytes,
  reviewTagType,
  riskTagType,
} from "@/utils/artifacts";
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
      </NCard>

      <NCard title="自动审查运行" size="small">
        <div v-if="detail.runs.length" class="run-list">
          <article v-for="run in detail.runs" :key="run.id" class="run-item">
            <div class="run-item__title">
              <strong>{{ run.type }}</strong>
              <NTag size="small" :type="run.advisory ? 'warning' : 'default'">
                {{ run.label }}
              </NTag>
              <NTag
                size="small"
                :type="
                  run.status === 'succeeded'
                    ? 'success'
                    : run.status === 'failed'
                      ? 'error'
                      : 'info'
                "
              >
                {{ run.status }}
              </NTag>
            </div>
            <p>{{ run.summary || "暂无摘要" }}</p>
            <div class="run-item__metadata">
              <span>{{ runTool(run) }}</span>
              <span>{{ runTarget(run) }}</span>
              <span v-if="showRunAstrbotVersion(run)">AstrBot {{ run.astrbot_version }}</span>
              <span v-if="run.python_version">Python {{ run.python_version }}</span>
            </div>
            <small>{{ formatArtifactTime(run.completed_at || run.created_at) }}</small>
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
