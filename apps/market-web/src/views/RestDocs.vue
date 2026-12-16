<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from "vue";
import {
  NAlert,
  NButton,
  NEmpty,
  NIcon,
  NInput,
  NSelect,
  NSkeleton,
  NSpin,
  NTag,
  NTooltip,
  useMessage,
} from "naive-ui";
import {
  ArrowBackOutline,
  CodeSlashOutline,
  CopyOutline,
  DocumentTextOutline,
  OpenOutline,
  RefreshOutline,
  SearchOutline,
} from "@vicons/ionicons5";
import { storeToRefs } from "pinia";
import { Playground } from "vue-api-playground";
import "vue-api-playground/styles";
import ThemeModeButton from "../components/ThemeModeButton.vue";
import { usePluginStore } from "../stores/plugins";
import { useSiteStore } from "../stores/site";
import { useSeo, useSeoContext } from "../composables/useSeo";

const { brandName } = useSeoContext();
useSeo({
  title: "REST API 文档",
  description: computed(() => `${brandName.value} REST API 文档与在线调试。`),
  path: "/docs/rest",
});

const METHODS = ["get", "post", "put", "patch", "delete"];
const METHOD_LABELS = {
  get: "GET",
  post: "POST",
  put: "PUT",
  patch: "PATCH",
  delete: "DELETE",
};
const METHOD_TAG_TYPES = {
  get: "info",
  post: "success",
  put: "warning",
  patch: "warning",
  delete: "error",
};

const message = useMessage();
const store = usePluginStore();
const siteStore = useSiteStore();
const { siteConfig } = storeToRefs(siteStore);
const siteIconUrl = computed(() => {
  const configuredUrl = String(siteConfig.value.icon_url || "").trim();
  return !configuredUrl || configuredUrl === "/logo.webp" ? "/logo.webp?v=20261212" : configuredUrl;
});

const API_KEY_STORAGE_KEY = "astrbot_docs_apikey";
const ENDPOINT_ALERT_STORAGE_KEY = "astrbot_docs_endpoint_alert_collapsed";
const DANGEROUS_METHODS = new Set(["post", "put", "patch", "delete"]);
const endpointAlertText = computed(() => {
  const base = String(store.apiBaseUrl || "")
    .trim()
    .replace(/\/$/, "");
  const openapi = base ? `${base}/openapi.json` : "/openapi.json";
  const llms = base ? `${base}/llms.txt` : "/llms.txt";
  const keys = base ? `${base}/v1/me/api-keys` : "/v1/me/api-keys";
  return [
    "AstrBot Community Plugins REST API",
    `Base URL: ${base || "<same-origin>"}`,
    `OpenAPI spec: ${openapi}`,
    `LLM-friendly index: ${llms}`,
    "",
    "Authentication:",
    "  Session cookie (GitHub OAuth / internal login) — sent automatically by the browser.",
    "  Bearer API key — generate at GET " + keys + ", then send as Authorization: Bearer <key>.",
    "",
    "Conventions:",
    "  JSON in / JSON out unless stated otherwise.",
    '  Error responses use {"error": "<message>"} with HTTP 4xx/5xx.',
    "  Pagination uses page (1-based) and page_size query params unless documented otherwise.",
    "",
    "Ready-to-curl example (replace <key>):",
    `  curl -H "Authorization: Bearer <key>" ${base}/v1/plugins?page=1&page_size=20`,
    "",
    "OpenAPI JSON is the source of truth — fetch it once and let your tooling derive the rest.",
  ].join("\n");
});

const apiKey = ref(
  typeof sessionStorage !== "undefined" ? sessionStorage.getItem(API_KEY_STORAGE_KEY) || "" : "",
);
const endpointAlertVisible = shallowRef(
  typeof localStorage === "undefined" ||
    localStorage.getItem(ENDPOINT_ALERT_STORAGE_KEY) !== "collapsed",
);

const authConfig = computed(() => ({
  type: apiKey.value ? "bearer" : "none",
  token: apiKey.value || undefined,
}));

watch(apiKey, (value) => {
  if (typeof sessionStorage === "undefined") return;
  if (value) sessionStorage.setItem(API_KEY_STORAGE_KEY, value);
  else sessionStorage.removeItem(API_KEY_STORAGE_KEY);
});

