<script setup lang="ts">
import { computed, shallowRef } from "vue";
import { NAlert, NButton, NFormItem, NIcon, NInput, NModal, NTag } from "naive-ui";
import {
  DesktopOutline,
  DownloadOutline,
  GlobeOutline,
  OpenOutline,
  RocketOutline,
} from "@vicons/ionicons5";
import type { Plugin } from "@/types";
import { buildAstrBotInstallLinks, normalizeWebUiBase } from "@/utils/astrbotInstall";

const props = defineProps<{
  plugin: Pick<Plugin, "author" | "name">;
  registryUrl: string;
}>();

const localClients = [
  {
    key: "desktop",
    name: "Desktop",
    version: "v4.30.0",
    description: "通过本地协议直接打开桌面端。",
    icon: DesktopOutline,
  },
  {
    key: "launcher",
    name: "Launcher",
    version: "v0.3.16",
    description: "所选实例的 Core/WebUI 需要 v4.30.0 或以上版本。",
    icon: RocketOutline,
  },
] as const;

const storageKey = "astrhub_webui_base_url_v1";
const open = shallowRef(false);
const webUiAddress = shallowRef("");
const storageUnavailable = shallowRef(false);
let rememberedBase: string | null = null;
const webUiBase = computed(() => normalizeWebUiBase(webUiAddress.value));
const webUiInvalid = computed(() => Boolean(webUiAddress.value && !webUiBase.value));
const links = computed(() =>
  buildAstrBotInstallLinks(props.plugin, props.registryUrl, webUiAddress.value),
);

function openDialog() {
  if (!storageUnavailable.value) {
    try {
      rememberedBase = normalizeWebUiBase(localStorage.getItem(storageKey) ?? "");
    } catch {
      storageUnavailable.value = true;
    }
  }
  webUiAddress.value = rememberedBase ?? "";
  open.value = true;
}

function saveWebUiBase() {
  const base = webUiBase.value;
  if (!base && webUiAddress.value !== "") return;
  webUiAddress.value = base ?? "";
  if (base === rememberedBase) return;

  rememberedBase = base;
  try {
    if (base) localStorage.setItem(storageKey, base);
    else localStorage.removeItem(storageKey);
    storageUnavailable.value = false;
  } catch {
    storageUnavailable.value = true;
  }
}

function clearWebUiBase() {
  webUiAddress.value = "";
  saveWebUiBase();
}

function closeDialog() {
  saveWebUiBase();
  open.value = false;
}
</script>

<template>
  <NButton type="primary" aria-haspopup="dialog" @click="openDialog">
    <template #icon
      ><NIcon><DownloadOutline /></NIcon
    ></template>
    安装到 AstrBot
  </NButton>
  <NModal
    :show="open"
    preset="card"
    title="安装到 AstrBot"
    :bordered="false"
    role="dialog"
    aria-label="安装到 AstrBot"
    class="install-modal"
    @update:show="closeDialog"
  >
    <div v-if="links" class="install-body">
      <p class="install-target">
        选择客户端，核对
        <code class="install-target__id">{{ links.marketPluginId }}</code>
        后确认安装。首次使用此市场源时，请先确认添加源。
      </p>

      <section aria-label="WebUI" class="install-card install-card--webui">
        <div class="install-card__title-row">
          <span class="install-card__icon" aria-hidden="true">
            <NIcon :size="16"><GlobeOutline /></NIcon>
          </span>
          <h3 class="install-card__heading">WebUI</h3>
          <NTag size="small" :bordered="false" class="install-version-tag">v4.30.0 起</NTag>
        </div>

        <NFormItem
          class="install-webui-field"
          label="WebUI 地址"
          label-for="install-webui-address"
          :show-feedback="false"
        >
          <div class="install-webui-row">
            <NInput
              v-model:value="webUiAddress"
              clearable
              placeholder="https://bot.example.com/astrbot"
              :status="webUiInvalid ? 'error' : undefined"
              :input-props="{
                id: 'install-webui-address',
                inputmode: 'url',
                autocomplete: 'off',
                spellcheck: false,
              }"
              @change="saveWebUiBase"
              @clear="clearWebUiBase"
            />
            <NButton
              v-if="links.webui"
              tag="a"
              type="primary"
              icon-placement="right"
              class="install-action-btn"
              :href="links.webui"
              rel="noreferrer"
              @click="saveWebUiBase"
            >
              打开 WebUI
              <template #icon
                ><NIcon aria-hidden="true"><OpenOutline /></NIcon
              ></template>
            </NButton>
            <NButton
              v-else
              type="primary"
              disabled
              icon-placement="right"
              class="install-action-btn"
            >
              打开 WebUI
              <template #icon
                ><NIcon aria-hidden="true"><OpenOutline /></NIcon
              ></template>
            </NButton>
          </div>
        </NFormItem>

        <p v-if="webUiInvalid" class="install-error" role="alert">
          请输入不含用户名和密码的完整 HTTP 或 HTTPS 地址。
        </p>
        <p v-if="storageUnavailable" class="install-status" role="status">
          浏览器无法记住地址，仍可打开 WebUI。
        </p>
      </section>

      <div class="install-local-list">
        <section
          v-for="client in localClients"
          :key="client.key"
          :aria-label="client.name"
          class="install-card install-card--row"
        >
          <div class="install-card__meta">
            <div class="install-card__title-row">
              <span class="install-card__icon" aria-hidden="true">
                <NIcon :size="16"><component :is="client.icon" /></NIcon>
              </span>
              <h3 class="install-card__heading">{{ client.name }}</h3>
              <NTag size="small" :bordered="false" class="install-version-tag">
                {{ client.version }} 起
              </NTag>
            </div>
            <p class="install-card__desc">{{ client.description }}</p>
          </div>

          <NButton
            tag="a"
            type="primary"
            secondary
            size="small"
            icon-placement="right"
            class="install-action-btn"
            :href="links[client.key]"
            rel="noreferrer"
          >
            打开 {{ client.name }}
            <template #icon
              ><NIcon aria-hidden="true"><OpenOutline /></NIcon
            ></template>
          </NButton>
        </section>
      </div>
    </div>

    <NAlert v-else type="warning" :bordered="false">
      无法生成安装链接：需要有效的插件作者、插件名和 HTTPS 市场源。请手动安装。
    </NAlert>
  </NModal>
