<script setup lang="ts">
import { computed, onUnmounted, reactive, shallowRef, watch } from "vue";
import {
  NAlert,
  NButton,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NInputNumber,
  NSpace,
  NTag,
  useDialog,
  useMessage,
} from "naive-ui";
import {
  CameraOutline,
  CreateOutline,
  EyeOutline,
  KeyOutline,
  LinkOutline,
  LockClosedOutline,
  MailOutline,
  PersonCircleOutline,
  SaveOutline,
  TrashOutline,
  UnlinkOutline,
} from "@vicons/ionicons5";
import AvatarCropperModal from "@/components/settings/AvatarCropperModal.vue";
import GithubAppInstallations from "@/components/settings/GithubAppInstallations.vue";
import GitProviderIcon from "@/components/GitProviderIcon.vue";
import UserBioMarkdown from "@/components/UserBioMarkdown.vue";
import { usePluginStore } from "@/stores/plugins";
import { avatarVariantUrl, getGitProviderLabel, resolveMyAvatarUrl } from "@/utils/github";
import { renderSafeUserBioMarkdown, USER_BIO_MAX_LENGTH } from "@/utils/userBioMarkdown";
import type { AuthConfig, OAuthIdentity, OAuthProviderKey, User } from "@/types";

const githubName = defineModel("githubName", { type: String, default: "" });
const bio = defineModel("bio", { type: String, default: "" });
const githubToken = defineModel("githubToken", { type: String, default: "" });
const refreshInterval = defineModel("refreshInterval", { type: Number, default: 3600 });

const props = withDefaults(
  defineProps<{
    currentUser: User | null;
    authConfig?: Partial<AuthConfig>;
    saving?: boolean;
    passwordSaving?: boolean;
    emailSaving?: boolean;
    oauthBusyId?: string;
    avatarBusy?: boolean;
  }>(),
  {
    currentUser: null,
    authConfig: () => ({}),
    saving: false,
    passwordSaving: false,
    emailSaving: false,
    oauthBusyId: "",
    avatarBusy: false,
  },
);

const emit = defineEmits<{
  save: [];
  "upload-avatar": [payload: { file: File; onCompleted?: () => void }];
  "remove-avatar": [];
  "update-password": [payload: { current_password?: string; new_password: string; email?: string }];
  "request-email-change": [
    payload: {
      current_password: string;
      new_email: string;
      onPending?: (changeId: string) => void;
      onCompleted?: () => void;
    },
  ];
  "verify-email-change": [payload: { change_id: string; code: string; onCompleted?: () => void }];
}>();

const message = useMessage();
const dialog = useDialog();

const publicUsername = computed(
  () =>
    props.currentUser?.public_username ||
    props.currentUser?.github_login ||
    props.currentUser?.internal_username ||
    "",
);
const hasGithubToken = computed(() => Boolean(props.currentUser?.has_github_token));
const hasPassword = computed(() => Boolean(props.currentUser?.has_password));
const userEmail = computed(() => String(props.currentUser?.email || "").trim());
const emailVerified = computed(() => Boolean(props.currentUser?.email_verified));
const oauthIdentities = computed<OAuthIdentity[]>(() => props.currentUser?.oauth_identities || []);
const showGithubAppSection = computed(() =>
  Boolean(
    (props.authConfig?.github_app_enabled && props.authConfig?.github_app_configured) ||
    props.currentUser?.has_github_app_installation,
  ),
);
const ALL_OAUTH_PROVIDERS: OAuthProviderKey[] = ["github", "gitlab", "gitee", "atomgit", "gitea"];
function isProviderEnabled(provider: OAuthProviderKey): boolean {
  const configured = props.authConfig?.oauth_providers;
  if (Array.isArray(configured) && configured.length > 0) {
    const matched = configured.find((item) => item.provider === provider);
    if (matched) return Boolean(matched.enabled);
  }
  const flagMap: Record<OAuthProviderKey, boolean | undefined> = {
    github: props.authConfig?.github_login_enabled,
    gitlab: props.authConfig?.gitlab_login_enabled,
    gitee: props.authConfig?.gitee_login_enabled,
    atomgit: props.authConfig?.atomgit_login_enabled,
    gitea: props.authConfig?.gitea_login_enabled,
  };
  return Boolean(flagMap[provider]);
}
const oauthProviderRows = computed(() =>
  ALL_OAUTH_PROVIDERS.map((provider) => ({
    provider,
    label: getGitProviderLabel(provider),
    enabled: isProviderEnabled(provider),
    identity: oauthIdentities.value.find((item) => item.provider === provider) || null,
  })),
);
const avatarInputRef = shallowRef<HTMLInputElement | null>(null);
const cropperOpen = shallowRef(false);
const cropperFile = shallowRef<File | null>(null);
const bioPreviewMode = shallowRef(false);
const hasBioPreviewContent = computed(
  () => bioPreviewMode.value && Boolean(renderSafeUserBioMarkdown(bio.value)),
);
const countBioCodePoints = (value: string): number => Array.from(value).length;