function collapseEndpointAlert(): void {
  endpointAlertVisible.value = false;
  if (typeof localStorage !== "undefined") {
    localStorage.setItem(ENDPOINT_ALERT_STORAGE_KEY, "collapsed");
  }
}

function expandEndpointAlert(): void {
  endpointAlertVisible.value = true;
  if (typeof localStorage !== "undefined") {
    localStorage.removeItem(ENDPOINT_ALERT_STORAGE_KEY);
  }
}

const spec = shallowRef(null);
const loading = shallowRef(true);
const errorMessage = shallowRef("");
const searchText = shallowRef("");
const selectedMethod = shallowRef("all");
const selectedTag = shallowRef("all");
const selectedKey = shallowRef("");

const openapiUrl = computed(() => `${store.apiBaseUrl || ""}/openapi.json`);
const llmsTxtUrl = computed(() => `${store.apiBaseUrl || ""}/llms.txt`);
const playgroundServers = computed(() => {
  const base = String(store.apiBaseUrl || "")
    .trim()
    .replace(/\/$/, "");
  return base ? [base] : [];
});
const apiTitle = computed(() => spec.value?.info?.title || "AstrBot Community Plugins API");
const apiVersion = computed(() => spec.value?.info?.version || "0.1.0");
const openapiVersion = computed(() => spec.value?.openapi || "3.x");
const operations = computed(() => {
  const paths = spec.value?.paths || {};
  return Object.entries(paths).flatMap(([path, pathItem]) =>
    METHODS.filter((method) => pathItem?.[method]).map((method) =>
      normalizeOperation(path, method, pathItem[method]),
    ),
  );
});
const tags = computed(() => {
  const values = operations.value.map((operation) => operation.tag);
  return Array.from(new Set(values)).sort((a, b) => a.localeCompare(b));
});
const methodOptions = computed(() => [
  { label: "全部方法", value: "all" },
  ...METHODS.filter((method) =>
    operations.value.some((operation) => operation.method === method),
  ).map((method) => ({ label: METHOD_LABELS[method], value: method })),
]);
const tagOptions = computed(() => [
  { label: "全部标签", value: "all" },
  ...tags.value.map((tag) => ({ label: tag, value: tag })),
]);
const visibleOperations = computed(() => {
  const keyword = searchText.value.trim().toLowerCase();
  return operations.value.filter((operation) => {
    if (selectedMethod.value !== "all" && operation.method !== selectedMethod.value) return false;
    if (selectedTag.value !== "all" && operation.tag !== selectedTag.value) return false;
    if (!keyword) return true;
    return operation.search.includes(keyword);
  });
});
const selectedOperation = computed(
  () =>
    visibleOperations.value.find((operation) => operation.key === selectedKey.value) ||
    visibleOperations.value[0] ||
    null,
);
const hasFilters = computed(
  () =>
    Boolean(searchText.value.trim()) ||
    selectedMethod.value !== "all" ||
    selectedTag.value !== "all",
);
const visibleGroups = computed(() => {
  const groups = new Map();
  for (const operation of visibleOperations.value) {
    const list = groups.get(operation.tag) || [];
    list.push(operation);
    groups.set(operation.tag, list);
  }
  return Array.from(groups.entries())
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([tag, items]) => ({ tag, items }));
});

const playgroundPayload = computed(() => {
  const op = selectedOperation.value;
  if (!op) {
    return { url: "", method: "get", data: [] };
  }
  const data = op.parameters.map((parameter) => ({
    name: parameter.name,
    value: parameter.example ?? parameter.schema?.example ?? parameter.schema?.default ?? "",
    type: parameter.in === "path" ? "path" : "query",
    description: cleanDescription(parameter.description || ""),
  }));
  return { url: op.path, method: op.method, data };
});

function handleBeforeSend({ url, init }) {
  const op = selectedOperation.value;
  if (op && DANGEROUS_METHODS.has(op.method)) {
    const ok = window.confirm(
      `即将发起 ${METHOD_LABELS[op.method]} 请求到 ${url}\n\n确定要继续吗？`,
    );
    if (!ok) {
      throw new Error("用户已取消请求");
    }
  }
  if (init) {
    init.credentials = "include";
  }
}

