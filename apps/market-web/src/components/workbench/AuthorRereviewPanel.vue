<script setup lang="ts">
import { computed, shallowRef, watch } from "vue";
import { NAlert, NButton, NCard, NTag } from "naive-ui";
import { ArtifactApiError, generateIdempotencyUuid, useArtifactStore } from "@/stores/artifacts";
import { DEFAULT_MAX_PLUGIN_TAGS } from "@/schemas/site";
import type { Plugin } from "@/types";
import type { AuthorRereviewResult, PluginArtifact } from "@/types/artifacts";
import ZipPackageUploadCard from "@/components/zip/ZipPackageUploadCard.vue";

const props = defineProps<{
  artifact: PluginArtifact | null;
  plugin?: Plugin | null;
  maxPluginTags?: number;
  userId?: string | number;
  managedPluginIds?: string[];
  busy: boolean;
}>();
const emit = defineEmits<{ completed: [result: AuthorRereviewResult] }>();
const store = useArtifactStore();
const pending = shallowRef(false);
const idempotencyKey = shallowRef(generateIdempotencyUuid());
const uploadError = shallowRef<unknown>(null);
const feedback = shallowRef<{ ids: string[]; text: string; error: boolean } | null>(null);

const isOwner = computed(() =>
  Boolean(props.userId && props.artifact?.owner_user_id === String(props.userId)),
);
const isCollaborator = computed(() =>
  Boolean(
    props.userId &&
    props.artifact &&
    !isOwner.value &&
    props.managedPluginIds?.includes(props.artifact.plugin_id),
  ),
);
const owned = computed(() => isOwner.value || isCollaborator.value);
const isUploadTarget = computed(() => props.artifact?.source_type === "upload");
const targetReady = computed(() =>
  Boolean(props.plugin && String(props.plugin.id) === String(props.artifact?.plugin_id)),
);
const isZipHosted = computed(
  () =>
    (targetReady.value && props.plugin?.hosting_mode === "zip") ||
    (isUploadTarget.value && props.artifact?.source_repo === ""),
);
const showUploadModes = computed(() => isUploadTarget.value || isZipHosted.value);
const eligible = computed(
  () =>
    owned.value &&
    props.artifact?.publication_status === "unpublished" &&
    props.artifact?.current_artifact_id !== props.artifact?.id &&
    !["approved", "withdrawn"].includes(props.artifact.review_status),
);
const notice = computed(() =>
  props.artifact && feedback.value?.ids.includes(props.artifact.id) ? feedback.value : null,
);

watch([() => props.artifact?.id, () => props.userId], ([id, user], [, previousUser]) => {
  if (user !== previousUser || (id && !feedback.value?.ids.includes(id))) feedback.value = null;
  resetIdempotencyKey();
});

function resetIdempotencyKey(): void {
  idempotencyKey.value = generateIdempotencyUuid();
  uploadError.value = null;
}

function formatSuccessText(
  result: AuthorRereviewResult,
  fallbackMode: "git_refresh" | "reuse_existing" | "upload_new",
): string {
  const mode = result.mode ?? fallbackMode;
  const descriptionMap = {
    git_refresh: {
      new_candidate: "新源码已进入审查队列",
      rescanned: "已复用相同 ZIP，新的审查批次已排队",
      merged: "这份源码正在审查，已合并请求，没有重复排队",
    },
    reuse_existing: {
      new_candidate: "已复用当前原包创建新的审查批次",
      rescanned: "已复用当前原包，新的审查批次已排队",
      merged: "当前原包正在审查，已合并请求，没有重复排队",
    },
    upload_new: {
      new_candidate: "已上传新 ZIP，新的审查批次已进入队列",
      rescanned: "已基于新上传 ZIP 创建审查批次",
      merged: "相同目标正在审查，已合并请求，没有重复排队",
    },
  } as const;
  const description = descriptionMap[mode][result.outcome];
  const previous = result.previous_normalized_version;
  const version =
    previous && previous !== result.normalized_version
      ? `${previous} → ${result.normalized_version}`
      : result.normalized_version;
  const commitPart = result.source_commit_sha
    ? `，提交 ${result.source_commit_sha.slice(0, 12)}`
    : "";
  return `${description}。版本 ${version}${commitPart}。`;
}