</template>

<style scoped>
:global(.install-modal) {
  width: min(540px, calc(100vw - 32px));
  max-height: calc(100dvh - 32px);
  display: flex;
  flex-direction: column;
  border-radius: 8px;
}

:global(.install-modal > .n-card-header) {
  flex-shrink: 0;
}

:global(.install-modal > .n-card__content) {
  overflow-y: auto;
  min-height: 0;
}

.install-body {
  display: grid;
  gap: 12px;
}

.install-target {
  margin: 0;
  padding: 10px 12px;
  font-size: 13px;
  line-height: 1.55;
  color: var(--text-secondary);
  background: var(--bg-hover);
  border: 1px solid var(--border-base);
  border-radius: 8px;
  overflow-wrap: anywhere;
}

.install-target__id {
  display: inline-block;
  margin: 0 2px;
  padding: 1px 6px;
  font-family: var(--font-family-mono, monospace);
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-primary);
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 5px;
}

.install-card {
  padding: 14px;
  background: var(--bg-card);
  border: 1px solid var(--border-base);
  border-radius: 8px;
}

.install-card--webui {
  display: grid;
  gap: 10px;
}

.install-local-list {
  display: grid;
  gap: 10px;
}

.install-card--row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
}

.install-card__meta {
  min-width: 0;
  display: grid;
  gap: 4px;
}

.install-card__title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.install-card__icon {
  width: 26px;
  height: 26px;
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--primary-color);
  background: var(--primary-light);
  border-radius: 6px;
}

.install-card__heading {
  margin: 0;
  color: var(--text-primary);
  font-size: 14.5px;
  font-weight: 600;
  line-height: 1.3;
}

.install-version-tag {
  font-family: var(--font-family-mono, monospace);
}

.install-card__desc {
  margin: 0;
  color: var(--text-secondary);
  font-size: 12.5px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.install-webui-field :deep(.n-form-item-label) {
  font-size: 12.5px;
  font-weight: 500;
  color: var(--text-secondary);
  padding-bottom: 6px;
}

.install-webui-row {
  width: 100%;
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 8px;
  align-items: center;
}

.install-action-btn {
  flex-shrink: 0;
  text-decoration: none;
}

.install-error,
.install-status {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.install-error {
  color: var(--error-color);
}

.install-status {
  color: var(--text-tertiary);
}

@media (max-width: 480px) {
  .install-webui-row {
    grid-template-columns: minmax(0, 1fr);
  }

  .install-card--row {
    flex-direction: column;
    align-items: stretch;
  }

  .install-action-btn {
    width: 100%;
  }
}
</style>
