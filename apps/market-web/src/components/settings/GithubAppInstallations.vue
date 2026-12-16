<script setup lang="ts">
import { computed, onMounted, shallowRef } from "vue";
import { NAlert, NButton, NIcon, NSpace, NSpin, NTag, useDialog, useMessage } from "naive-ui";
import {
  AddOutline,
  BusinessOutline,
  LogoGithub,
  OpenOutline,
  PersonOutline,
  RefreshOutline,
  UnlinkOutline,
} from "@vicons/ionicons5";
import { useGithubAppCallback } from "@/composables/useGithubAppCallback";
import { useExternalOpenConfirm } from "@/composables/useExternalOpenConfirm";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import { githubAppInstallationSettingsUrl } from "@/utils/github";
import type {
  AuthConfig,
  GithubAppInstallation,
  GithubAppInstallationRepo,
  GithubAppInstallationStatus,
} from "@/types";

interface InstallationView extends GithubAppInstallation {
  repos: GithubAppInstallationRepo[];
}

const props = withDefaults(
  defineProps<{
    authConfig?: Partial<AuthConfig>;
    hasInstallation?: boolean;
  }>(),
  {
    authConfig: () => ({}),
    hasInstallation: false,
  },
);

const store = usePluginStore();
const authStore = useAuthStore();
const message = useMessage();
const dialog = useDialog();
const { confirmExternalOpen } = useExternalOpenConfirm();
const { handleGithubAppCallback } = useGithubAppCallback();

const installations = shallowRef<GithubAppInstallation[]>([]);
const repositories = shallowRef<GithubAppInstallationRepo[]>([]);
const loading = shallowRef(false);
const loadError = shallowRef("");
const syncingId = shallowRef("");
const unlinkingId = shallowRef("");

const appAvailable = computed(() =>
  Boolean(props.authConfig.github_app_enabled && props.authConfig.github_app_configured),
);
const visible = computed(
  () => appAvailable.value || props.hasInstallation || installations.value.length > 0,
);
const busy = computed(() => Boolean(syncingId.value || unlinkingId.value));
const installationsWithRepos = computed<InstallationView[]>(() => {
  const grouped = new Map<string, GithubAppInstallationRepo[]>();
  for (const repo of repositories.value) {
    const list = grouped.get(repo.installation_id) || [];
    list.push(repo);
    grouped.set(repo.installation_id, list);
  }
  return installations.value.map((item) => ({
    ...item,
    repos: grouped.get(item.installation_id) || [],
  }));
});

function statusTag(status: GithubAppInstallationStatus): {
  label: string;
  type: "success" | "warning" | "error" | "default";
} {
  if (status === "active") return { label: "正常", type: "success" };
  if (status === "suspended") return { label: "已挂起", type: "warning" };
  if (status === "deleted") return { label: "已删除", type: "error" };
  return { label: "已解绑", type: "default" };
}