function pickAvatar() {
  avatarInputRef.value?.click();
}

function onAvatarChosen(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0] || null;
  input.value = "";
  if (!file) return;
  cropperFile.value = file;
  cropperOpen.value = true;
}

function onCropConfirm(payload: { file: File }) {
  emit("upload-avatar", {
    file: payload.file,
    onCompleted: () => onAvatarUploaded(),
  });
}

function onAvatarUploaded() {
  cropperOpen.value = false;
  cropperFile.value = null;
}

function confirmRemoveAvatar() {
  dialog.warning({
    title: "清除已上传头像",
    content: "清除后将回退到 OAuth 账号提供的头像；如果没有任何 OAuth 头像，会显示默认占位图。",
    positiveText: "确认清除",
    negativeText: "取消",
    onPositiveClick: () => emit("remove-avatar"),
  });
}

function connectProvider(provider: OAuthProviderKey): void {
  if (provider === "github") emit("connect-github");
  emit("connect-oauth", provider);
}
function rotationTag(identity: OAuthIdentity): { label: string; type: "warning" | "error" } | null {
  if (identity.rotation_status === "reauth_required") {
    return { label: "需要重新授权", type: "error" };
  }
  if (identity.rotation_status === "expired") {
    return { label: "令牌已过期", type: "warning" };
  }
  return null;
}
const emailVerificationRequired = computed(
  () => props.authConfig?.email_verification_required !== false,
);
const emailServiceEnabled = computed(() => Boolean(props.authConfig?.email_service_enabled));

const tierInfo = computed(() => {
  const tier = props.currentUser?.account_tier || props.currentUser?.role || "user";
  if (tier === "core_admin") return { label: "核心管理员", type: "error" as const };
  if (tier === "admin") return { label: "管理员", type: "warning" as const };
  if (tier === "developer") return { label: "开发者", type: "info" as const };
  return { label: "注册用户", type: "default" as const };
});

const avatarLoadFailed = shallowRef(false);
const pluginStore = usePluginStore();
const profileAvatarUrl = computed(() =>
  avatarVariantUrl(
    resolveMyAvatarUrl(
      String(
        props.currentUser?.effective_avatar_url ||
          props.currentUser?.avatar_url ||
          props.currentUser?.avatar ||
          "",
      ).trim(),
      pluginStore.apiBaseUrl,
    ),
    256,
  ),
);
const showProfileAvatar = computed(
  () => Boolean(profileAvatarUrl.value) && !avatarLoadFailed.value,
);

watch(profileAvatarUrl, () => {
  avatarLoadFailed.value = false;
});

const passwordForm = reactive({
  currentPassword: "",
  newPassword: "",
  confirmPassword: "",
  email: "",
});

const emailForm = reactive({
  currentPassword: "",
  newEmail: "",
  changeId: "",
  code: "",
});

const emailChangeCooldown = shallowRef(0);
let cooldownTimer: number | undefined;

