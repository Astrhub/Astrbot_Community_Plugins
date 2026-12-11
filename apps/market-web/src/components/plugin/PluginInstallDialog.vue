<script setup lang="ts">
import { computed, nextTick, shallowRef, useTemplateRef } from "vue";
import { NAlert, NButton, NFormItem, NIcon, NInput, NModal, NSpace, useMessage } from "naive-ui";
import { DownloadOutline, OpenOutline } from "@vicons/ionicons5";
import type { Plugin } from "@/types";
import { buildAstrBotInstallLinks, normalizeWebUiBase } from "@/utils/astrbotInstall";

const props = defineProps<{
  plugin: Pick<Plugin, "author" | "name" | "repo">;
  registryUrl: string;
}>();
const clients = [
  { key: "webui", name: "WebUI", version: "v4.30.0" },
  { key: "desktop", name: "Desktop", version: "v4.30.0" },
  { key: "launcher", name: "Launcher", version: "v0.3.16" },
] as const;
type CopyTarget = (typeof clients)[number]["key"] | "repo";

const storageKey = "astrhub_webui_base_url_v1";
const message = useMessage();
const open = shallowRef(false);
const webUiAddress = shallowRef("");
const rememberedBase = shallowRef<string | null>(null);
const storageNotice = shallowRef("");
const manualCopyTarget = shallowRef<CopyTarget | null>(null);
const copyField = useTemplateRef<HTMLInputElement>("copyField");
const webUiBase = computed(() => normalizeWebUiBase(webUiAddress.value));
const links = computed(() =>
  buildAstrBotInstallLinks(props.plugin, props.registryUrl, webUiAddress.value),
);
const manualCopyUrl = computed(() => manualCopyTarget.value && urlFor(manualCopyTarget.value));

function openDialog() {
  storageNotice.value = "";
  manualCopyTarget.value = null;
  try {
    rememberedBase.value = normalizeWebUiBase(localStorage.getItem(storageKey) || "");
  } catch {
    rememberedBase.value = null;
    storageNotice.value = "浏览器无法读取已保存的地址，请手动输入。";
  }
  webUiAddress.value = rememberedBase.value || "";
  open.value = true;
}

function rememberAddress(base: string | null) {
  try {
    if (base) localStorage.setItem(storageKey, base);
    else localStorage.removeItem(storageKey);
    rememberedBase.value = base;
    if (base) webUiAddress.value = base;
    storageNotice.value = base ? "地址已保存在此浏览器。" : "已忘记此地址。";
  } catch {
    storageNotice.value = "浏览器无法更改已保存的地址，仍可手动输入并打开 WebUI。";
  }
}

function urlFor(target: CopyTarget) {
  return target === "repo" ? props.plugin.repo : links.value?.[target];
}

async function copyLink(target: CopyTarget) {
  const url = urlFor(target);
  if (!url) return;
  try {
    await navigator.clipboard.writeText(url);
    manualCopyTarget.value = null;
    message.success(target === "repo" ? "已复制仓库地址" : "已复制安装链接");
  } catch {
    manualCopyTarget.value = target;
    await nextTick();
    copyField.value?.focus();
    copyField.value?.select();
  }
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
    v-model:show="open"
    preset="card"
    title="安装到 AstrBot"
    role="dialog"
    aria-label="安装到 AstrBot"
    style="width: min(540px, 94vw)"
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
              />
            </NFormItem>
            <p v-if="webUiAddress && !webUiBase" class="install-hint" role="alert">
              请输入不含用户名和密码的完整 HTTP 或 HTTPS 地址。
            </p>
          </template>
          <NSpace align="center" :size="12">
            <a
              v-if="links[client.key]"
              class="install-link"
              :href="links[client.key] ?? undefined"
              rel="noreferrer"
            >
              打开 {{ client.name }} <NIcon aria-hidden="true"><OpenOutline /></NIcon>
            </a>
            <NButton v-else size="small" disabled>打开 {{ client.name }}</NButton>
            <NButton
              size="small"
              secondary
              :disabled="!links[client.key]"
              @click="copyLink(client.key)"
            >
              复制 {{ client.name }} 安装链接
            </NButton>
            <template v-if="client.key === 'webui'">
              <NButton
                v-if="rememberedBase && rememberedBase === webUiBase"
                size="small"
                text
                @click="rememberAddress(null)"
                >忘记地址</NButton
              >
              <NButton
                v-else
                size="small"
                text
                :disabled="!webUiBase"
                @click="rememberAddress(webUiBase)"
                >记住地址</NButton
              >
            </template>
          </NSpace>
          <p v-if="client.key === 'webui' && storageNotice" class="install-hint" role="status">
            {{ storageNotice }}
          </p>
        </section>
      </template>
      <NAlert v-else type="warning" :bordered="false">
        无法生成安装链接：需要有效的插件作者、插件名和 HTTPS 市场源。请手动安装。
      </NAlert>
      <div class="install-client">
        <h3 class="install-heading">手动安装</h3>
        <p v-if="plugin.repo" class="install-hint">
          <NButton text type="primary" @click="copyLink('repo')">复制仓库地址</NButton>，在 AstrBot
          的「插件管理」中选择「从链接安装」。
        </p>
        <p v-else class="install-hint">请在 AstrBot 的插件市场中查找此插件。</p>
        <NSpace :size="16">
          <a
            class="install-link"
            href="https://github.com/AstrBotDevs/AstrBot-desktop/releases/latest"
            >下载 Desktop</a
          >
          <a
            class="install-link"
            href="https://github.com/AstrBotDevs/astrbot-launcher/releases/latest"
            >下载 Launcher</a
          >
        </NSpace>
      </div>
      <label v-if="manualCopyUrl" class="install-client">
        浏览器无法写入剪贴板，请手动复制以下地址：
        <input ref="copyField" readonly :value="manualCopyUrl" />
      </label>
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
