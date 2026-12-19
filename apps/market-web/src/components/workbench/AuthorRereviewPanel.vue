<script setup lang="ts">
import { computed, shallowRef, watch } from "vue";
import { NAlert, NButton, NCard, NTag } from "naive-ui";
import { useArtifactStore } from "@/stores/artifacts";
import type { AuthorRereviewResult, PluginArtifact } from "@/types/artifacts";

const props = defineProps<{
  artifact: PluginArtifact | null;
  userId?: string | number;
  managedPluginIds?: string[];
  busy: boolean;
}>();
const emit = defineEmits<{ completed: [result: AuthorRereviewResult] }>();
const store = useArtifactStore();
const pending = shallowRef(false);
const selectedFile = shallowRef<File | null>(null);
const fileInputKey = shallowRef(0);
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

watch(
  () => props.artifact?.id,
  () => {
    selectedFile.value = null;
    fileInputKey.value += 1;
  },
);

function handleFileChange(event: Event): void {
  const input = event.target as HTMLInputElement;
  selectedFile.value = input.files?.[0] ?? null;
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
  if (!id || !eligible.value || isUploadTarget.value || pending.value || props.busy) return;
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
  if (!id || !eligible.value || !isUploadTarget.value || pending.value || props.busy) return;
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

async function rereviewUploadNew(): Promise<void> {
  const artifact = props.artifact;
  const file = selectedFile.value;
  if (
    !artifact ||
    !file ||
    !eligible.value ||
    !isUploadTarget.value ||
    pending.value ||
    props.busy
  ) {
    return;
  }
  pending.value = true;
  feedback.value = null;
  try {
    const result = await store.authorUploadRereview(artifact.plugin_id, artifact.id, file);
    selectedFile.value = null;
    fileInputKey.value += 1;
    feedback.value = {
      ids: [artifact.id, result.artifact_id],
      text: formatSuccessText(result, "upload_new"),
      error: false,
    };
    emit("completed", result);
  } catch (error) {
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
    :title="isUploadTarget ? '作者 ZIP 重审' : '作者源码重审'"
    size="small"
  >
    <template v-if="isCollaborator" #header-extra>
      <NTag size="small" type="info" :bordered="false">协管权限</NTag>
    </template>
    <p v-if="isUploadTarget">
      作者重审会创建新的审查批次（不同于管理员的“重跑当前提交包”），不会隐式拉取仓库。所有插件合计每
      3600 秒最多 5 次，上传或核验失败也计一次。
    </p>
    <p v-else>
      作者重审会创建新的审查批次（不同于管理员的“重跑当前提交包”），从登记仓库默认分支的最新提交重新取包，以包内版本为准。所有插件合计每
      3600 秒最多 5 次，取包失败也计一次。
    </p>
    <div v-if="eligible && isUploadTarget" class="rereview-actions">
      <NButton :loading="pending" :disabled="busy || pending" @click="rereviewReuseExisting">
        复用当前原包重审
      </NButton>
      <div class="rereview-upload">
        <label class="rereview-upload__picker">
          <span>{{ selectedFile?.name || "选择新 .zip 插件包" }}</span>
          <input
            :key="fileInputKey"
            type="file"
            accept=".zip,application/zip"
            :disabled="busy || pending"
            aria-label="选择新 ZIP 重审包"
            @change="handleFileChange"
          />
        </label>
        <NButton
          type="primary"
          :loading="pending"
          :disabled="busy || pending || !selectedFile"
          @click="rereviewUploadNew"
        >
          上传新 ZIP 重审
        </NButton>
      </div>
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

.rereview-upload {
  display: grid;
  gap: 8px;
}

.rereview-upload__picker {
  position: relative;
  display: flex;
  align-items: center;
  min-height: 34px;
  padding: 0 12px;
  overflow: hidden;
  border: 1px dashed var(--border-base);
  border-radius: 6px;
  color: var(--text-secondary);
  cursor: pointer;
}

.rereview-upload__picker span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rereview-upload__picker input {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
}

.rereview-notice {
  margin-top: 10px;
}
</style>
