<script setup lang="ts">
import { computed, shallowRef } from "vue";
import { NAlert, NButton, NFormItem, NIcon, NInput, NModal, NSpace } from "naive-ui";
import { DownloadOutline, OpenOutline } from "@vicons/ionicons5";
import type { Plugin } from "@/types";
import { buildAstrBotInstallLinks, normalizeWebUiBase } from "@/utils/astrbotInstall";

const props = defineProps<{
  plugin: Pick<Plugin, "author" | "name">;
  registryUrl: string;
}>();
const clients = [
  { key: "webui", name: "WebUI", version: "v4.30.0" },
  { key: "desktop", name: "Desktop", version: "v4.30.0" },
  { key: "launcher", name: "Launcher", version: "v0.3.16" },
] as const;

const storageKey = "astrhub_webui_base_url_v1";
const open = shallowRef(false);
const webUiAddress = shallowRef("");
const storageUnavailable = shallowRef(false);
let rememberedBase: string | null = null;
const webUiBase = computed(() => normalizeWebUiBase(webUiAddress.value));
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
    role="dialog"
    aria-label="安装到 AstrBot"
    style="width: min(540px, 94vw)"
    @update:show="closeDialog"
  >
    <NSpace vertical :size="16">
      <template v-if="links">
        <p class="install-hint">
          选择客户端，核对
          <strong>{{ links.marketPluginId }}</strong>
          后确认安装。首次使用此市场源时，请先确认添加源。
        </p>
        <section
          v-for="client in clients"
          :key="client.key"
          :aria-label="client.name"
          class="install-client"
        >
          <h3 class="install-heading">{{ client.name }} <small>{{ client.version }} 起</small></h3>
          <p v-if="client.key === 'launcher'" class="install-hint">
            所选实例的 Core/WebUI 需要 v4.30.0 或以上版本。
          </p>
          <template v-if="client.key === 'webui'">
            <NFormItem label="WebUI 地址" label-for="install-webui-address" :show-feedback="false">
              <NInput
                v-model:value="webUiAddress"
                placeholder="https://bot.example.com/astrbot"
                :input-props="{
                  id: 'install-webui-address',
                  inputmode: 'url',
                  autocomplete: 'off',
                  spellcheck: false,
                }"
                @change="saveWebUiBase"
              />
            </NFormItem>
            <p v-if="webUiAddress && !webUiBase" class="install-hint" role="alert">
              请输入不含用户名和密码的完整 HTTP 或 HTTPS 地址。
            </p>
          </template>
          <div>
            <a
              v-if="links[client.key]"
              class="install-link"
              :href="links[client.key] ?? undefined"
              rel="noreferrer"
              @click="client.key === 'webui' && saveWebUiBase()"
            >
              打开 {{ client.name }} <NIcon aria-hidden="true"><OpenOutline /></NIcon>
            </a>
            <NButton v-else size="small" disabled>打开 {{ client.name }}</NButton>
          </div>
          <p v-if="client.key === 'webui' && storageUnavailable" class="install-hint" role="status">
            浏览器无法记住地址，仍可打开 WebUI。
          </p>
        </section>
      </template>
      <NAlert v-else type="warning" :bordered="false">
        无法生成安装链接：需要有效的插件作者、插件名和 HTTPS 市场源。请手动安装。
      </NAlert>
    </NSpace>
  </NModal>
</template>

<style scoped>
.install-client {
  display: grid;
  gap: 8px;
  border-top: 1px solid var(--border-base);
  padding-top: 12px;
}
.install-heading,
.install-hint {
  margin: 0;
}
.install-heading {
  font-size: 16px;
}
.install-heading small,
.install-hint {
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}
.install-heading small {
  font-weight: normal;
}
.install-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--primary-color);
}
.install-link:focus-visible {
  outline: 2px solid currentColor;
  outline-offset: 2px;
}
</style>
