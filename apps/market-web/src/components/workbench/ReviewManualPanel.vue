<script setup lang="ts">
import { computed, shallowRef, watch } from "vue";
import { NAlert, NButton, NCard, NCheckbox, NInput, NSpace, NTag } from "naive-ui";
import type {
  ArtifactDecision,
  ExternalReviewStatus,
  PluginArtifact,
  ReviewPolicyRecord,
} from "@/types/artifacts";
import { reviewPolicyStageLabel } from "@/utils/reviewPolicy";

const props = defineProps<{
  artifact: PluginArtifact | null;
  decisions: ArtifactDecision[];
  externalReview?: ExternalReviewStatus | null;
  policyCompatible?: boolean;
  incompatibleStages?: string[];
  isAdmin: boolean;
  isCoreAdmin?: boolean;
  activePolicy?: ReviewPolicyRecord | null;
  busy: boolean;
  error: string;
}>();
const emit = defineEmits<{
  action: [payload: { action: "comment" | "manual_approve" | "retry_review"; reason: string }];
  migratePolicy: [payload: { targetPolicyId: string; reason: string }];
  refresh: [];
}>();
const reason = shallowRef("");
const confirmed = shallowRef(false);
const migrationReason = shallowRef("");
const reviewable = computed(() =>
  Boolean(
    props.artifact &&
    ["pending_review", "scanning", "processing_failed"].includes(props.artifact.review_status) &&
    props.artifact.publication_status === "unpublished",
  ),
);
const policyIncompatible = computed(
  () => props.policyCompatible === false || props.externalReview?.policy_compatible === false,
);
const incompatibleStagesText = computed(() => {
  const stages = props.incompatibleStages?.length
    ? props.incompatibleStages
    : props.externalReview?.incompatible_stages || [];
  return stages.map(reviewPolicyStageLabel).join("、");
});
const comments = computed(() =>
  props.decisions.filter((item) =>
    ["comment", "manual_approve", "retry_review", "policy_migrate"].includes(item.action),
  ),
);
watch(
  () => props.artifact?.id,
  () => {
    reason.value = "";
    confirmed.value = false;
    migrationReason.value = "";
  },
);
function submit(action: "comment" | "manual_approve" | "retry_review"): void {
  if (!props.artifact || props.busy || !reason.value.trim()) return;
  if (action !== "comment" && (!reviewable.value || !confirmed.value)) return;
  if (action === "retry_review" && policyIncompatible.value) return;
  emit("action", { action, reason: reason.value.trim() });
}
function submitMigration(): void {
  if (
    !props.artifact ||
    !props.isCoreAdmin ||
    !props.activePolicy ||
    props.busy ||
    !migrationReason.value.trim()
  ) {
    return;
  }
  emit("migratePolicy", {
    targetPolicyId: props.activePolicy.id,
    reason: migrationReason.value.trim(),
  });
}
function decisionActionLabel(action: string): string {
  if (action === "manual_approve") return "人工批准";
  if (action === "retry_review") return "管理员重跑原包";
  if (action === "policy_migrate") return "策略迁移";
  return "版本评论";
}
</script>

<template>
  <NCard title="人工审查与版本评论" size="small" :aria-busy="busy">
    <NAlert v-if="error" type="error" :bordered="false">
      {{ error }} <NButton text @click="emit('refresh')">重新加载版本信息</NButton>
    </NAlert>
    <template v-if="artifact">
      <p>版本 {{ artifact.version || "待解析" }} · {{ artifact.plugin_id }}</p>
      <p v-if="reviewable">自动检查失败或未完成时，仍可评论并人工确认放行；原扫描结果会保留。</p>
      <p v-if="isAdmin && reviewable">
        人工放行意见会作为审查评价随通知邮件发送；请勿填写凭据或粘贴源码。
      </p>
      <NAlert
        v-if="isAdmin && policyIncompatible"
        class="migration-alert"
        type="warning"
        :bordered="false"
      >
        <p class="migration-alert__text">
          当前版本绑定策略包含已退役阶段<template v-if="incompatibleStagesText"
            >（{{ incompatibleStagesText }}）</template
          >，不能直接重跑自动审查；需先由核心管理员迁移到现行生效策略。
        </p>
        <div v-if="isCoreAdmin" class="migration-alert__actions">
          <template v-if="activePolicy">
            <span class="migration-alert__target">
              目标生效策略：<code>{{ activePolicy.version }}</code>
            </span>
            <NInput
              v-model:value="migrationReason"
              size="small"
              maxlength="2000"
              :disabled="busy"
              placeholder="填写策略迁移原因"
              aria-label="策略迁移原因"
            />
            <NButton
              size="small"
              type="warning"
              :disabled="busy || !migrationReason.trim()"
              @click="submitMigration"
            >
              迁移至当前生效策略
            </NButton>
          </template>
          <span v-else class="migration-alert__target">
            当前没有可用的生效策略，请先在“策略”标签页激活新策略后再迁移。
          </span>
        </div>
      </NAlert>
      <div v-for="item in comments" :key="item.id" class="version-comment">
        <NTag size="small">{{ decisionActionLabel(item.action) }}</NTag>
        <small>{{ item.reviewer_nickname }} · {{ item.created_at }}</small>
        <p>{{ item.reason }}</p>
      </div>
      <template v-if="isAdmin">
        <NInput
          v-model:value="reason"
          type="textarea"
          :maxlength="10000"
          :disabled="busy"
          placeholder="填写版本级审查意见，无需选择文件或行号"
          aria-label="版本级审查意见"
        />
        <NCheckbox
          v-if="reviewable"
          v-model:checked="confirmed"
          :disabled="busy"
          class="confirmation"
        >
          我已核对当前提交包与检查状态，确认执行所选操作
        </NCheckbox>
        <NSpace class="actions">
          <NButton :disabled="busy || !reason.trim()" @click="submit('comment')"
            >仅发表评论</NButton
          >
          <NButton
            v-if="reviewable"
            type="primary"
            :disabled="busy || !reason.trim() || !confirmed"
            @click="submit('manual_approve')"
            >评论并人工放行</NButton
          >
          <NButton
            v-if="reviewable"
            :disabled="busy || !reason.trim() || !confirmed || policyIncompatible"
            @click="submit('retry_review')"
            >重跑当前提交包的自动审查</NButton
          >
        </NSpace>
      </template>
    </template>
  </NCard>
</template>

<style scoped>
.version-comment {
  border-top: 1px solid var(--border-color);
  margin-top: 12px;
  padding-top: 12px;
}
.version-comment p {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.version-comment small {
  margin-left: 8px;
}
.migration-alert {
  margin-top: 10px;
}
.migration-alert__text {
  margin: 0;
}
.migration-alert__actions {
  display: grid;
  gap: 8px;
  margin-top: 8px;
}
.migration-alert__target {
  font-size: 12px;
  color: var(--text-secondary);
}
.confirmation,
.actions {
  margin-top: 12px;
}
</style>