function startCooldown(): void {
  emailChangeCooldown.value = 60;
  if (cooldownTimer !== undefined) return;
  cooldownTimer = window.setInterval(() => {
    emailChangeCooldown.value -= 1;
    if (emailChangeCooldown.value <= 0) {
      window.clearInterval(cooldownTimer);
      cooldownTimer = undefined;
    }
  }, 1000);
}

onUnmounted(() => {
  if (cooldownTimer !== undefined) window.clearInterval(cooldownTimer);
});

function canUnbind(identity: OAuthIdentity): boolean {
  if (oauthIdentities.value.length > 1) return true;
  return hasPassword.value;
}

function submitPassword(): void {
  if (passwordForm.newPassword.length < 8) {
    message.warning("新密码长度不能少于 8 个字符");
    return;
  }
  if (passwordForm.newPassword !== passwordForm.confirmPassword) {
    message.warning("两次输入的密码不一致");
    return;
  }
  if (hasPassword.value && !passwordForm.currentPassword) {
    message.warning("请输入当前密码");
    return;
  }
  emit("update-password", {
    ...(hasPassword.value ? { current_password: passwordForm.currentPassword } : {}),
    new_password: passwordForm.newPassword,
    ...(!hasPassword.value && !userEmail.value && passwordForm.email.trim()
      ? { email: passwordForm.email.trim() }
      : {}),
  });
  passwordForm.currentPassword = "";
  passwordForm.newPassword = "";
  passwordForm.confirmPassword = "";
  passwordForm.email = "";
}

function submitEmailChangeRequest(): void {
  if (!emailForm.currentPassword) {
    message.warning("请先输入当前登录密码");
    return;
  }
  if (!emailForm.newEmail.trim()) {
    message.warning("请输入新的邮箱地址");
    return;
  }
  emit("request-email-change", {
    current_password: emailForm.currentPassword,
    new_email: emailForm.newEmail.trim(),
    onPending: (changeId: string) => {
      emailForm.changeId = changeId;
      startCooldown();
    },
    onCompleted: () => {
      emailForm.currentPassword = "";
      emailForm.newEmail = "";
      emailForm.changeId = "";
      emailForm.code = "";
    },
  });
}

function submitEmailChangeVerify(): void {
  if (!emailForm.changeId || !emailForm.code.trim()) {
    message.warning("请输入收到的 6 位验证码");
    return;
  }
  emit("verify-email-change", {
    change_id: emailForm.changeId,
    code: emailForm.code.trim(),
    onCompleted: () => {
      emailForm.currentPassword = "";
      emailForm.newEmail = "";
      emailForm.changeId = "";
      emailForm.code = "";
    },
  });
}

function confirmUnbind(identity: OAuthIdentity): void {
  dialog.warning({
    title: "解绑 OAuth 账号",
    content:
      "解绑后，你仍可使用本地密码或其他已绑定的 OAuth 登录。已上架或审核中的插件会继续保留在当前账号名下；但在重新绑定 OAuth 前将无法提交新插件、重新申请上架或修改插件仓库。",
    positiveText: "确认解绑",
    negativeText: "取消",
    onPositiveClick: () => emit("unbind-oauth", identity),
  });
}
</script>

