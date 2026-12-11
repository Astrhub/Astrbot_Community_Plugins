<script setup lang="ts">
import { computed, reactive, shallowRef } from "vue";
import {
  NAlert,
  NAvatar,
  NButton,
  NEmpty,
  NForm,
  NFormItem,
  NIcon,
  NInput,
  NModal,
  NRadio,
  NRadioGroup,
  NSelect,
  NSpin,
  NTag,
  useMessage,
} from "naive-ui";
import { PeopleOutline, PersonAddOutline, TimeOutline } from "@vicons/ionicons5";
import type {
  Plugin,
  PluginGrantScope,
  PluginGrantStatus,
  PluginManagementGrant,
  PluginManagementGrantsResponse,
} from "@/types";

export interface InviteGrantPayload {
  grantee_username: string;
  scope: PluginGrantScope;
  plugin_ids: string[];
  note?: string;
  onCompleted?: () => void;
}

export interface UpdateGrantPayload {
  grantId: string;
  scope: PluginGrantScope;
  plugin_ids: string[];
  onCompleted?: () => void;
}

const props = withDefaults(
  defineProps<{
    grants?: PluginManagementGrantsResponse;
    ownedPlugins?: Plugin[];
    loading?: boolean;
    inviting?: boolean;
    busyIds?: Record<string, string>;
    isDeveloper?: boolean;
  }>(),
  {
    grants: () => ({ outgoing: [], incoming: [] }),
    ownedPlugins: () => [],
    loading: false,
    inviting: false,
    busyIds: () => ({}),
    isDeveloper: false,
  },
);

const emit = defineEmits<{
  refresh: [];
  invite: [payload: InviteGrantPayload];
  update: [payload: UpdateGrantPayload];
  revoke: [grant: PluginManagementGrant];
  accept: [grant: PluginManagementGrant];
  decline: [grant: PluginManagementGrant];
  leave: [grant: PluginManagementGrant];
}>();

const message = useMessage();

const scopeOptions = [
  { label: "指定插件", value: "selected" as PluginGrantScope },
  { label: "全部插件（含未来新增）", value: "all_future" as PluginGrantScope },
];

const statusMeta: Record<
  PluginGrantStatus,
  { label: string; type: "warning" | "success" | "default" | "error" | "info" }
> = {
  pending: { label: "待接受", type: "warning" },
  active: { label: "生效中", type: "success" },
  declined: { label: "已拒绝", type: "default" },
  revoked: { label: "已撤销", type: "error" },
  left: { label: "已退出", type: "default" },
  expired: { label: "已过期", type: "default" },
};

const inviteForm = reactive({
  grantee_username: "",
  scope: "selected" as PluginGrantScope,
  plugin_ids: [] as string[],
  note: "",
});

const editingGrant = shallowRef<PluginManagementGrant | null>(null);
const editScope = shallowRef<PluginGrantScope>("selected");
const editPluginIds = shallowRef<string[]>([]);

const incomingGrants = computed(() => props.grants.incoming || []);
const outgoingGrants = computed(() => props.grants.outgoing || []);
const pendingIncoming = computed(() =>
  incomingGrants.value.filter((grant) => grant.status === "pending"),
);
const ownedPluginOptions = computed(() =>
  props.ownedPlugins.map((plugin) => ({
    label: `${plugin.display_name || plugin.name}（${plugin.name}）`,
    value: String(plugin.id),
  })),
);
const isBusy = computed(
  () => props.inviting || Object.keys(props.busyIds).some((key) => Boolean(props.busyIds[key])),
);

function statusLabel(status: PluginGrantStatus): string {
  return statusMeta[status]?.label || status;
}

function statusType(status: PluginGrantStatus) {
  return statusMeta[status]?.type || "default";
}

function scopeLabel(scope: PluginGrantScope): string {
  return scope === "all_future" ? "全部插件（含未来新增）" : "指定插件";
}

function formatTime(value?: string | null): string {
  if (!value) return "";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? value : parsed.toLocaleString("zh-CN", { hour12: false });
}

function isGrantBusy(grantId: string): boolean {
  return Boolean(props.busyIds[grantId]);
}

function submitInvite(): void {
  const username = inviteForm.grantee_username.trim();
  if (!username) {
    message.warning("请输入协作者用户名");
    return;
  }
  if (inviteForm.scope === "selected" && inviteForm.plugin_ids.length === 0) {
    message.warning("请选择至少一个要授权的插件，或切换为全部插件授权");
    return;
  }
  emit("invite", {
    grantee_username: username,
    scope: inviteForm.scope,
    plugin_ids: inviteForm.scope === "selected" ? [...inviteForm.plugin_ids] : [],
    note: inviteForm.note.trim(),
    onCompleted: () => {
      inviteForm.grantee_username = "";
      inviteForm.plugin_ids = [];
      inviteForm.note = "";
    },
  });
}