function clearApiKey() {
  apiKey.value = "";
}

watch(
  visibleOperations,
  (items) => {
    if (!items.length) {
      selectedKey.value = "";
      return;
    }
    if (!items.some((operation) => operation.key === selectedKey.value)) {
      selectedKey.value = items[0].key;
    }
  },
  { immediate: true },
);

onMounted(loadSpec);

function normalizeOperation(path, method, operation) {
  const tag = operation.tags?.[0] || "Default";
  const summary = operation.summary || operation.operationId || path;
  const description = cleanDescription(operation.description || "");
  const parameters = Array.isArray(operation.parameters) ? operation.parameters : [];
  const requestContent = Object.keys(operation.requestBody?.content || {});
  const responses = operation.responses || {};
  const responseCodes = Object.keys(responses);
  const key = `${METHOD_LABELS[method]} ${path}`;
  const search = [
    key,
    tag,
    summary,
    description,
    operation.operationId,
    ...parameters.map((parameter) => parameter.name),
    ...responseCodes,
  ]
    .join(" ")
    .toLowerCase();

  return {
    key,
    path,
    method,
    tag,
    summary,
    description,
    operationId: operation.operationId || "",
    parameters,
    requestContent,
    responses,
    responseCodes,
    security: operation.security || [],
    deprecated: Boolean(operation.deprecated),
    search,
  };
}