<template>
  <div class="account-stack">
    <section class="settings-section">
      <div class="section-heading">
        <div class="section-icon">
          <NIcon><PersonCircleOutline /></NIcon>
        </div>
        <div>
          <p class="section-kicker">账号资料</p>
          <h2 class="section-title">个人信息与身份</h2>
        </div>
      </div>

      <div class="github-summary">
        <div class="github-main">
          <div class="profile-avatar-wrap">
            <span class="profile-avatar">
              <img
                v-if="showProfileAvatar"
                :src="profileAvatarUrl"
                :alt="`${publicUsername || '当前用户'}的头像`"
                class="profile-avatar__image"
                referrerpolicy="no-referrer"
                @error="avatarLoadFailed = true"
              />
              <NIcon v-else><PersonCircleOutline /></NIcon>
            </span>
            <div class="profile-avatar-actions">
              <NButton size="tiny" secondary :loading="avatarBusy" @click="pickAvatar">
                <template #icon>
                  <NIcon><CameraOutline /></NIcon>
                </template>
                {{ props.currentUser?.avatar_backend === "uploaded" ? "更换头像" : "上传头像" }}
              </NButton>
              <NButton
                v-if="props.currentUser?.avatar_backend === 'uploaded'"
                size="tiny"
                quaternary
                type="error"
                :disabled="avatarBusy"
                @click="confirmRemoveAvatar"
              >
                <template #icon>
                  <NIcon><TrashOutline /></NIcon>
                </template>
                清除
              </NButton>
            </div>
            <input
              ref="avatarInputRef"
              class="profile-avatar-input"
              type="file"
              accept="image/png,image/jpeg,image/webp"
              :disabled="avatarBusy"
              @change="onAvatarChosen"
            />
          </div>
          <div class="github-copy">
            <span class="summary-label">公开用户名</span>
            <strong>@{{ publicUsername || "未设置" }}</strong>
            <span v-if="userEmail" class="summary-meta">
              登录邮箱：{{ userEmail }}（{{ emailVerified ? "已验证" : "未验证" }}）
            </span>
          </div>
        </div>
        <NSpace :size="8">
          <NTag :type="tierInfo.type" size="small" round>{{ tierInfo.label }}</NTag>
          <NTag :type="oauthIdentities.length ? 'success' : 'warning'" size="small" round>
            {{
              oauthIdentities.length ? `已绑定 ${oauthIdentities.length} 个 OAuth` : "未绑定 OAuth"
            }}
          </NTag>
        </NSpace>
      </div>

      <NForm label-placement="top" class="settings-form">
        <NFormItem label="显示名称">
          <NInput v-model:value="githubName" placeholder="你的显示名称" />
        </NFormItem>

        <NFormItem id="profile-bio" label="个人简介">
          <div class="bio-editor">
            <div class="bio-editor__toolbar">
              <span class="bio-editor__hint">
                支持加粗、斜体、删除线、行内代码、列表、引用和链接，不支持嵌入图片或标题
              </span>
              <div class="bio-editor__tabs" role="group" aria-label="简介视图切换">
                <NButton
                  size="tiny"
                  :type="!bioPreviewMode ? 'primary' : 'default'"
                  :secondary="!bioPreviewMode"
                  :quaternary="bioPreviewMode"
                  @click="bioPreviewMode = false"
                >
                  <template #icon>
                    <NIcon><CreateOutline /></NIcon>
                  </template>
                  编辑
                </NButton>
                <NButton
                  size="tiny"
                  :type="bioPreviewMode ? 'primary' : 'default'"
                  :secondary="bioPreviewMode"
                  :quaternary="!bioPreviewMode"
                  @click="bioPreviewMode = true"
                >
                  <template #icon>
                    <NIcon><EyeOutline /></NIcon>
                  </template>
                  预览
                </NButton>
              </div>
            </div>

            <NInput
              v-if="!bioPreviewMode"
              v-model:value="bio"
              type="textarea"
              :maxlength="USER_BIO_MAX_LENGTH"
              :count-graphemes="countBioCodePoints"
              show-count
              :autosize="{ minRows: 3, maxRows: 7 }"
              placeholder="介绍一下你自己、关注方向或维护的插件，支持基础 Markdown 和链接"
            />

            <div v-else class="bio-preview-box">
              <UserBioMarkdown v-if="hasBioPreviewContent" :bio="bio" />
              <p v-else class="bio-preview-empty">暂无个人简介内容</p>
            </div>
          </div>
        </NFormItem>

        <div class="token-row">
          <NFormItem label="GitHub API Token">
            <NInput
              v-model:value="githubToken"
              type="password"
              show-password-on="click"
              :placeholder="
                hasGithubToken ? '已配置，留空保持不变' : 'ghp_... 或 fine-grained token'
              "
            >
              <template #prefix>
                <NIcon><KeyOutline /></NIcon>
              </template>
            </NInput>
            <template #feedback>
              {{ hasGithubToken ? "当前已配置 Token" : "当前未配置 Token" }}
            </template>
          </NFormItem>

          <NFormItem label="自动刷新间隔（秒）">
            <NInputNumber
              v-model:value="refreshInterval"
              :min="300"
              :max="86400"
              :step="300"
              class="interval-input"
            />
          </NFormItem>
        </div>

        <div class="section-actions">
          <NButton type="primary" :loading="saving" @click="emit('save')">
            <template #icon>
              <NIcon><SaveOutline /></NIcon>
            </template>
            保存资料
          </NButton>
        </div>
      </NForm>
      <AvatarCropperModal
        v-model:show="cropperOpen"
        :file="cropperFile"
        :uploading="avatarBusy"
        @confirm="onCropConfirm"
        @update:show="
          (value: boolean) => {
            if (!value) {
              cropperOpen = false;
              cropperFile = null;
            }
          }
        "
      />
    </section>

    <section class="settings-section">
      <div class="section-heading">
        <div class="section-icon">
          <NIcon><LinkOutline /></NIcon>
        </div>
        <div>
          <p class="section-kicker">开发者身份与第三方授权</p>
          <h2 class="section-title">OAuth 账号绑定</h2>
        </div>
      </div>

      <NAlert v-if="!oauthIdentities.length" type="info" :bordered="false" class="section-alert">
        绑定至少一个 OAuth 账号即可自动升级为开发者，获得提交插件、管理插件及创建写入权限 API Key
        的能力。
      </NAlert>

      <div class="oauth-list">
        <div v-for="row in oauthProviderRows" :key="row.provider" class="oauth-row">
          <div class="oauth-info">
            <GitProviderIcon :provider="row.provider" :size="20" class="oauth-provider-icon" />
            <div>
              <strong>
                {{ row.label }}
                <template v-if="row.identity"> · @{{ row.identity.provider_login }}</template>
                <NTag
                  v-if="row.identity && rotationTag(row.identity)"
                  :type="rotationTag(row.identity)!.type"
                  size="small"
                  round
                  style="margin-left: 6px"
                >
                  {{ rotationTag(row.identity)!.label }}
                </NTag>
              </strong>
              <span class="summary-meta">
                {{
                  row.identity
                    ? row.identity.profile_url || "已绑定"
                    : row.enabled
                      ? "未绑定"
                      : "未启用"
                }}
              </span>
            </div>
          </div>
          <NSpace v-if="row.identity" :size="8">
            <NButton
              v-if="row.enabled"
              size="small"
              secondary
              @click="connectProvider(row.provider)"
            >
              重新授权
            </NButton>
            <NButton
              size="small"
              secondary
              type="error"
              :disabled="!canUnbind(row.identity)"
              :loading="oauthBusyId === row.identity.id"
              :title="
                canUnbind(row.identity) ? undefined : '请先设置本地登录密码后再解绑最后一个 OAuth'
              "
              @click="confirmUnbind(row.identity)"
            >
              <template #icon>
                <NIcon><UnlinkOutline /></NIcon>
              </template>
              解绑
            </NButton>
          </NSpace>
          <NButton
            v-else
            type="primary"
            size="small"
            :disabled="!row.enabled"
            @click="connectProvider(row.provider)"
          >
            绑定 {{ row.label }}
          </NButton>
        </div>
      </div>
      <p v-if="oauthIdentities.length === 1 && !hasPassword" class="lockout-hint">
        当前账号尚未设置本地密码。如需解绑最后一个 OAuth
        账号，请先在下方设置登录密码，以免无法登录。
      </p>
    </section>

    <GithubAppInstallations
      v-if="showGithubAppSection"
      :auth-config="authConfig"
      :has-installation="Boolean(currentUser?.has_github_app_installation)"
    />

    <section class="settings-section">
      <div class="section-heading">
        <div class="section-icon">
          <NIcon><LockClosedOutline /></NIcon>
        </div>
        <div>
          <p class="section-kicker">账号安全</p>
          <h2 class="section-title">{{ hasPassword ? "修改登录密码" : "设置本地登录密码" }}</h2>
        </div>
      </div>

      <NForm label-placement="top" class="settings-form">
        <NFormItem v-if="hasPassword" label="当前密码">
          <NInput
            v-model:value="passwordForm.currentPassword"
            type="password"
            show-password-on="click"
            placeholder="输入当前登录密码"
          />
        </NFormItem>
        <NFormItem v-if="!hasPassword && !userEmail" label="登录邮箱（可选）">
          <NInput
            v-model:value="passwordForm.email"
            placeholder="可选，绑定后可用邮箱登录与找回密码"
            inputmode="email"
          />
        </NFormItem>
        <div class="password-grid">
          <NFormItem label="新密码">
            <NInput
              v-model:value="passwordForm.newPassword"
              type="password"
              show-password-on="click"
              placeholder="至少 8 个字符"
            />
          </NFormItem>
          <NFormItem label="确认新密码">
            <NInput
              v-model:value="passwordForm.confirmPassword"
              type="password"
              show-password-on="click"
              placeholder="再次输入新密码"
            />
          </NFormItem>
        </div>
        <div class="section-actions">
          <NButton type="primary" :loading="passwordSaving" @click="submitPassword">
            {{ hasPassword ? "更新密码" : "设置密码" }}
          </NButton>
        </div>
      </NForm>
    </section>

    <section v-if="hasPassword" class="settings-section">
      <div class="section-heading">
        <div class="section-icon">
          <NIcon><MailOutline /></NIcon>
        </div>
        <div>
          <p class="section-kicker">登录邮箱</p>
          <h2 class="section-title">{{ userEmail ? "更换登录邮箱" : "绑定登录邮箱" }}</h2>
        </div>
      </div>

      <NAlert
        v-if="emailVerificationRequired && !emailServiceEnabled"
        type="warning"
        :bordered="false"
        class="section-alert"
      >
        当前站点开启了邮箱验证但未启用邮件服务，暂无法发送换绑验证码。
      </NAlert>

      <NForm v-else label-placement="top" class="settings-form">
        <div class="password-grid">
          <NFormItem label="当前密码">
            <NInput
              v-model:value="emailForm.currentPassword"
              type="password"
              show-password-on="click"
              placeholder="输入当前密码验证身份"
            />
          </NFormItem>
          <NFormItem label="新邮箱地址">
            <NInput
              v-model:value="emailForm.newEmail"
              placeholder="new-email@example.com"
              inputmode="email"
            />
          </NFormItem>
        </div>

        <template v-if="emailVerificationRequired">
          <NFormItem label="新邮箱验证码">
            <div class="inline-code-row">
              <NInput v-model:value="emailForm.code" placeholder="输入 6 位验证码" maxlength="6" />
              <NButton
                :loading="emailSaving"
                :disabled="emailChangeCooldown > 0"
                @click="submitEmailChangeRequest"
              >
                {{ emailChangeCooldown > 0 ? `${emailChangeCooldown}s 后重发` : "发送验证码" }}
              </NButton>
            </div>
          </NFormItem>
          <div class="section-actions">
            <NButton
              type="primary"
              :loading="emailSaving"
              :disabled="!emailForm.changeId || !emailForm.code.trim()"
              @click="submitEmailChangeVerify"
            >
              验证并保存邮箱
            </NButton>
          </div>
        </template>
        <div v-else class="section-actions">
          <NButton type="primary" :loading="emailSaving" @click="submitEmailChangeRequest">
            保存新邮箱
          </NButton>
        </div>
      </NForm>
    </section>
  </div>
