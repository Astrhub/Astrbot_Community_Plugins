<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, shallowRef, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { storeToRefs } from "pinia";
import {
  NButton,
  NIcon,
  NLayoutHeader,
  NSpin,
  NTabPane,
  NTabs,
  useDialog,
  useMessage,
} from "naive-ui";
import type { DialogOptions } from "naive-ui";
import { ArrowBack } from "@vicons/ionicons5";
import AccessKeyManager from "@/components/settings/AccessKeyManager.vue";
import NotificationPreferencesSection from "@/components/settings/NotificationPreferencesSection.vue";
import ProfileAccountSection from "@/components/settings/ProfileAccountSection.vue";
import SessionDeviceManager from "@/components/settings/SessionDeviceManager.vue";
import PluginCollaborationSection, {
  type InviteGrantPayload,
  type UpdateGrantPayload,
} from "@/components/settings/PluginCollaborationSection.vue";
import { usePluginStore } from "@/stores/plugins";
import { useAuthStore } from "@/stores/auth";
import { useSiteStore } from "@/stores/site";
import type {
  ApiKey,
  OAuthIdentity,
  OAuthProviderKey,
  Plugin,
  PluginManagementGrant,
  PluginManagementGrantsResponse,
  UserSession,
} from "@/types";

const route = useRoute();
const router = useRouter();
const message = useMessage();
const dialog = useDialog();
const store = usePluginStore();
const siteStore = useSiteStore();
const authStore = useAuthStore();
const { currentUser } = storeToRefs(authStore);
const { siteConfig } = storeToRefs(siteStore);
const currentIdentityId = computed(() => {
  const id = currentUser.value?.id;
  return id == null ? "" : String(id);
});
const {
  acceptPluginGrant,
  createMyApiKey,
  createPluginGrant,
  declinePluginGrant,
  deleteMyApiKey,
  leavePluginGrant,
  loadMyApiKeys,
  loadMyPluginGrants,
  loadMyPluginPortfolio,
  revokePluginGrant,
  updatePluginGrant,
} = store;
const {
  deleteMyAvatar,
  loadCurrentUser,
  loadMySessions,
  loginWithOAuth,
  requestEmailChange,
  revokeMySession,
  revokeOtherSessions,
  unbindMyOAuthIdentity,
  updateMyPassword,
  updateProfile,
  uploadMyAvatar,
  verifyEmailChange,
} = authStore;

const activeTab = shallowRef("account");
const loading = shallowRef(true);
const savingProfile = shallowRef(false);
const savingPassword = shallowRef(false);
const savingEmail = shallowRef(false);
const oauthBusyId = shallowRef("");
const savingNotifications = shallowRef(false);
const loadingAccessKeys = shallowRef(false);
const creatingAccessKey = shallowRef(false);
const loadingSessions = shallowRef(false);
const revokingOtherSessions = shallowRef(false);
const avatarBusy = shallowRef(false);
const accessKeys = shallowRef<ApiKey[]>([]);
const newAccessKey = shallowRef("");
const accessKeyBusyIds = reactive<Record<string, string>>({});
const sessions = shallowRef<UserSession[]>([]);
const sessionBusyIds = reactive<Record<string, string>>({});
let componentActive = true;
let deviceTrackingActive = false;
let deviceGeneration = 0;
let sessionsRequestId = 0;
const pendingDeviceDialogs = new Set<{ destroy: () => void }>();
const pendingCurrentLogouts = new Set<{
  accountId: string;
  generation: number;
  allowSignedOutResult: boolean;
}>();
const collaborationGrants = shallowRef<PluginManagementGrantsResponse>({
  outgoing: [],
  incoming: [],
});
const ownedPlugins = shallowRef<Plugin[]>([]);
const loadingCollaboration = shallowRef(false);
const invitingCollaboration = shallowRef(false);
const collaborationBusyIds = reactive<Record<string, string>>({});
const formData = reactive({
  github_name: "",
  bio: "",
  github_token: "",
  github_refresh_interval_seconds: 3600,
  notification_email: "",
  notify_plugin_review: true,
  notify_comments: true,
  notify_replies: true,
  notify_likes: true,
  notify_unlist: true,
  email_notify_plugin_review: true,
  email_notify_pending_review: true,
  email_notify_comments: false,
  email_notify_replies: false,
  email_notify_likes: false,
  email_notify_unlist: true,
});

