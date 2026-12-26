<script setup lang="ts">
import { computed, shallowRef, watch } from "vue";
import { NAlert, NButton, NCard, NInput, NSelect, NTabPane, NTabs } from "naive-ui";
import type { Plugin } from "@/types";
import type { PluginArtifact } from "@/types/artifacts";
import ZipPackageUploadCard from "@/components/zip/ZipPackageUploadCard.vue";
import { DEFAULT_MAX_PLUGIN_TAGS } from "@/schemas/site";

const props = withDefaults(
  defineProps<{
    plugins: Plugin[];
    submitting: boolean;
    supersedesArtifact?: PluginArtifact | null;
    maxPluginTags?: number;
    uploadFailure?: { pluginId: string; error: unknown } | null;
  }>(),
  { maxPluginTags: DEFAULT_MAX_PLUGIN_TAGS },
);

const emit = defineEmits<{
  upload: [payload: { pluginId: string; file: File; supersedesArtifactId: string }];
  github: [payload: { pluginId: string; sourceRef: string; supersedesArtifactId: string }];
}>();

const pluginId = shallowRef("");
const activeTab = shallowRef<"upload" | "github">("upload");
const sourceRef = shallowRef("");
const pluginOptions = computed(() =>
  props.plugins.map((plugin) => ({
    label: `${plugin.display_name || plugin.name} (${plugin.name}) · ${plugin.author || plugin.id} #${plugin.id}`,
    value: String(plugin.id),
  })),
);
const selectedPlugin = computed(
  () => props.plugins.find((plugin) => String(plugin.id) === pluginId.value) || null,
);
const isZipHosted = computed(() => selectedPlugin.value?.hosting_mode === "zip");
watch(isZipHosted, (zip) => {
  if (zip) activeTab.value = "upload";
});
watch(pluginId, () => {
  sourceRef.value = "";
});
const isResubmission = computed(
  () => props.supersedesArtifact?.review_status === "changes_requested",
);
const title = computed(() => (isResubmission.value ? "重新提交修订版" : "提交新版本"));

watch(
  () => [props.supersedesArtifact?.id, props.supersedesArtifact?.plugin_id, props.plugins] as const,
  () => {
    const artifact = props.supersedesArtifact;
    if (!artifact) return;
    const plugin = props.plugins.find((item) => String(item.id) === String(artifact.plugin_id));
    pluginId.value = plugin ? String(plugin.id) : "";
  },
  { immediate: true },
);

function supersedesArtifactId(): string {
  return isResubmission.value ? props.supersedesArtifact?.id || "" : "";
}

function submitUpload(file: File): void {
  if (!selectedPlugin.value || props.submitting) return;
  emit("upload", {
    pluginId: pluginId.value,
    file,
    supersedesArtifactId: supersedesArtifactId(),
  });
}

function submitGithub(): void {
  if (!selectedPlugin.value || isZipHosted.value || props.submitting) return;
  emit("github", {
    pluginId: pluginId.value,
    sourceRef: sourceRef.value.trim(),
    supersedesArtifactId: supersedesArtifactId(),
  });
}
</script>

<template>
  <NCard class="submission-panel" size="small" :title="title">
    <NAlert v-if="isResubmission" class="submission-panel__notice" type="warning" :bordered="false">
      将为 {{ supersedesArtifact?.version }} 创建新的不可变 Artifact，并保留原版本、评论和审查历史。
    </NAlert>
    <NAlert v-if="!plugins.length" type="info" :bordered="false">
      请先登记插件或在原提交页完成插件身份登记。
    </NAlert>
    <template v-else>
      <NAlert class="submission-panel__notice" type="info" :bordered="false">
        <template v-if="isZipHosted"
          >当前插件为纯 ZIP 托管，只能上传 ZIP，社区源 CDN 固定开启。</template
        >
        <template v-else>请先在个人界面开启 CDN。普通版本通过审查后提供下载。</template>
      </NAlert>
      <NSelect
        v-model:value="pluginId"
        class="submission-panel__plugin"
        :options="pluginOptions"
        filterable
        placeholder="选择要更新的插件"
        aria-label="选择要提交版本的插件"
        :disabled="isResubmission || submitting"
      />
      <NTabs v-model:value="activeTab" type="segment" animated>
        <NTabPane name="upload" tab="上传 ZIP">
          <ZipPackageUploadCard
            v-if="selectedPlugin"
            :key="selectedPlugin.id"
            :server-error="uploadFailure?.pluginId === pluginId ? uploadFailure.error : null"
            mode="upload-artifact"
            :hosting-mode="selectedPlugin.hosting_mode || 'git'"
            :plugin-id="String(selectedPlugin.id)"
            :expected-name="selectedPlugin.name"
            :expected-author="selectedPlugin.author"
            :expected-repo="selectedPlugin.repo"
            :max-plugin-tags="maxPluginTags"
            :submitting="submitting"
            :submit-label="isResubmission ? '重新提交 ZIP' : '提交 ZIP'"
            @submit="submitUpload"
          />
        </NTabPane>
        <NTabPane v-if="!isZipHosted" name="github" tab="GitHub 引用">
          <div class="submission-panel__form submission-panel__form--github">
            <NInput
              v-model:value="sourceRef"
              placeholder="分支、标签或 commit；留空使用默认分支"
              clearable
            />
            <NButton
              type="primary"
              :loading="submitting"
              :disabled="!selectedPlugin"
              @click="submitGithub"
            >
              {{ isResubmission ? "重新提交 GitHub 引用" : "固定 commit 并提交" }}
            </NButton>
          </div>
        </NTabPane>
      </NTabs>
    </template>
  </NCard>
</template>

<style scoped>
.submission-panel {
  border-radius: 8px;
}

.submission-panel__plugin {
  margin-bottom: 14px;
}

.submission-panel__notice {
  margin-bottom: 12px;
}

.submission-panel__form {
  display: flex;
  align-items: center;
  gap: 12px;
  padding-top: 8px;
}

.submission-panel__form--github :deep(.n-input) {
  flex: 1;
}

@media (max-width: 640px) {
  .submission-panel__form {
    align-items: stretch;
    flex-direction: column;
  }
}
</style>