function openEditModal(grant: PluginManagementGrant): void {
  editingGrant.value = grant;
  editScope.value = grant.scope;
  editPluginIds.value = [...grant.plugin_ids];
}

function closeEditModal(): void {
  if (editingGrant.value && isGrantBusy(editingGrant.value.id)) return;
  editingGrant.value = null;
}

function submitEdit(): void {
  const target = editingGrant.value;
  if (!target || isGrantBusy(target.id)) return;
  if (editScope.value === "selected" && editPluginIds.value.length === 0) {
    message.warning("指定插件授权至少需要保留一个插件，如需移除全部权限请直接撤销授权");
    return;
  }
  emit("update", {
    grantId: target.id,
    scope: editScope.value,
    plugin_ids: editScope.value === "selected" ? [...editPluginIds.value] : [],
    onCompleted: () => {
      editingGrant.value = null;
    },
  });
}
</script>

<template>
  <section class="settings-section collaboration-section" aria-label="插件协同管理">
    <div class="section-heading">
      <div class="section-icon">
        <NIcon><PeopleOutline /></NIcon>
      </div>
      <div class="section-heading-copy">
        <p class="section-kicker">多人协作与代管授权</p>
        <h2 class="section-title">协同管理</h2>
      </div>
      <NButton size="small" quaternary :loading="loading" @click="emit('refresh')"> 刷新 </NButton>
    </div>
    <p class="section-description">
      主号可邀请其他用户协助管理指定插件或全部插件。协作者可编辑展示信息、上下架、开关
      CDN、上传版本与回复审查评论，但不能修改仓库地址、开启白名单直发或管理其他协作者。
    </p>

    <NAlert
      v-if="pendingIncoming.length"
      type="warning"
      :bordered="false"
      class="section-alert pending-invite-alert"
    >
      你有 {{ pendingIncoming.length }} 条待处理的协作邀请。邀请 7
      天内有效，接受前不会获得任何插件管理权限。
    </NAlert>
    <NAlert v-if="!isDeveloper" type="info" :bordered="false" class="section-alert">
      当前账号尚未绑定 Git 账号。接受协作邀请后，即可在这里或作者主页管理主号授权给你的插件。
    </NAlert>

    <NSpin :show="loading">
      <div class="collaboration-groups">
        <section class="grant-group" aria-label="收到的协作邀请与授权">
          <h3 class="group-title">收到的协作邀请与授权（{{ incomingGrants.length }}）</h3>
          <div v-if="incomingGrants.length" class="grant-list">
            <article
              v-for="grant in incomingGrants"
              :key="grant.id"
              class="grant-card"
              :data-grant-id="grant.id"
              :data-status="grant.status"
            >
              <div class="grant-head">
                <div class="grant-identity">
                  <NAvatar
                    v-if="grant.owner_avatar_url"
                    :src="grant.owner_avatar_url"
                    :size="36"
                    round
                    alt=""
                  />
                  <div class="grant-title">
                    <strong>{{ grant.owner_display_name || grant.owner_username }}</strong>
                    <span class="grant-handle">@{{ grant.owner_username }}</span>
                  </div>
                </div>
                <div class="grant-tags">
                  <NTag size="small" :bordered="false">{{ scopeLabel(grant.scope) }}</NTag>
                  <NTag size="small" round :type="statusType(grant.status)">
                    {{ statusLabel(grant.status) }}
                  </NTag>
                </div>
              </div>

              <div v-if="grant.scope === 'selected'" class="grant-plugins">
                <NTag v-for="plugin in grant.plugins" :key="plugin.id" size="tiny" :bordered="true">
                  {{ plugin.display_name || plugin.name }}
                </NTag>
                <span v-if="!grant.plugins.length" class="grant-meta">未选择插件</span>
              </div>
              <p v-if="grant.note" class="grant-note">邀请备注：{{ grant.note }}</p>
              <div class="grant-meta">
                <span v-if="grant.status === 'pending'">
                  <NIcon><TimeOutline /></NIcon>
                  {{ formatTime(grant.expires_at) }} 过期
                </span>
                <span v-else>更新于 {{ formatTime(grant.updated_at) }}</span>
              </div>

              <div
                v-if="grant.status === 'pending' || grant.status === 'active'"
                class="grant-actions"
              >
                <template v-if="grant.status === 'pending'">
                  <NButton
                    type="primary"
                    size="small"
                    :loading="busyIds[grant.id] === 'accept'"
                    :disabled="isBusy && busyIds[grant.id] !== 'accept'"
                    @click="emit('accept', grant)"
                  >
                    接受邀请
                  </NButton>
                  <NButton
                    size="small"
                    secondary
                    :loading="busyIds[grant.id] === 'decline'"
                    :disabled="isBusy && busyIds[grant.id] !== 'decline'"
                    @click="emit('decline', grant)"
                  >
                    拒绝
                  </NButton>
                </template>
                <template v-else>
                  <router-link
                    v-if="grant.scope === 'all_future'"
                    to="/submit"
                    class="grant-submit-link"
                  >
                    代主号提交插件
                  </router-link>
                  <NButton
                    size="small"
                    secondary
                    type="warning"
                    :loading="busyIds[grant.id] === 'leave'"
                    :disabled="isBusy && busyIds[grant.id] !== 'leave'"
                    @click="emit('leave', grant)"
                  >
                    退出协作
                  </NButton>
                </template>
              </div>
            </article>
          </div>
          <NEmpty v-else-if="!loading" size="small" description="还没有收到协作邀请" />
        </section>

        <section class="grant-group" aria-label="我发起的协作授权">
          <h3 class="group-title">我发起的协作授权（{{ outgoingGrants.length }}）</h3>

          <NForm class="invite-form" label-placement="top" @submit.prevent="submitInvite">
            <div class="invite-grid">
              <NFormItem label="协作者用户名" required>
                <NInput
                  v-model:value="inviteForm.grantee_username"
                  placeholder="输入对方用户名 / GitHub 登录名"
                  maxlength="100"
                  :disabled="inviting"
                  data-testid="invite-username"
                />
              </NFormItem>
              <NFormItem label="授权范围" required>
                <NRadioGroup v-model:value="inviteForm.scope" :disabled="inviting">
                  <NRadio v-for="option in scopeOptions" :key="option.value" :value="option.value">
                    {{ option.label }}
                  </NRadio>
                </NRadioGroup>
              </NFormItem>
            </div>
            <NFormItem v-if="inviteForm.scope === 'selected'" label="选择要授权的插件" required>
              <div class="plugin-select-field">
                <NSelect
                  v-model:value="inviteForm.plugin_ids"
                  multiple
                  filterable
                  :options="ownedPluginOptions"
                  :disabled="inviting || !ownedPluginOptions.length"
                  placeholder="选择你名下的插件（可多选）"
                  data-testid="invite-plugins"
                />
                <p v-if="!ownedPluginOptions.length" class="field-hint">
                  你名下还没有可授权的插件，可先切换为「全部插件（含未来新增）」，或先提交插件。
                </p>
              </div>
            </NFormItem>
            <NFormItem label="邀请备注（可选）">
              <NInput
                v-model:value="inviteForm.note"
                type="textarea"
                :autosize="{ minRows: 2, maxRows: 4 }"
                maxlength="300"
                show-count
                placeholder="说明希望对方协助处理的事项，最多 300 字"
                :disabled="inviting"
              />
            </NFormItem>
            <div class="invite-actions">
              <NButton type="primary" size="small" :loading="inviting" @click="submitInvite">
                <template #icon>
                  <NIcon><PersonAddOutline /></NIcon>
                </template>
                发送协作邀请
              </NButton>
            </div>
          </NForm>

          <div v-if="outgoingGrants.length" class="grant-list">
            <article
              v-for="grant in outgoingGrants"
              :key="grant.id"
              class="grant-card"
              :data-grant-id="grant.id"
              :data-status="grant.status"
            >
              <div class="grant-head">
                <div class="grant-identity">
                  <NAvatar
                    v-if="grant.grantee_avatar_url"
                    :src="grant.grantee_avatar_url"
                    :size="36"
                    round
                    alt=""
                  />
                  <div class="grant-title">
                    <strong>{{ grant.grantee_display_name || grant.grantee_username }}</strong>
                    <span class="grant-handle">@{{ grant.grantee_username }}</span>
                  </div>
                </div>
                <div class="grant-tags">
                  <NTag size="small" :bordered="false">{{ scopeLabel(grant.scope) }}</NTag>
                  <NTag size="small" round :type="statusType(grant.status)">
                    {{ statusLabel(grant.status) }}
                  </NTag>
                </div>
              </div>

              <div v-if="grant.scope === 'selected'" class="grant-plugins">
                <NTag v-for="plugin in grant.plugins" :key="plugin.id" size="tiny" :bordered="true">
                  {{ plugin.display_name || plugin.name }}
                </NTag>
              </div>
              <p v-if="grant.note" class="grant-note">邀请备注：{{ grant.note }}</p>
              <div class="grant-meta">
                <span>更新于 {{ formatTime(grant.updated_at) }}</span>
              </div>

              <div
                v-if="grant.status === 'pending' || grant.status === 'active'"
                class="grant-actions"
              >
                <NButton size="small" secondary :disabled="isBusy" @click="openEditModal(grant)">
                  编辑范围
                </NButton>
                <NButton
                  size="small"
                  secondary
                  type="error"
                  :loading="busyIds[grant.id] === 'revoke'"
                  :disabled="isBusy && busyIds[grant.id] !== 'revoke'"
                  @click="emit('revoke', grant)"
                >
                  撤销授权
                </NButton>
              </div>
            </article>
          </div>
          <NEmpty v-else-if="!loading" size="small" description="还没有发起过协作邀请" />
        </section>
      </div>
    </NSpin>

    <NModal
      :show="Boolean(editingGrant)"
      preset="card"
      title="编辑协作授权范围"
      :bordered="false"
      :mask-closable="false"
      style="width: min(520px, calc(100vw - 32px))"
      @update:show="(show: boolean) => !show && closeEditModal()"
    >
      <div v-if="editingGrant" class="edit-scope-body">
        <NAlert type="info" :bordered="false">
          修改生效中的授权会直接生效并通知协作者，无需对方重新接受。
        </NAlert>
        <NForm label-placement="top">
          <NFormItem label="授权范围">
            <NRadioGroup v-model:value="editScope" :disabled="isGrantBusy(editingGrant.id)">
              <NRadio v-for="option in scopeOptions" :key="option.value" :value="option.value">
                {{ option.label }}
              </NRadio>
            </NRadioGroup>
          </NFormItem>
          <NFormItem v-if="editScope === 'selected'" label="授权插件">
            <NSelect
              v-model:value="editPluginIds"
              multiple
              filterable
              :options="ownedPluginOptions"
              :disabled="isGrantBusy(editingGrant.id)"
              placeholder="至少保留一个插件"
              data-testid="edit-plugins"
            />
          </NFormItem>
        </NForm>
      </div>
      <template #footer>
        <div class="modal-footer">
          <NButton
            tertiary
            size="small"
            :disabled="editingGrant ? isGrantBusy(editingGrant.id) : false"
            @click="closeEditModal"
          >
            取消
          </NButton>
          <NButton
            type="primary"
            size="small"
            :loading="editingGrant ? busyIds[editingGrant.id] === 'update' : false"
            @click="submitEdit"
          >
            保存范围
          </NButton>
        </div>
      </template>
    </NModal>
  </section>