function isTerminal(status: GithubAppInstallationStatus): boolean {
  return status === "revoked" || status === "deleted";
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

async function refresh(): Promise<void> {
  const data = await store.loadGithubAppInstallations();
  installations.value = data.items;
  repositories.value = data.repositories;
}

async function retry(): Promise<void> {
  loading.value = true;
  loadError.value = "";
  try {
    await refresh();
  } catch (error) {
    loadError.value = errorMessage(error, "加载 GitHub App 授权失败");
  } finally {
    loading.value = false;
  }
}

function installApp(): void {
  store.installGithubApp("/settings/personal");
}

function openManagePage(installation: GithubAppInstallation): void {
  confirmExternalOpen(githubAppInstallationSettingsUrl(installation));
}

async function syncInstallation(installation: GithubAppInstallation): Promise<void> {
  if (busy.value) return;
  syncingId.value = installation.installation_id;
  try {
    await store.syncGithubAppInstallation(installation.installation_id);
    await Promise.all([refresh(), authStore.loadCurrentUser({ force: true })]);
    message.success(`已同步 @${installation.account_login} 的授权仓库`);
  } catch (error) {
    message.error(errorMessage(error, "同步 GitHub App 安装失败"));
  } finally {
    syncingId.value = "";
  }
}

async function unlinkInstallation(installation: GithubAppInstallation): Promise<void> {
  if (busy.value) return;
  unlinkingId.value = installation.installation_id;
  try {
    await store.unlinkGithubAppInstallation(installation.installation_id);
    await Promise.all([refresh(), authStore.loadCurrentUser({ force: true })]);
    message.success("已解除 GitHub App 绑定");
  } catch (error) {
    message.error(errorMessage(error, "解除 GitHub App 绑定失败"));
  } finally {
    unlinkingId.value = "";
  }
}

function confirmUnlink(installation: GithubAppInstallation): void {
  dialog.warning({
    title: "解除 GitHub App 绑定",
    content: `解除后，当前账号将无法再通过 @${installation.account_login} 的安装授权提交或更新组织插件仓库；GitHub 上的应用安装不会受影响，已上架插件也不会自动下架。`,
    positiveText: "确认解绑",
    negativeText: "取消",
    onPositiveClick: () => unlinkInstallation(installation),
  });
}

onMounted(async () => {
  if (!appAvailable.value && !props.hasInstallation) return;
  loading.value = true;
  loadError.value = "";
  try {
    await refresh();
    await handleGithubAppCallback(async () => {
      await authStore.loadCurrentUser({ force: true });
      await refresh();
    });
  } catch (error) {
    loadError.value = errorMessage(error, "加载 GitHub App 授权失败");
  } finally {
    loading.value = false;
  }
});
</script>

<template>
  <section v-if="visible" class="settings-section github-app-section">
    <div class="section-heading">
      <div class="section-icon">
        <NIcon><LogoGithub /></NIcon>
      </div>
      <div class="section-heading-copy">
        <p class="section-kicker">团队与组织仓库授权</p>
        <h2 class="section-title">GitHub App 组织仓库授权</h2>
      </div>
      <NButton
        v-if="appAvailable"
        type="primary"
        size="small"
        class="install-button"
        @click="installApp"
      >
        <template #icon>
          <NIcon><AddOutline /></NIcon>
        </template>
        {{ installations.length ? "新增组织授权" : "安装 GitHub App" }}
      </NButton>
    </div>

    <p class="section-description">
      通过 GitHub App 授权组织或团队仓库后，无需绑定个人 GitHub OAuth
      即可提交和管理该组织名下的公开插件。
    </p>

    <NAlert v-if="loadError" type="error" :bordered="false" class="section-alert">
      <div class="error-row">
        <span>{{ loadError }}</span>
        <NButton size="tiny" tertiary @click="retry">重试</NButton>
      </div>
    </NAlert>

    <NSpin :show="loading">
      <div v-if="installationsWithRepos.length" class="installation-list">
        <article
          v-for="item in installationsWithRepos"
          :key="item.installation_id"
          class="installation-card"
          :data-status="item.status"
        >
          <div class="installation-head">
            <div class="installation-identity">
              <NIcon class="account-type-icon">
                <BusinessOutline v-if="item.account_type === 'Organization'" />
                <PersonOutline v-else />
              </NIcon>
              <div class="installation-title">
                <strong>@{{ item.account_login || item.account_id }}</strong>
                <div class="installation-tags">
                  <NTag size="small" :bordered="false">
                    {{ item.account_type === "Organization" ? "Organization" : "User" }}
                  </NTag>
                  <NTag
                    size="small"
                    round
                    :type="statusTag(item.status).type"
                    :data-status="item.status"
                  >
                    {{ statusTag(item.status).label }}
                  </NTag>
                </div>
              </div>
            </div>
            <NSpace :size="8" class="installation-actions">
              <NButton size="small" secondary :disabled="busy" @click="openManagePage(item)">
                <template #icon>
                  <NIcon><OpenOutline /></NIcon>
                </template>
                管理仓库范围
              </NButton>
              <NButton
                v-if="!isTerminal(item.status)"
                size="small"
                secondary
                :loading="syncingId === item.installation_id"
                :disabled="busy"
                @click="syncInstallation(item)"
              >
                <template #icon>
                  <NIcon><RefreshOutline /></NIcon>
                </template>
                同步仓库
              </NButton>
              <NButton
                v-if="!isTerminal(item.status)"
                size="small"
                secondary
                type="error"
                :loading="unlinkingId === item.installation_id"
                :disabled="busy"
                @click="confirmUnlink(item)"
              >
                <template #icon>
                  <NIcon><UnlinkOutline /></NIcon>
                </template>
                解除绑定
              </NButton>
            </NSpace>
          </div>

          <div class="installation-meta">
            <span>安装 ID：{{ item.installation_id }}</span>
            <span>
              授权范围：{{ item.repository_selection === "all" ? "全部仓库" : "选定仓库" }}
            </span>
            <span v-if="item.installed_by_github_login">
              操作人：@{{ item.installed_by_github_login }}
            </span>
          </div>

          <div class="installation-repos">
            <span class="repo-count">已授权 {{ item.repos.length }} 个公开插件仓库</span>
            <div v-if="item.repos.length" class="repo-preview">
              <span
                v-for="repo in item.repos.slice(0, 3)"
                :key="repo.repo_external_id"
                class="repo-chip"
              >
                {{ repo.full_name }}
              </span>
              <span v-if="item.repos.length > 3" class="repo-more">
                等 {{ item.repos.length }} 个仓库
              </span>
            </div>
            <span v-else-if="item.status === 'active'" class="repo-empty">
              暂无符合条件的公开 astrbot_plugin_* 仓库
            </span>
          </div>
        </article>
      </div>
      <NAlert v-else-if="!loading && !loadError" type="info" :bordered="false">
        尚未绑定 GitHub App 安装。点击“安装 GitHub
        App”选择组织与公开插件仓库，即可在提交页直接选用。
      </NAlert>
    </NSpin>
  </section>
</template>

<style scoped>
.settings-section {
  padding: 22px;
  border: 1px solid var(--border-color);
  border-radius: 8px;
  background: var(--card-color);
  box-shadow: var(--shadow-sm);
  min-width: 0;
}

.section-heading {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}

.section-icon {
  width: 34px;
  height: 34px;
  display: grid;
  flex: none;
  place-items: center;
  color: #0e74e4;
  background: rgba(14, 116, 228, 0.12);
  border-radius: 8px;
}

.section-heading-copy {
  flex: 1;
  min-width: 0;
}

.section-kicker,
.section-title,
.section-description {
  margin: 0;
}

.section-kicker,
.section-description,
.installation-meta,
.repo-count,
.repo-empty,
.repo-more {
  color: var(--text-color-3);
  font-size: 12px;
}

.section-title {
  font-size: 18px;
  line-height: 1.3;
}

.section-description {
  margin-bottom: 16px;
  line-height: 1.6;
}

.section-alert {
  margin-bottom: 14px;
}

.error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.installation-list {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 10px;
}

.installation-card {
  display: grid;
  gap: 10px;
  padding: 14px;
  border: 1px solid var(--border-color);
  border-radius: 8px;
  background: var(--body-color);
  min-width: 0;
}

.installation-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-width: 0;
}

.installation-identity {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.account-type-icon {
  flex: none;
  color: var(--text-color-2);
  font-size: 22px;
}

.installation-title {
  display: grid;
  gap: 4px;
  min-width: 0;
}

.installation-title strong {
  overflow-wrap: anywhere;
}

.installation-tags,
.installation-meta,
.repo-preview {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.installation-actions {
  flex: none;
}

.installation-meta {
  gap: 12px;
}

.installation-repos {
  display: grid;
  gap: 6px;
  min-width: 0;
}

.repo-chip {
  max-width: 100%;
  padding: 2px 8px;
  overflow: hidden;
  color: var(--text-color-2);
  background: var(--bg-hover);
  border: 1px solid var(--border-color);
  border-radius: 6px;
  font-size: 12px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (max-width: 720px) {
  .section-heading,
  .installation-head {
    align-items: flex-start;
    flex-direction: column;
  }

  .install-button,
  .installation-actions {
    width: 100%;
  }

  .installation-actions :deep(.n-button) {
    flex: 1;
  }
}

@media (max-width: 640px) {
  .settings-section {
    padding: 16px;
  }
}
</style>