const isAdminUser = computed(() =>
  ["core_admin", "admin"].includes(String(currentUser.value?.role || "")),
);
const isDeveloper = computed(() => {
  if (typeof currentUser.value?.is_developer === "boolean") return currentUser.value.is_developer;
  return Boolean(
    currentUser.value?.github_login ||
    currentUser.value?.has_github_app_installation ||
    isAdminUser.value,
  );
});
const fallbackNotificationEmail = computed(() => {
  if (currentUser.value?.email_verified && currentUser.value?.email) {
    return currentUser.value.email;
  }
  return currentUser.value?.github_email || "";
});

const loadedBio = shallowRef("");

function normalizeBioInput(value: string | null | undefined): string {
  return String(value || "")
    .replace(/\r\n?/g, "\n")
    .trim();
}

function applyCurrentUser() {
  formData.github_name = currentUser.value?.github_name || "";
  formData.bio = currentUser.value?.bio || "";
  loadedBio.value = normalizeBioInput(formData.bio);
  formData.github_token = "";
  formData.github_refresh_interval_seconds = Number(
    currentUser.value?.github_refresh_interval_seconds || 3600,
  );
  formData.notification_email = currentUser.value?.notification_email || "";
  formData.notify_plugin_review = currentUser.value?.notify_plugin_review !== false;
  formData.notify_comments = currentUser.value?.notify_comments !== false;
  formData.notify_replies = currentUser.value?.notify_replies !== false;
  formData.notify_likes = currentUser.value?.notify_likes !== false;
  formData.notify_unlist = currentUser.value?.notify_unlist !== false;
  formData.email_notify_plugin_review = currentUser.value?.email_notify_plugin_review !== false;
  formData.email_notify_pending_review = currentUser.value?.email_notify_pending_review !== false;
  formData.email_notify_comments = currentUser.value?.email_notify_comments === true;
  formData.email_notify_replies = currentUser.value?.email_notify_replies === true;
  formData.email_notify_likes = currentUser.value?.email_notify_likes === true;
  formData.email_notify_unlist = currentUser.value?.email_notify_unlist !== false;
}

async function handleUploadAvatar(payload: { file: File; onCompleted?: () => void }) {
  avatarBusy.value = true;
  try {
    await uploadMyAvatar(payload.file);
    payload.onCompleted?.();
    message.success("头像已更新");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "上传头像失败");
  } finally {
    avatarBusy.value = false;
  }
}

async function handleRemoveAvatar() {
  avatarBusy.value = true;
  try {
    await deleteMyAvatar();
    message.success("已清除上传的头像");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "清除头像失败");
  } finally {
    avatarBusy.value = false;
  }
}

async function saveProfile() {
  savingProfile.value = true;
  try {
    const payload: Record<string, unknown> = {
      github_name: formData.github_name.trim(),
      github_refresh_interval_seconds: Number(formData.github_refresh_interval_seconds || 3600),
    };
    const normalizedBio = normalizeBioInput(formData.bio);
    if (normalizedBio !== loadedBio.value) {
      payload.bio = normalizedBio;
    }
    if (formData.github_token.trim()) {
      payload.github_token = formData.github_token.trim();
    }
    await updateProfile(payload);
    applyCurrentUser();
    message.success("个人资料已保存");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "保存失败");
  } finally {
    savingProfile.value = false;
  }
}

async function saveNotificationPreferences() {
  savingNotifications.value = true;
  try {
    await updateProfile({
      notification_email: formData.notification_email.trim(),
      notify_plugin_review: formData.notify_plugin_review,
      notify_comments: formData.notify_comments,
      notify_replies: formData.notify_replies,
      notify_likes: formData.notify_likes,
      notify_unlist: formData.notify_unlist,
      email_notify_plugin_review: formData.email_notify_plugin_review,
      email_notify_pending_review: formData.email_notify_pending_review,
      email_notify_comments: formData.email_notify_comments,
      email_notify_replies: formData.email_notify_replies,
      email_notify_likes: formData.email_notify_likes,
      email_notify_unlist: formData.email_notify_unlist,
    });
    applyCurrentUser();
    message.success("通知设置已保存");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "保存失败");
  } finally {
    savingNotifications.value = false;
  }
}