</template>

<style scoped>
.account-stack {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 18px;
  min-width: 0;
}

.settings-section {
  padding: 22px;
  border: 1px solid var(--border-color);
  border-radius: 8px;
  background: var(--card-color);
  box-shadow: var(--shadow-sm);
  min-width: 0;
}

.section-heading,
.github-summary,
.github-main,
.oauth-row,
.oauth-info,
.section-actions {
  display: flex;
  align-items: center;
}

.section-heading {
  gap: 12px;
  margin-bottom: 18px;
}

.section-icon {
  width: 34px;
  height: 34px;
  display: grid;
  place-items: center;
  color: #0e74e4;
  background: rgba(14, 116, 228, 0.12);
  border-radius: 8px;
}

.section-kicker,
.section-title,
.summary-label {
  margin: 0;
}

.section-kicker,
.summary-label,
.summary-meta,
.lockout-hint {
  color: var(--text-color-3);
  font-size: 12px;
}

.section-title {
  font-size: 18px;
  line-height: 1.3;
}

.section-alert {
  margin-bottom: 16px;
}

.github-summary,
.oauth-row {
  justify-content: space-between;
  gap: 14px;
  padding: 14px;
  border: 1px solid var(--border-color);
  border-radius: 8px;
  background: var(--body-color);
  min-width: 0;
}