async function rereviewGit(): Promise<void> {
  const id = props.artifact?.id;
  if (
    !id ||
    !eligible.value ||
    isZipHosted.value ||
    showUploadModes.value ||
    pending.value ||
    props.busy
  ) {
    return;
  }
  pending.value = true;
  feedback.value = null;
  try {
    const result = await store.authorRereview(id);
    feedback.value = {
      ids: [id, result.artifact_id],
      text: formatSuccessText(result, "git_refresh"),
      error: false,
    };
    emit("completed", result);
  } catch (error) {
    feedback.value = {
      ids: [id],
      text: error instanceof Error ? error.message : "源码重审失败",
      error: true,
    };
  } finally {
    pending.value = false;
  }
}

async function rereviewReuseExisting(): Promise<void> {
  const id = props.artifact?.id;
  if (!id || !eligible.value || !showUploadModes.value || pending.value || props.busy) return;
  pending.value = true;
  feedback.value = null;
  try {
    const result = await store.authorRereview(id, { mode: "reuse_existing" });
    feedback.value = {
      ids: [id, result.artifact_id],
      text: formatSuccessText(result, "reuse_existing"),
      error: false,
    };
    emit("completed", result);
  } catch (error) {
    feedback.value = {
      ids: [id],
      text: error instanceof Error ? error.message : "复用原包重审失败",
      error: true,
    };
  } finally {
    pending.value = false;
  }
}

async function rereviewUploadNew(file: File): Promise<void> {
  const artifact = props.artifact;
  if (
    !artifact ||
    !file ||
    !eligible.value ||
    !targetReady.value ||
    !showUploadModes.value ||
    pending.value ||
    props.busy
  ) {
    return;
  }
  pending.value = true;
  feedback.value = null;
  uploadError.value = null;
  const key = idempotencyKey.value;
  try {
    const result = await store.authorUploadRereview(artifact.plugin_id, artifact.id, file, key);
    if (key !== idempotencyKey.value) return;
    resetIdempotencyKey();
    feedback.value = {
      ids: [artifact.id, result.artifact_id],
      text: formatSuccessText(result, "upload_new"),
      error: false,
    };
    emit("completed", result);
  } catch (error) {
    if (key !== idempotencyKey.value) return;
    if (
      error instanceof ArtifactApiError &&
      error.status >= 400 &&
      error.status < 500 &&
      error.status !== 408
    ) {
      resetIdempotencyKey();
    }
    uploadError.value = error;
    feedback.value = {
      ids: [artifact.id],
      text: error instanceof Error ? error.message : "上传新 ZIP 重审失败",
      error: true,
    };
  } finally {
    pending.value = false;
  }
}
</script>

<template>
  <NCard
    v-if="owned && (eligible || notice)"
    :title="showUploadModes ? '作者 ZIP 重审' : '作者源码重审'"
    size="small"
  >
    <template v-if="isCollaborator" #header-extra>
      <NTag size="small" type="info" :bordered="false">协管权限</NTag>
    </template>
    <p v-if="showUploadModes">
      作者重审会创建新的审查批次，不会隐式拉取仓库。所有插件合计每 3600 秒最多 5
      次，上传或核验失败也计一次。
    </p>
    <p v-else>
      作者重审会创建新的审查批次，从登记仓库默认分支的最新提交重新取包，以包内版本为准。所有插件合计每
      3600 秒最多 5 次，取包失败也计一次。
    </p>
    <div v-if="eligible && showUploadModes" class="rereview-actions">
      <NButton :loading="pending" :disabled="busy || pending" @click="rereviewReuseExisting">
        复用当前原包重审
      </NButton>
      <ZipPackageUploadCard
        :key="artifact?.id"
        :max-plugin-tags="maxPluginTags ?? DEFAULT_MAX_PLUGIN_TAGS"
        :server-error="uploadError"
        mode="rereview-upload"
        :hosting-mode="isZipHosted ? 'zip' : 'git'"
        :plugin-id="artifact?.plugin_id"
        :expected-name="plugin?.name"
        :expected-author="plugin?.author"
        :expected-repo="isZipHosted ? undefined : plugin?.repo"
        :submitting="pending"
        :disabled="!targetReady || busy || pending"
        submit-label="上传新 ZIP 重审"
        @reset-idempotency-key="resetIdempotencyKey"
        @submit="rereviewUploadNew"
      />
    </div>
    <NButton
      v-else-if="eligible"
      :loading="pending"
      :disabled="busy || pending"
      @click="rereviewGit"
    >
      重新拉源码审查
    </NButton>
    <NAlert
      v-if="notice"
      class="rereview-notice"
      :type="notice.error ? 'error' : 'success'"
      :bordered="false"
      role="status"
    >
      {{ notice.text }}
    </NAlert>
  </NCard>
</template>

<style scoped>
.rereview-actions {
  display: grid;
  gap: 10px;
}

.rereview-notice {
  margin-top: 10px;
}
</style>