async function refreshAccessKeys() {
  loadingAccessKeys.value = true;
  try {
    accessKeys.value = await loadMyApiKeys();
  } catch (error) {
    message.error(error instanceof Error ? error.message : "访问密钥加载失败");
  } finally {
    loadingAccessKeys.value = false;
  }
}

function isDeviceContextActive(accountId: string, generation: number): boolean {
  return (
    componentActive &&
    deviceTrackingActive &&
    generation === deviceGeneration &&
    accountId === currentIdentityId.value
  );
}

// naive-ui 在取消、关闭、确认完成和 destroy() 之后都会触发 onAfterLeave，弹窗离场后即可从待清理集合移除。
function showDeviceDialog(options: DialogOptions): void {
  const dialogReactive = dialog.warning({
    ...options,
    onAfterLeave: () => {
      options.onAfterLeave?.();
      pendingDeviceDialogs.delete(dialogReactive);
    },
  });
  pendingDeviceDialogs.add(dialogReactive);
}

function destroyDeviceDialogs(): void {
  for (const item of pendingDeviceDialogs) item.destroy();
  pendingDeviceDialogs.clear();
}

function invalidateDeviceState(): void {
  deviceGeneration += 1;
  sessionsRequestId += 1;
  sessions.value = [];
  loadingSessions.value = false;
  revokingOtherSessions.value = false;
  for (const key of Object.keys(sessionBusyIds)) delete sessionBusyIds[key];
  destroyDeviceDialogs();
}

async function refreshSessions() {
  const accountId = currentIdentityId.value;
  if (!componentActive || !deviceTrackingActive || !accountId) return;
  const generation = deviceGeneration;
  const requestId = ++sessionsRequestId;
  loadingSessions.value = true;
  try {
    const items = await loadMySessions();
    if (!isDeviceContextActive(accountId, generation) || requestId !== sessionsRequestId) return;
    sessions.value = items;
  } catch (error) {
    if (!isDeviceContextActive(accountId, generation) || requestId !== sessionsRequestId) return;
    message.error(error instanceof Error ? error.message : "登录设备列表加载失败");
  } finally {
    if (isDeviceContextActive(accountId, generation) && requestId === sessionsRequestId) {
      loadingSessions.value = false;
    }
  }
}

function confirmRevokeSession(session: UserSession) {
  const accountId = currentIdentityId.value;
  if (!accountId) return;
  const generation = deviceGeneration;
  showDeviceDialog({
    title: session.is_current ? "退出当前设备" : "下线该登录设备",
    content: session.is_current
      ? "退出后当前浏览器需要重新登录。"
      : `确认下线“${session.device_label || "未知设备"}”吗？该设备将立即失去登录状态。`,
    positiveText: session.is_current ? "退出" : "下线",
    negativeText: "取消",
    onPositiveClick: async () => {
      if (!isDeviceContextActive(accountId, generation)) return;
      const logoutToken = session.is_current
        ? { accountId, generation, allowSignedOutResult: false }
        : null;
      if (logoutToken) pendingCurrentLogouts.add(logoutToken);
      sessionBusyIds[session.id] = "revoke";
      try {
        const result = await revokeMySession(session.id);
        if (!result) return;
        if (result.is_current) {
          if (
            componentActive &&
            logoutToken?.allowSignedOutResult &&
            currentIdentityId.value === ""
          ) {
            message.success("已退出当前设备");
            router.replace("/");
          }
          return;
        }
        if (!isDeviceContextActive(accountId, generation)) return;
        sessions.value = sessions.value.filter((item) => item.id !== session.id);
        message.success("已下线该设备");
      } catch (error) {
        if (isDeviceContextActive(accountId, generation)) {
          message.error(error instanceof Error ? error.message : "下线设备失败");
        }
      } finally {
        if (logoutToken) pendingCurrentLogouts.delete(logoutToken);
        if (isDeviceContextActive(accountId, generation)) delete sessionBusyIds[session.id];
      }
    },
  });
}