.github-summary {
  margin-bottom: 18px;
}

.github-main,
.oauth-info {
  gap: 10px;
  min-width: 0;
  flex: 1;
}

.oauth-list {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 10px;
  min-width: 0;
}

.oauth-provider-icon {
  flex: none;
  font-size: 20px;
  color: var(--text-color-2);
}

.oauth-info > div {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.oauth-info strong,
.summary-meta {
  overflow-wrap: anywhere;
}

.lockout-hint {
  margin: 12px 0 0;
}

.profile-avatar {
  width: 44px;
  height: 44px;
  display: inline-grid;
  flex: none;
  min-width: 0;
  overflow: hidden;
  place-items: center;
  color: var(--text-color-3);
  background: var(--card-color);
  border: 1px solid var(--border-color);
  border-radius: 50%;
  font-size: 25px;
}

.profile-avatar__image {
  width: 100%;
  height: 100%;
  display: block;
  object-fit: cover;
}

.profile-avatar-wrap {
  display: grid;
  justify-items: center;
  gap: 6px;
  min-width: 0;
  flex: none;
}

.profile-avatar-actions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 4px;
}

.profile-avatar-input {
  display: none;
}

.github-copy {
  min-width: 0;
  display: grid;
  gap: 2px;
}

.github-copy strong {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  overflow-wrap: anywhere;
}

