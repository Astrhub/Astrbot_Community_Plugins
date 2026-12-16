<script setup lang="ts">
import { ref, watch } from "vue";
import { storeToRefs } from "pinia";
import {
  NAlert,
  NButton,
  NCheckbox,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NSpace,
  useMessage,
} from "naive-ui";
import FieldHint from "@/components/FieldHint.vue";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import type { PluginDetail } from "@/types";
import { getGitProviderLabel, isGithubRepoUrl } from "@/utils/github";

const props = defineProps<{
  show: boolean;
  plugin: PluginDetail;
}>();

const emit = defineEmits<{
  "update:show": [value: boolean];
  refreshed: [plugin: PluginDetail];
}>();

const store = usePluginStore();
const authStore = useAuthStore();
const { currentUser } = storeToRefs(authStore);
const message = useMessage();

const refreshing = ref(false);
const refreshForm = ref({
  github_token: "",
  save_token: false,
  refresh_interval_seconds: 3600,
});

watch(
  () => props.show,
  (visible) => {
    if (!visible) return;
    refreshForm.value = {
      github_token: "",
      save_token: false,
      refresh_interval_seconds: Number(currentUser.value?.github_refresh_interval_seconds || 3600),
    };
  },
);

async function confirmRefresh(): Promise<void> {
  if (!props.plugin?.id) return;
  const isGithub = isGithubRepoUrl(props.plugin.repo);
  const providerLabel = getGitProviderLabel(props.plugin.repo_provider || "github");
  refreshing.value = true;
  try {
    const payload = {
      github_token: refreshForm.value.github_token.trim(),
      save_token: refreshForm.value.save_token,
      refresh_interval_seconds: Number(refreshForm.value.refresh_interval_seconds || 3600),
    };
    const updated = (await store.refreshPluginGithubMetadata(
      props.plugin.id,
      payload,
    )) as PluginDetail;
    store.updatePluginInList(updated);
    await authStore.loadCurrentUser();
    emit("refreshed", updated);
    emit("update:show", false);
    message.success(`${providerLabel} 元数据已刷新`);
  } catch (err) {
    message.error(
      err instanceof Error
        ? err.message
        : isGithub
          ? "刷新失败，请填写只读 GitHub Token 后重试"
          : "刷新失败，请确认对应平台授权仍有效",
    );
  } finally {
    refreshing.value = false;
  }
}
</script>

<template>
  <n-modal
    :show="show"
    preset="card"
    title="刷新 GitHub 元数据"
    style="max-width: 520px"
    @update:show="emit('update:show', $event)"
  >
    <n-space vertical size="medium">
      <n-alert type="info" :bordered="false">
        Token 只需要公开仓库读取权限。留空会使用已保存的个人 Token 或站点兜底 Token。
      </n-alert>
      <n-form label-placement="top">
        <n-form-item path="github_token">
          <template #label>
            <span class="field-label">
              临时 GitHub Token
              <field-hint
                content="可选。只需公开仓库读取权限；留空时使用个人已保存 Token 或站点 Token 池。"
              />
            </span>
          </template>
          <n-input
            v-model:value="refreshForm.github_token"
            type="password"
            show-password-on="click"
            placeholder="ghp_..."
          />
        </n-form-item>
        <n-checkbox v-model:checked="refreshForm.save_token">
          保存到个人设置，后续自动同步优先使用
        </n-checkbox>
        <n-form-item label="刷新间隔（秒）" path="refresh_interval_seconds">
          <n-input-number
            v-model:value="refreshForm.refresh_interval_seconds"
            :min="300"
            :max="86400"
            :step="300"
          />
        </n-form-item>
      </n-form>
    </n-space>
    <template #footer>
      <div class="refresh-actions">
        <n-button tertiary @click="emit('update:show', false)">取消</n-button>
        <n-button type="primary" :loading="refreshing" @click="confirmRefresh"> 刷新 </n-button>
      </div>
    </template>
  </n-modal>
</template>

<style scoped>
.field-label {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.refresh-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
}
</style>