function confirmRevokeOtherSessions() {
  const accountId = currentIdentityId.value;
  if (!accountId) return;
  const generation = deviceGeneration;
  showDeviceDialog({
    title: "注销其他所有设备",
    content: "除当前设备外，其他所有已登录和受信任设备都会立即下线。",
    positiveText: "全部下线",
    negativeText: "取消",
    onPositiveClick: async () => {
      if (!isDeviceContextActive(accountId, generation)) return;
      revokingOtherSessions.value = true;
      try {
        const result = await revokeOtherSessions();
        if (!result) return;
        if (!isDeviceContextActive(accountId, generation)) return;
        sessions.value = sessions.value.filter((item) => item.is_current);
        message.success(
          result.revoked_count > 0
            ? `已注销 ${result.revoked_count} 台其他设备`
            : "当前没有其他活跃设备",
        );
      } catch (error) {
        if (isDeviceContextActive(accountId, generation)) {
          message.error(error instanceof Error ? error.message : "注销其他设备失败");
        }
      } finally {
        if (isDeviceContextActive(accountId, generation)) revokingOtherSessions.value = false;
      }
    },
  });
}

async function createAccessKey(payload: Record<string, unknown>) {
  const epoch = authStore.authEpoch;
  const accountId = currentIdentityId.value;
  if (!componentActive || !accountId || creatingAccessKey.value) return;
  const isCurrent = () =>
    componentActive && accountId === currentIdentityId.value && epoch === authStore.authEpoch;
  creatingAccessKey.value = true;
  newAccessKey.value = "";
  try {
    const { key, ...metadata } = await createMyApiKey(payload);
    if (!isCurrent()) return;
    newAccessKey.value = key;
    accessKeys.value = [metadata, ...accessKeys.value.filter((item) => item.id !== metadata.id)];
    message.success("访问密钥已生成");
  } catch (error) {
    if (isCurrent()) message.error(error instanceof Error ? error.message : "生成访问密钥失败");
  } finally {
    if (isCurrent()) creatingAccessKey.value = false;
  }
}

function deleteAccessKey(apiKey: ApiKey) {
  dialog.warning({
    title: "删除访问密钥",
    content: `${apiKey.name || "这个访问密钥"} 删除后，正在使用它的插件或脚本会立刻失效。`,
    positiveText: "删除",
    negativeText: "取消",
    onPositiveClick: async () => {
      const keyId = String(apiKey.id);
      accessKeyBusyIds[keyId] = "delete";
      try {
        const { deleted } = await deleteMyApiKey(apiKey.id);
        accessKeys.value = accessKeys.value.filter((item) => item.id !== apiKey.id);
        if (deleted === 1) message.success("访问密钥已删除");
        else message.info("此访问密钥已不存在");
      } catch (error) {
        message.error(error instanceof Error ? error.message : "删除访问密钥失败");
      } finally {
        delete accessKeyBusyIds[keyId];
      }
    },
  });
}

async function copyAccessKey(key: string) {
  try {
    await navigator.clipboard.writeText(key);
    message.success("访问密钥已复制");
  } catch {
    message.error("复制失败，请手动复制");
  }
}

async function handleUpdatePassword(payload: {
  current_password?: string;
  new_password: string;
  email?: string;
}) {
  savingPassword.value = true;
  try {
    await updateMyPassword(payload);
    await refreshSessions();
    message.success("登录密码已更新，其他设备已自动下线");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "更新密码失败");
  } finally {
    savingPassword.value = false;
  }
}

async function handleRequestEmailChange(payload: {
  current_password: string;
  new_email: string;
  onPending?: (changeId: string) => void;
  onCompleted?: () => void;
}) {
  savingEmail.value = true;
  try {
    const result = await requestEmailChange({
      current_password: payload.current_password,
      new_email: payload.new_email,
    });
    if (result.completed || result.verification_required === false) {
      message.success("登录邮箱已更新");
      payload.onCompleted?.();
    } else if (result.change_id) {
      message.success("验证码已发送至新邮箱，请查收");
      payload.onPending?.(result.change_id);
    }
  } catch (error) {
    message.error(error instanceof Error ? error.message : "修改邮箱失败");
  } finally {
    savingEmail.value = false;
  }
}

async function handleVerifyEmailChange(payload: {
  change_id: string;
  code: string;
  onCompleted?: () => void;
}) {
  savingEmail.value = true;
  try {
    await verifyEmailChange({ change_id: payload.change_id, code: payload.code });
    message.success("登录邮箱已验证并更新");
    payload.onCompleted?.();
  } catch (error) {
    message.error(error instanceof Error ? error.message : "验证新邮箱失败");
  } finally {
    savingEmail.value = false;
  }
}