.settings-form {
  display: grid;
  gap: 4px;
}

.bio-editor {
  display: grid;
  gap: 8px;
  width: 100%;
}

.bio-editor__toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.bio-editor__hint {
  color: var(--text-color-3);
  font-size: 12px;
  line-height: 1.4;
}

.bio-editor__tabs {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.bio-preview-box {
  min-height: 84px;
  padding: 10px 12px;
  border: 1px solid var(--border-color);
  border-radius: 6px;
  background: var(--body-color);
}

.bio-preview-empty {
  margin: 0;
  color: var(--text-color-3);
  font-size: 13px;
}

.token-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(180px, 240px);
  gap: 14px;
}

.password-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}

.inline-code-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 8px;
  width: 100%;
}

.interval-input {
  width: 100%;
}

.section-actions {
  justify-content: flex-end;
}

@media (max-width: 720px) {
  .github-summary,
  .oauth-row {
    align-items: flex-start;
    flex-direction: column;
  }

  .token-row,
  .password-grid {
    grid-template-columns: 1fr;
  }

  .section-actions {
    justify-content: stretch;
  }

  .section-actions :deep(.n-button) {
    width: 100%;
  }
}

@media (max-width: 640px) {
  .settings-section {
    padding: 16px;
  }
}

@media (max-width: 480px) {
  .inline-code-row {
    grid-template-columns: 1fr;
  }
}
</style>