</template>

<style scoped>
.settings-section {
  min-width: 0;
  padding: 22px;
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: var(--bg-card);
  box-shadow: var(--shadow-sm);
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
  color: var(--primary-color);
  background: var(--primary-light);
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
.grant-handle,
.grant-meta,
.field-hint {
  color: var(--text-tertiary);
  font-size: 12px;
}

.section-title {
  color: var(--text-primary);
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

.collaboration-groups {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 22px;
}

.grant-group {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 12px;
  min-width: 0;
}

.group-title {
  margin: 0;
  color: var(--text-primary);
  font-size: 14px;
  font-weight: 700;
}

.invite-form {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 4px;
  padding: 14px;
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: var(--bg-hover);
}

.invite-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}

.invite-actions {
  display: flex;
  justify-content: flex-end;
}

.plugin-select-field {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.field-hint {
  margin: 0;
  line-height: 1.5;
}

.grant-list {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 10px;
}

.grant-card {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 10px;
  min-width: 0;
  padding: 14px;
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: var(--bg-base);
}

.grant-card[data-status="pending"] {
  border-color: color-mix(in srgb, var(--accent-amber) 45%, var(--border-base));
}

.grant-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  min-width: 0;
}

.grant-identity {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.grant-title {
  display: grid;
  gap: 2px;
  min-width: 0;
}

.grant-title strong {
  overflow-wrap: anywhere;
  color: var(--text-primary);
}

.grant-handle {
  overflow-wrap: anywhere;
}

.grant-tags,
.grant-plugins,
.grant-actions,
.grant-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.grant-note {
  margin: 0;
  color: var(--text-secondary);
  font-size: 12.5px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.grant-meta {
  gap: 12px;
}

.grant-meta span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.grant-actions {
  justify-content: flex-end;
  gap: 8px;
}

.grant-submit-link {
  display: inline-flex;
  align-items: center;
  min-height: 28px;
  padding: 0 11px;
  color: var(--primary-color);
  font-size: 12px;
  font-weight: 500;
  text-decoration: none;
  border: 1px solid color-mix(in srgb, var(--primary-color) 35%, transparent);
  border-radius: 4px;
}

.grant-submit-link:hover,
.grant-submit-link:focus-visible {
  background: var(--primary-light);
  outline: 0;
}

.edit-scope-body {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 14px;
}

.modal-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

@media (max-width: 720px) {
  .invite-grid {
    grid-template-columns: minmax(0, 1fr);
    gap: 0;
  }
}

@media (max-width: 640px) {
  .settings-section {
    padding: 16px;
  }
}
</style>