function handleConnectOAuth(provider: OAuthProviderKey) {
  loginWithOAuth(provider, "/settings/personal");
}

async function handleUnbindOAuth(identity: OAuthIdentity) {
  oauthBusyId.value = identity.id;
  try {
    await unbindMyOAuthIdentity(identity.id);
    message.success("OAuth 账号已解绑");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "解绑失败");
  } finally {
    oauthBusyId.value = "";
  }
}

function goBack() {
  router.back();
}

async function refreshCollaboration() {
  loadingCollaboration.value = true;
  try {
    const [grants, portfolio] = await Promise.all([
      loadMyPluginGrants(),
      isDeveloper.value ? loadMyPluginPortfolio() : Promise.resolve(null),
    ]);
    collaborationGrants.value = grants;
    if (portfolio) ownedPlugins.value = portfolio.items;
  } catch (error) {
    message.error(error instanceof Error ? error.message : "协作授权加载失败");
  } finally {
    loadingCollaboration.value = false;
  }
}

async function handleInviteGrant(payload: InviteGrantPayload) {
  invitingCollaboration.value = true;
  try {
    await createPluginGrant({
      grantee_username: payload.grantee_username,
      scope: payload.scope,
      plugin_ids: payload.plugin_ids,
      ...(payload.note ? { note: payload.note } : {}),
    });
    payload.onCompleted?.();
    await refreshCollaboration();
    message.success("协作邀请已发送");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "发起协作邀请失败");
  } finally {
    invitingCollaboration.value = false;
  }
}

async function handleUpdateGrant(payload: UpdateGrantPayload) {
  collaborationBusyIds[payload.grantId] = "update";
  try {
    await updatePluginGrant(payload.grantId, {
      scope: payload.scope,
      plugin_ids: payload.plugin_ids,
    });
    payload.onCompleted?.();
    await refreshCollaboration();
    message.success("协作授权范围已更新并立即生效");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "更新协作授权失败");
  } finally {
    delete collaborationBusyIds[payload.grantId];
  }
}

function confirmRevokeGrant(grant: PluginManagementGrant) {
  dialog.warning({
    title: "撤销协作授权",
    content: `撤销后，@${grant.grantee_username} 将立即失去相关插件的管理权限。`,
    positiveText: "撤销授权",
    negativeText: "取消",
    onPositiveClick: async () => {
      collaborationBusyIds[grant.id] = "revoke";
      try {
        await revokePluginGrant(grant.id);
        await Promise.all([refreshCollaboration(), loadCurrentUser({ force: true })]);
        message.success("已撤销协作授权");
      } catch (error) {
        message.error(error instanceof Error ? error.message : "撤销协作授权失败");
      } finally {
        delete collaborationBusyIds[grant.id];
      }
    },
  });
}

async function handleAcceptGrant(grant: PluginManagementGrant) {
  collaborationBusyIds[grant.id] = "accept";
  try {
    await acceptPluginGrant(grant.id);
    await Promise.all([refreshCollaboration(), loadCurrentUser({ force: true })]);
    message.success("已接受协作邀请，现在可以协助管理该插件");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "接受协作邀请失败");
  } finally {
    delete collaborationBusyIds[grant.id];
  }
}

async function handleDeclineGrant(grant: PluginManagementGrant) {
  collaborationBusyIds[grant.id] = "decline";
  try {
    await declinePluginGrant(grant.id);
    await refreshCollaboration();
    message.success("已拒绝协作邀请");
  } catch (error) {
    message.error(error instanceof Error ? error.message : "拒绝协作邀请失败");
  } finally {
    delete collaborationBusyIds[grant.id];
  }
}

function confirmLeaveGrant(grant: PluginManagementGrant) {
  dialog.warning({
    title: "退出插件协作",
    content: `退出后，你将立即失去 @${grant.owner_username} 授权插件的管理权限。`,
    positiveText: "退出协作",
    negativeText: "取消",
    onPositiveClick: async () => {
      collaborationBusyIds[grant.id] = "leave";
      try {
        await leavePluginGrant(grant.id);
        await Promise.all([refreshCollaboration(), loadCurrentUser({ force: true })]);
        message.success("已退出协作");
      } catch (error) {
        message.error(error instanceof Error ? error.message : "退出协作失败");
      } finally {
        delete collaborationBusyIds[grant.id];
      }
    },
  });
}

