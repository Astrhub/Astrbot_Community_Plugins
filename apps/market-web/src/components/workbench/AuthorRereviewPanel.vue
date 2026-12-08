<script setup lang="ts">
import { computed, shallowRef } from "vue";
import { NAlert, NButton, NCard } from "naive-ui";
import { useArtifactStore } from "@/stores/artifacts";
import type { AuthorRereviewResult, PluginArtifact } from "@/types/artifacts";

const props = defineProps<{
  artifact: PluginArtifact | null;
  userId?: string | number;
  busy: boolean;
}>();
const emit = defineEmits<{ completed: [result: AuthorRereviewResult] }>();
const store = useArtifactStore();
const pending = shallowRef(false);
const feedback = shallowRef<{ ids: string[]; text: string; error: boolean } | null>(null);
const owned = computed(() =>
  Boolean(props.userId && props.artifact?.owner_user_id === String(props.userId)),
);
const eligible = computed(
  () =>
    owned.value &&
    props.artifact?.publication_status === "unpublished" &&
    !["approved", "withdrawn"].includes(props.artifact.review_status),
);
const notice = computed(() =>
  props.artifact && feedback.value?.ids.includes(props.artifact.id) ? feedback.value : null,
);

async function rereview(): Promise<void> {
  const id = props.artifact?.id;
  if (!id || !eligible.value || pending.value || props.busy) return;
  pending.value = true;
  feedback.value = null;
  try {
    const result = await store.authorRereview(id);
    const description = {
      new_candidate: "新源码已进入审查队列",
      rescanned: "已复用相同 ZIP，新的审查批次已排队",
      merged: "这份源码正在审查，已合并请求，没有重复排队",
    }[result.outcome];
    const previous = result.previous_normalized_version;
    const version =
      previous && previous !== result.normalized_version
        ? `${previous} → ${result.normalized_version}`
        : result.normalized_version;
    feedback.value = {
      ids: [id, result.artifact_id],
      text: `${description}。版本 ${version}，提交 ${result.source_commit_sha.slice(0, 12)}。`,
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
</script>

<template>
  <NCard v-if="owned && (eligible || notice)" title="作者源码重审" size="small">
    <p>
      从登记仓库默认分支的最新提交重新取包，以包内版本为准。所有插件合计每 3600 秒最多 5
      次，取包失败也计一次。
    </p>
    <NButton v-if="eligible" :loading="pending" :disabled="busy || pending" @click="rereview">
      重新拉源码审查
    </NButton>
    <NAlert
      v-if="notice"
      :type="notice.error ? 'error' : 'success'"
      :bordered="false"
      role="status"
    >
      {{ notice.text }}
    </NAlert>
  </NCard>
</template>