function cleanDescription(value) {
  return String(value || "")
    .replace(/<[^>]+>/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

function methodType(method) {
  return METHOD_TAG_TYPES[method] || "default";
}

function selectOperation(operation) {
  selectedKey.value = operation.key;
}

function resetFilters() {
  searchText.value = "";
  selectedMethod.value = "all";
  selectedTag.value = "all";
}

async function loadSpec() {
  loading.value = true;
  errorMessage.value = "";
  try {
    const response = await fetch(openapiUrl.value, {
      cache: "no-store",
      credentials: "include",
    });
    if (!response.ok) {
      throw new Error(`OpenAPI 加载失败：HTTP ${response.status}`);
    }
    spec.value = await response.json();
  } catch (error) {
    errorMessage.value = error.message || "OpenAPI 加载失败";
  } finally {
    loading.value = false;
  }
}

async function copyPath(operation) {
  try {
    await navigator.clipboard.writeText(`${METHOD_LABELS[operation.method]} ${operation.path}`);
    message.success("已复制端点");
  } catch {
    message.warning("复制失败");
  }
}

async function copyEndpointGuide() {
  try {
    await navigator.clipboard.writeText(endpointAlertText.value);
    message.success("已复制接入说明");
  } catch {
    message.warning("复制失败");
  }
}
</script>

<template>
  <main class="docs-page">
    <header class="docs-topbar">
      <div class="docs-nav-left">
        <n-button tag="a" href="/" quaternary circle aria-label="返回首页">
          <template #icon>
            <n-icon><arrow-back-outline /></n-icon>
          </template>
        </n-button>
        <div class="docs-brand">
          <img :src="siteIconUrl" :alt="siteConfig.name" class="docs-logo" />
          <div class="docs-brand-copy">
            <h1>REST API 文档</h1>
            <span
              >{{ apiTitle }} · v{{ apiVersion }} · OpenAPI {{ openapiVersion }} ·
              {{ operations.length }} 个端点</span
            >
          </div>
        </div>
      </div>
      <div class="docs-actions">
        <n-button tag="a" href="/openapi.json" target="_blank" secondary>
          <template #icon>
            <n-icon><open-outline /></n-icon>
          </template>
          OpenAPI
        </n-button>
        <theme-mode-button circle />
      </div>
    </header>

    <section
      class="endpoint-alert"
      :class="{ 'endpoint-alert--collapsed': !endpointAlertVisible }"
      aria-label="机器可读入口"
    >
      <n-alert
        v-if="endpointAlertVisible"
        type="info"
        :bordered="false"
        closable
        @close="collapseEndpointAlert"
      >
        <template #header>
          <strong>机器可读入口</strong>
        </template>
        <div class="endpoint-alert-body">
          <p class="endpoint-alert-copy">
            把下面两个地址交给 LLM 或外部工具即可自助接入，无需登录本页面。
          </p>
          <ul class="endpoint-alert-links">
            <li>
              <n-icon><code-slash-outline /></n-icon>
              <a :href="openapiUrl" target="_blank" rel="noopener noreferrer">
                {{ openapiUrl }}
              </a>
            </li>
            <li>
              <n-icon><document-text-outline /></n-icon>
              <a :href="llmsTxtUrl" target="_blank" rel="noopener noreferrer">
                {{ llmsTxtUrl }}
              </a>
            </li>
          </ul>
          <n-button
            size="small"
            secondary
            class="endpoint-alert-copy-btn"
            @click="copyEndpointGuide"
          >
            <template #icon>
              <n-icon><copy-outline /></n-icon>
            </template>
            复制接入说明
          </n-button>
        </div>
      </n-alert>
      <n-tooltip v-else trigger="hover">
        <template #trigger>
          <n-button
            circle
            secondary
            class="endpoint-alert-restore"
            aria-label="展开机器可读入口"
            @click="expandEndpointAlert"
          >
            <template #icon>
              <n-icon><code-slash-outline /></n-icon>
            </template>
          </n-button>
        </template>
        展开机器可读入口
      </n-tooltip>
    </section>

    <section class="docs-toolbar" aria-label="文档筛选">
      <n-input
        v-model:value="searchText"
        clearable
        class="docs-search"
        placeholder="搜索路径、标签、摘要、参数"
      >
        <template #prefix>
          <n-icon><search-outline /></n-icon>
        </template>
      </n-input>
      <n-select
        v-model:value="selectedMethod"
        :options="methodOptions"
        class="docs-select"
        aria-label="按 HTTP 方法筛选"
      />
      <n-select
        v-model:value="selectedTag"
        :options="tagOptions"
        class="docs-select"
        aria-label="按标签筛选"
      />
      <n-button secondary :loading="loading" @click="loadSpec">
        <template #icon>
          <n-icon><refresh-outline /></n-icon>
        </template>
        刷新
      </n-button>
    </section>

    <n-alert v-if="errorMessage" type="error" :bordered="false" class="docs-alert" closable>
      {{ errorMessage }}
    </n-alert>

    <n-spin :show="loading">
      <section class="docs-content">
        <aside class="endpoint-panel" aria-label="端点列表">
          <div class="panel-title">
            <span>{{ visibleOperations.length }} 个端点</span>
            <n-button v-if="hasFilters" quaternary size="small" @click="resetFilters"
              >重置</n-button
            >
          </div>
          <div v-if="loading" class="endpoint-skeleton">
            <n-skeleton v-for="index in 8" :key="index" height="64px" round />
          </div>
          <n-empty
            v-else-if="visibleOperations.length === 0"
            description="没有匹配的端点"
            class="docs-empty"
          />
          <div v-else class="endpoint-list">
            <section
              v-for="group in visibleGroups"
              :key="group.tag"
              class="endpoint-group"
              :aria-label="`标签 ${group.tag}`"
            >
              <header class="endpoint-group-header">
                <span class="endpoint-group-title">{{ group.tag }}</span>
                <span class="endpoint-group-count">{{ group.items.length }}</span>
              </header>
              <button
                v-for="operation in group.items"
                :key="operation.key"
                type="button"
                class="endpoint-item"
                :class="{ 'is-active': selectedOperation?.key === operation.key }"
                @click="selectOperation(operation)"
              >
                <n-tag :type="methodType(operation.method)" size="small" class="method-tag">
                  {{ METHOD_LABELS[operation.method] }}
                </n-tag>
                <span class="endpoint-path">{{ operation.path }}</span>
                <span class="endpoint-summary">{{ operation.summary }}</span>
              </button>
            </section>
          </div>
        </aside>

        <article v-if="selectedOperation" class="operation-panel">
          <div class="operation-heading">
            <div>
              <div class="operation-kicker">
                <n-tag :type="methodType(selectedOperation.method)" size="small">
                  {{ METHOD_LABELS[selectedOperation.method] }}
                </n-tag>
                <n-tag size="small" round>{{ selectedOperation.tag }}</n-tag>
                <n-tag v-if="selectedOperation.deprecated" type="warning" size="small"
                  >Deprecated</n-tag
                >
              </div>
              <h2>{{ selectedOperation.path }}</h2>
              <p>{{ selectedOperation.summary }}</p>
            </div>
            <n-button
              secondary
              circle
              :aria-label="`复制 ${selectedOperation.path}`"
              @click="copyPath(selectedOperation)"
            >
              <template #icon>
                <n-icon><copy-outline /></n-icon>
              </template>
            </n-button>
          </div>

          <p v-if="selectedOperation.description" class="operation-description">
            {{ selectedOperation.description }}
          </p>

          <section class="detail-section">
            <h3>
              <n-icon><document-text-outline /></n-icon>
              参数
            </h3>
            <div v-if="selectedOperation.parameters.length" class="parameter-list">
              <div
                v-for="parameter in selectedOperation.parameters"
                :key="`${parameter.in}:${parameter.name}`"
                class="parameter-row"
              >
                <div>
                  <strong>{{ parameter.name }}</strong>
                  <span>{{ parameter.in }}</span>
                </div>
                <n-tag v-if="parameter.required" type="warning" size="small">required</n-tag>
                <p>
                  {{
                    cleanDescription(parameter.description || parameter.schema?.type || "未描述")
                  }}
                </p>
              </div>
            </div>
            <p v-else class="muted-text">无参数</p>
          </section>

          <section class="detail-section">
            <h3>请求体</h3>
            <div v-if="selectedOperation.requestContent.length" class="chip-list">
              <n-tag
                v-for="contentType in selectedOperation.requestContent"
                :key="contentType"
                round
              >
                {{ contentType }}
              </n-tag>
            </div>
            <p v-else class="muted-text">无请求体</p>
          </section>

          <section class="detail-section">
            <h3>响应</h3>
            <div class="response-list">
              <div v-for="code in selectedOperation.responseCodes" :key="code" class="response-row">
                <n-tag
                  :type="
                    code.startsWith('2')
                      ? 'success'
                      : code.startsWith('4') || code.startsWith('5')
                        ? 'error'
                        : 'default'
                  "
                >
                  {{ code }}
                </n-tag>
                <span>{{ selectedOperation.responses[code]?.description || "未描述" }}</span>
              </div>
            </div>
          </section>

          <section
            v-if="selectedOperation.operationId || selectedOperation.security.length"
            class="detail-section meta-section"
          >
            <div v-if="selectedOperation.operationId">
              <span>operationId</span>
              <code>{{ selectedOperation.operationId }}</code>
            </div>
            <div>
              <span>auth</span>
              <code>{{ selectedOperation.security.length ? "required" : "public" }}</code>
            </div>
          </section>

          <section class="detail-section try-it-out-section" aria-label="在线试用">
            <h3>
              <n-icon><code-slash-outline /></n-icon>
              在线试用
            </h3>
            <p class="try-it-out-hint">
              Playground 会直接对当前端点发起请求。DELETE / POST / PUT / PATCH 会弹窗确认。 会话
              Cookie 会自动附带，Bearer API Key 会保存到当前浏览器。
            </p>
            <div class="try-it-out-auth">
              <n-input
                v-model:value="apiKey"
                type="password"
                show-password-on="click"
                placeholder="可选：Bearer API Key（POST /v1/me/api-keys 生成）"
                clearable
                @clear="clearApiKey"
              />
            </div>
            <div class="try-it-out-host">
              <Playground
                v-if="selectedOperation"
                :key="selectedOperation.key"
                :url="playgroundPayload.url"
                :method="playgroundPayload.method"
                :data="playgroundPayload.data"
                :auth="authConfig"
                :servers="playgroundServers"
                show-method
                show-url
                @before-send="handleBeforeSend"
              />
            </div>
          </section>
        </article>
      </section>
    </n-spin>
  </main>
</template>

<style>
/*
 * Map project CSS variables to vue-api-playground's --vap-* tokens.
 * Declared globally so the cascade reaches the child Playground component.
 * Dark overrides live under .app-container.dark (set by App.vue based on isDarkMode).
 */
:where(:root) {
  --vap-bg: var(--bg-card);
  --vap-bg-soft: var(--bg-base);
  --vap-border: var(--border-base);
  --vap-brand: var(--primary-color);
  --vap-text: var(--text-primary);
  --vap-text-light: var(--text-tertiary);
  --vap-surface: var(--bg-base);
  --vap-surface-border: var(--border-base);
  --vap-code-bg: var(--bg-base);
  --vap-code-text: var(--text-primary);
  --vap-success: var(--success-color);
  --vap-danger: #dc2626;
  --vap-warning: #d97706;
  --vap-info: var(--primary-color);
  --vap-radius: 8px;
  --vap-focus-ring: var(--primary-light);
  --vap-font-ui:
    "Lexend", system-ui, -apple-system, "Segoe UI", Roboto, "Helvetica Neue", sans-serif;
  --vap-font-mono: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;

  /* Method badges — keep the project's semantic method palette. */
  --vap-method-get: var(--primary-color);
  --vap-method-post: var(--success-color);
  --vap-method-put: #d97706;
  --vap-method-patch: #d97706;
  --vap-method-delete: #dc2626;
  --vap-method-head: var(--text-tertiary);
  --vap-method-options: var(--text-tertiary);
  --vap-method-trace: var(--text-tertiary);
  --vap-method-get-bg: var(--primary-light);
  --vap-method-get-text: var(--primary-active);
  --vap-method-head-bg: var(--bg-hover);
  --vap-method-head-text: var(--text-secondary);
  --vap-method-options-bg: var(--bg-hover);
  --vap-method-options-text: var(--text-secondary);
  --vap-method-trace-bg: var(--bg-hover);
  --vap-method-trace-text: var(--text-secondary);
  --vap-method-post-bg: rgba(22, 163, 74, 0.12);
  --vap-method-post-text: var(--success-color);
  --vap-method-put-bg: rgba(217, 119, 6, 0.14);
  --vap-method-put-text: #b45309;
  --vap-method-patch-bg: rgba(217, 119, 6, 0.14);
  --vap-method-patch-text: #b45309;
  --vap-method-delete-bg: rgba(220, 38, 38, 0.14);
  --vap-method-delete-text: #b91c1c;

  /* HTTP status dots. */
  --vap-status-2xx: var(--success-color);
  --vap-status-3xx: var(--primary-color);
  --vap-status-4xx: #d97706;
  --vap-status-5xx: #dc2626;

  /* JSON / syntax highlighting — readable in both themes via existing tokens. */
  --vap-syntax-string: var(--primary-active);
  --vap-syntax-number: #0e7490;
  --vap-syntax-keyword: #7c3aed;
  --vap-syntax-comment: var(--text-tertiary);
  --vap-syntax-function: var(--text-primary);
  --vap-syntax-flag: #7c3aed;
  --vap-syntax-url: var(--primary-color);
  --vap-syntax-identifier: var(--text-primary);
  --vap-syntax-punct: var(--text-tertiary);
}

:where(.dark, .app-container.dark) {
  --vap-bg: var(--bg-card);
  --vap-bg-soft: var(--bg-base);
  --vap-border: var(--border-base);
  --vap-surface: var(--bg-base);
  --vap-surface-border: var(--border-base);
  --vap-text: var(--text-primary);
  --vap-text-light: var(--text-tertiary);
  --vap-code-bg: rgba(15, 23, 42, 0.7);
  --vap-code-text: var(--text-primary);
  --vap-success: #4ade80;
  --vap-danger: #f87171;
  --vap-warning: #fbbf24;
  --vap-info: #93c5fd;
  --vap-focus-ring: rgba(96, 165, 250, 0.35);

  --vap-syntax-string: #ce9178;
  --vap-syntax-number: #b5cea8;
  --vap-syntax-keyword: #c586c0;
  --vap-syntax-comment: #6a9955;
  --vap-syntax-function: #dcdcaa;
  --vap-syntax-flag: #c586c0;
  --vap-syntax-url: #4ec9b0;
  --vap-syntax-identifier: var(--text-primary);
  --vap-syntax-punct: var(--text-tertiary);
}
</style>

<style scoped>
.docs-page {
  min-height: 100vh;
  color: var(--text-primary);
  background: var(--bg-base);
}

.docs-topbar {
  position: sticky;
  top: 0;
  z-index: 20;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  min-height: 52px;
  padding: 8px clamp(14px, 3vw, 36px);
  background: var(--sticky-bg);
  border-bottom: 1px solid var(--border-base);
  backdrop-filter: blur(18px);
}

.docs-nav-left,
.docs-actions,
.docs-brand,
.operation-kicker,
.detail-section h3,
.chip-list,
.response-row,
.meta-section > div {
  display: flex;
  align-items: center;
}

.docs-nav-left,
.docs-actions {
  gap: 12px;
}

.docs-brand {
  min-width: 0;
  gap: 10px;
}

.docs-logo {
  width: 30px;
  height: 30px;
  border-radius: 6px;
  object-fit: contain;
}

.docs-brand-copy {
  min-width: 0;
  display: grid;
  gap: 2px;
}

.docs-brand-copy h1,
.docs-brand-copy span,
.endpoint-path,
.endpoint-summary {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.docs-brand-copy h1 {
  margin: 0;
  max-width: 180px;
  color: var(--text-primary);
  font-size: 14px;
}

.docs-brand-copy span {
  max-width: min(58vw, 680px);
  color: var(--text-tertiary);
  font-size: 12px;
}

.docs-toolbar {
  display: grid;
  grid-template-columns: minmax(240px, 1fr) 160px 180px auto;
  gap: 12px;
  padding: 12px clamp(14px, 3vw, 36px);
  border-bottom: 1px solid var(--border-base);
  background: var(--bg-card);
}

.docs-search,
.docs-select {
  min-width: 0;
}

.docs-alert {
  margin: 12px clamp(14px, 3vw, 36px) 0;
}

.docs-content {
  display: grid;
  grid-template-columns: minmax(280px, 380px) minmax(0, 1fr);
  gap: 16px;
  padding: 14px clamp(14px, 3vw, 36px) 36px;
}

.endpoint-panel,
.operation-panel {
  min-width: 0;
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: var(--bg-card);
  box-shadow: var(--shadow-sm);
}

.endpoint-panel {
  align-self: start;
  position: sticky;
  top: 68px;
  max-height: calc(100vh - 82px);
  overflow: hidden;
}

.panel-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 14px;
  border-bottom: 1px solid var(--border-base);
  color: var(--text-secondary);
  font-weight: 600;
}

.endpoint-list,
.endpoint-skeleton {
  display: grid;
  gap: 8px;
  max-height: calc(100vh - 138px);
  overflow: auto;
  padding: 10px;
}

.endpoint-item {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 8px 10px;
  width: 100%;
  min-height: 74px;
  padding: 12px;
  text-align: left;
  color: var(--text-primary);
  background: transparent;
  border: 1px solid transparent;
  border-radius: 8px;
  cursor: pointer;
}

.endpoint-item:hover,
.endpoint-item.is-active {
  background: var(--bg-hover);
  border-color: var(--border-hover);
}

.method-tag {
  justify-self: start;
  font-weight: 700;
}

.endpoint-path {
  align-self: center;
  font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
  font-size: 13px;
}

.endpoint-summary {
  grid-column: 1 / -1;
  color: var(--text-tertiary);
  font-size: 13px;
}

.operation-panel {
  padding: clamp(18px, 3vw, 28px);
}

.operation-heading {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 18px;
  padding-bottom: 18px;
  border-bottom: 1px solid var(--border-base);
}

.operation-kicker {
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.operation-heading h2 {
  margin: 0;
  color: var(--text-primary);
  overflow-wrap: anywhere;
  font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
  font-size: 24px;
  line-height: 1.3;
  letter-spacing: 0;
}

.operation-heading p {
  margin: 10px 0 0;
  color: var(--text-secondary);
  font-size: 15px;
}

.operation-description {
  margin: 18px 0 0;
  padding: 14px 16px;
  color: var(--text-secondary);
  line-height: 1.75;
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: var(--bg-base);
}

.detail-section {
  margin-top: 22px;
}

.detail-section h3 {
  gap: 8px;
  margin: 0 0 12px;
  color: var(--text-primary);
  font-size: 16px;
  letter-spacing: 0;
}

.parameter-list,
.response-list {
  display: grid;
  gap: 10px;
}

.parameter-row,
.response-row,
.meta-section > div {
  min-width: 0;
  padding: 12px;
  border: 1px solid var(--border-base);
  border-radius: 8px;
  background: var(--bg-base);
}

.parameter-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: 8px 12px;
}

.parameter-row div {
  min-width: 0;
  display: flex;
  align-items: baseline;
  gap: 8px;
}

.parameter-row strong {
  color: var(--text-primary);
  overflow-wrap: anywhere;
  font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
}

.parameter-row span,
.meta-section span {
  color: var(--text-tertiary);
  font-size: 12px;
}

.parameter-row p {
  grid-column: 1 / -1;
  margin: 0;
  color: var(--text-secondary);
  line-height: 1.6;
}

.chip-list {
  flex-wrap: wrap;
  gap: 8px;
}

.response-row {
  gap: 12px;
}

.response-row span {
  min-width: 0;
  color: var(--text-secondary);
  overflow-wrap: anywhere;
}

.meta-section {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}

.meta-section > div {
  justify-content: space-between;
  gap: 12px;
}

.meta-section code {
  min-width: 0;
  color: var(--text-primary);
  overflow-wrap: anywhere;
  font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;
}

.muted-text,
.docs-empty {
  color: var(--text-tertiary);
}

.muted-text {
  margin: 0;
}

@media (max-width: 980px) {
  .docs-content,
  .docs-toolbar {
    grid-template-columns: 1fr;
  }

  .endpoint-panel {
    position: static;
    max-height: none;
  }

  .endpoint-list,
  .endpoint-skeleton {
    max-height: 380px;
  }
}

@media (max-width: 640px) {
  .docs-topbar {
    gap: 10px;
  }

  .docs-actions {
    flex: 0 0 auto;
  }

  .docs-brand-copy h1 {
    max-width: 120px;
  }

  .docs-brand-copy span {
    display: none;
  }

  .meta-section {
    grid-template-columns: 1fr;
  }

  .operation-heading {
    align-items: stretch;
    flex-direction: column;
  }

  .operation-heading h2 {
    font-size: 19px;
  }
}
.endpoint-alert {
  padding: 12px clamp(14px, 3vw, 36px) 0;
}

.endpoint-alert--collapsed {
  display: flex;
  justify-content: flex-end;
}

.endpoint-alert-restore {
  width: 34px;
  height: 34px;
}

.endpoint-alert-body {
  display: grid;
  gap: 10px;
}

.endpoint-alert-copy {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13px;
  line-height: 1.6;
}

.endpoint-alert-links {
  display: grid;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.endpoint-alert-links li {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--text-secondary);
  font-family: ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace;
  font-size: 13px;
  overflow-wrap: anywhere;
}

.endpoint-alert-links a {
  color: var(--primary-color);
  text-decoration: none;
}

.endpoint-alert-links a:hover {
  text-decoration: underline;
}

.endpoint-alert-copy-btn {
  justify-self: start;
}

.endpoint-group {
  display: grid;
  gap: 6px;
}

.endpoint-group + .endpoint-group {
  margin-top: 4px;
  padding-top: 8px;
  border-top: 1px dashed var(--border-base);
}

.endpoint-group-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 4px 4px 2px;
  color: var(--text-tertiary);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.04em;
  text-transform: uppercase;
}

.endpoint-group-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--bg-hover);
  color: var(--text-secondary);
  font-size: 11px;
  font-weight: 600;
}

.try-it-out-section .try-it-out-hint {
  margin: 0 0 12px;
  padding: 10px 12px;
  color: var(--text-secondary);
  font-size: 13px;
  line-height: 1.6;
  border: 1px dashed var(--border-base);
  border-radius: 8px;
  background: var(--bg-base);
}

.try-it-out-section .try-it-out-auth {
  margin-bottom: 12px;
}

.try-it-out-host {
  border: 1px solid var(--border-base);
  border-radius: 8px;
  padding: 12px;
  background: var(--bg-base);
}

.try-it-out-host :deep(.vap-playground) {
  background: transparent;
}
</style>