watch(
  currentIdentityId,
  (nextId, previousId) => {
    if (!deviceTrackingActive || !componentActive) return;
    if (!nextId && previousId) {
      for (const pending of pendingCurrentLogouts) {
        if (pending.accountId === previousId && pending.generation === deviceGeneration) {
          pending.allowSignedOutResult = true;
        }
      }
    }
    invalidateDeviceState();
    applyCurrentUser();
    if (nextId) void refreshSessions();
  },
  { flush: "sync" },
);

watch(
  () => route.query.section,
  (section) => {
    if (section === "collaboration") {
      activeTab.value = "collaboration";
      if (currentUser.value) void refreshCollaboration();
    }
  },
  { immediate: true },
);

watch(
  [currentIdentityId, () => authStore.authEpoch],
  () => {
    newAccessKey.value = "";
    creatingAccessKey.value = false;
  },
  { flush: "sync" },
);

watch(activeTab, (tab) => {
  if (tab === "collaboration" && currentUser.value) void refreshCollaboration();
});

onBeforeUnmount(() => {
  componentActive = false;
  newAccessKey.value = "";
  deviceTrackingActive = false;
  invalidateDeviceState();
  pendingCurrentLogouts.clear();
});

onMounted(async () => {
  await loadCurrentUser();
  if (!componentActive) return;
  if (!currentUser.value) {
    message.warning("请先登录");
    router.replace("/");
    return;
  }
  applyCurrentUser();
  deviceTrackingActive = true;
  const tasks: Promise<unknown>[] = [refreshAccessKeys(), refreshSessions()];
  if (activeTab.value === "collaboration") tasks.push(refreshCollaboration());
  await Promise.allSettled(tasks);
  if (!componentActive) return;
  loading.value = false;
  if (route.hash === "#profile-bio") {
    await nextTick();
    document.getElementById("profile-bio")?.scrollIntoView({ behavior: "smooth", block: "center" });
  }
});
</script>

<template>
  <div class="profile-page">
    <NLayoutHeader class="profile-header">
      <div class="header-content">
        <div class="header-left">
          <NButton quaternary circle @click="goBack" aria-label="返回">
            <template #icon>
              <NIcon><ArrowBack /></NIcon>
            </template>
          </NButton>
          <div class="header-copy">
            <p class="eyebrow">个人设置</p>
            <h1 class="page-title">账号设置</h1>
          </div>
        </div>
      </div>
    </NLayoutHeader>

    <main class="profile-content">
      <NSpin :show="loading">
        <NTabs v-model:value="activeTab" type="line" animated class="profile-tabs">
          <NTabPane name="account" tab="账号资料" display-directive="show">
            <div class="profile-tab-content">
              <ProfileAccountSection
                v-model:github-name="formData.github_name"
                v-model:bio="formData.bio"
                v-model:github-token="formData.github_token"
                v-model:refresh-interval="formData.github_refresh_interval_seconds"
                :current-user="currentUser"
                :auth-config="siteConfig.auth"
                :saving="savingProfile"
                :password-saving="savingPassword"
                :email-saving="savingEmail"
                :oauth-busy-id="oauthBusyId"
                :avatar-busy="avatarBusy"
                @upload-avatar="handleUploadAvatar"
                @remove-avatar="handleRemoveAvatar"
                @save="saveProfile"
                @connect-oauth="handleConnectOAuth"
                @unbind-oauth="handleUnbindOAuth"
                @update-password="handleUpdatePassword"
                @request-email-change="handleRequestEmailChange"
                @verify-email-change="handleVerifyEmailChange"
              />
            </div>
          </NTabPane>

          <NTabPane name="notifications" tab="通知偏好" display-directive="show">
            <div class="profile-tab-content">
              <NotificationPreferencesSection
                v-model:notification-email="formData.notification_email"
                v-model:notify-plugin-review="formData.notify_plugin_review"
                v-model:notify-comments="formData.notify_comments"
                v-model:notify-replies="formData.notify_replies"
                v-model:notify-likes="formData.notify_likes"
                v-model:notify-unlist="formData.notify_unlist"
                v-model:email-notify-plugin-review="formData.email_notify_plugin_review"
                v-model:email-notify-pending-review="formData.email_notify_pending_review"
                v-model:email-notify-comments="formData.email_notify_comments"
                v-model:email-notify-replies="formData.email_notify_replies"
                v-model:email-notify-likes="formData.email_notify_likes"
                v-model:email-notify-unlist="formData.email_notify_unlist"
                :fallback-email="fallbackNotificationEmail"
                :show-pending-review-email="isAdminUser"
                :saving="savingNotifications"
                @save="saveNotificationPreferences"
              />
            </div>
          </NTabPane>

          <NTabPane name="collaboration" tab="协同管理" display-directive="show">
            <div class="profile-tab-content">
              <PluginCollaborationSection
                :grants="collaborationGrants"
                :owned-plugins="ownedPlugins"
                :loading="loadingCollaboration"
                :inviting="invitingCollaboration"
                :busy-ids="collaborationBusyIds"
                :is-developer="isDeveloper"
                @refresh="refreshCollaboration"
                @invite="handleInviteGrant"
                @update="handleUpdateGrant"
                @revoke="confirmRevokeGrant"
                @accept="handleAcceptGrant"
                @decline="handleDeclineGrant"
                @leave="confirmLeaveGrant"
              />
            </div>
          </NTabPane>

          <NTabPane name="access-keys" tab="访问密钥" display-directive="show">
            <div class="profile-tab-content">
              <AccessKeyManager
                :keys="accessKeys"
                :loading="loadingAccessKeys"
                :creating="creatingAccessKey"
                :busy-ids="accessKeyBusyIds"
                :new-key="newAccessKey"
                :can-create-write-key="isDeveloper"
                @refresh="refreshAccessKeys"
                @create="createAccessKey"
                @delete="deleteAccessKey"
                @copy-key="copyAccessKey"
                @clear-new-key="newAccessKey = ''"
              />
            </div>
          </NTabPane>

          <NTabPane name="sessions" tab="登录设备" display-directive="show">
            <div class="profile-tab-content">
              <SessionDeviceManager
                :sessions="sessions"
                :loading="loadingSessions"
                :revoking-others="revokingOtherSessions"
                :busy-ids="sessionBusyIds"
                @refresh="refreshSessions"
                @revoke="confirmRevokeSession"
                @revoke-others="confirmRevokeOtherSessions"
              />
            </div>
          </NTabPane>
        </NTabs>
      </NSpin>
    </main>
  </div>
</template>

<style scoped>
.profile-page {
  min-height: 100vh;
  background: var(--bg-base, var(--body-color));
  color: var(--text-primary, var(--text-color-base));
}

.profile-header {
  position: sticky;
  top: 0;
  z-index: 20;
  border-bottom: 1px solid var(--border-base, var(--border-color));
  background: var(--bg-header, var(--card-color));
  backdrop-filter: blur(18px);
  box-shadow: var(--shadow-sm);
}

.header-content {
  max-width: 1080px;
  margin: 0 auto;
  padding: 20px;
}

.header-left {
  display: flex;
  align-items: center;
  gap: 14px;
}

.header-copy {
  min-width: 0;
}

.eyebrow,
.page-title {
  margin: 0;
}

.eyebrow {
  color: var(--primary-color);
  font-size: 12px;
  font-weight: 700;
}

.page-title {
  color: var(--text-primary, var(--text-color-base));
  font-size: 24px;
  line-height: 1.25;
}

.profile-content {
  max-width: 1080px;
  margin: 0 auto;
  padding: 24px 20px 48px;
}

.profile-tabs :deep(.n-tabs-nav) {
  margin-bottom: 18px;
  padding: 0 12px;
  background: var(--bg-card, var(--card-color));
  border: 1px solid var(--border-base, var(--border-color));
  border-radius: 8px;
  box-shadow: var(--shadow-sm);
}

.profile-tabs :deep(.n-tabs-tab) {
  min-height: 46px;
}

.profile-tabs :deep(.n-tabs-pane-wrapper),
.profile-tabs :deep(.n-tab-pane) {
  min-width: 0;
}

.profile-tab-content {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 18px;
  min-width: 0;
}

@media (max-width: 640px) {
  .profile-content {
    padding: 20px 14px 38px;
  }
}
</style>
