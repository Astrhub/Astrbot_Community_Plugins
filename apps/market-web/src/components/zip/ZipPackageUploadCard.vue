<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from "vue";
import { NAlert, NButton, NCard, NDynamicTags, NInput, NSelect, NTag } from "naive-ui";
import { CloudUploadOutline, DownloadOutline, RefreshOutline } from "@vicons/ionicons5";
import type { PluginCategory } from "@/types";
import type { ZipPrecheckIssue, ZipPrecheckReport } from "@/schemas/artifacts";
import {
  downloadZipFile,
  flattenZipWrapper,
  parseZipMetadataDraft,
  precheckZipPackage,
  rewriteZipMetadata,
  updateZipMetadata,
  zipMetadataDraft,
  ZIP_PLUGIN_CATEGORIES,
  type ZipMetadataDraft,
  type ZipPrecheckOptions,
} from "@/utils/zipPluginPrecheck";

const props = withDefaults(
  defineProps<{
    mode: "create-zip" | "upload-artifact" | "rereview-upload";
    hostingMode?: "git" | "zip";
    pluginId?: string;
    expectedName?: string;
    expectedAuthor?: string;
    expectedRepo?: string;
    maxPluginTags?: number;
    maxUploadBytes?: number;
    maxUnpackedBytes?: number;
    disabled?: boolean;
    submitLabel?: string;
    submitting?: boolean;
    serverPrecheck?: (file: File) => Promise<ZipPrecheckReport>;
    serverError?: unknown;
  }>(),
  { hostingMode: "zip", maxPluginTags: 20, submitLabel: "提交 ZIP", submitting: false },
);

const emit = defineEmits<{
  fileUpdated: [file: File];
  ready: [ready: boolean, report: ZipPrecheckReport | null];
  resetIdempotencyKey: [];
  submit: [file: File, report: ZipPrecheckReport];
}>();

const file = shallowRef<File | null>(null);
const report = shallowRef<ZipPrecheckReport | null>(null);
const loading = shallowRef(false);
const error = shallowRef("");
const editing = shallowRef(false);
const yamlMode = shallowRef(false);
const yamlText = shallowRef("");
const form = ref<ZipMetadataDraft | null>(null);
const formBaseline = shallowRef("null");
const savedText = shallowRef("");
const yamlError = shallowRef("");
const rewrittenFile = shallowRef<File | null>(null);
let operationSeq = 0;
let submittedSeq = -1;
const inputKey = shallowRef(0);
const dragActive = shallowRef(false);

const options = computed<ZipPrecheckOptions>(() => ({
  hostingMode: props.hostingMode,
  expectedName: props.expectedName,
  expectedAuthor: props.hostingMode === "zip" ? props.expectedAuthor : undefined,
  expectedRepo: props.expectedRepo,
  maxPluginTags: props.maxPluginTags,
  maxUploadBytes: props.maxUploadBytes,
  maxUnpackedBytes: props.maxUnpackedBytes,
}));
const blocked = computed(() => Boolean(props.disabled || loading.value || props.submitting));
const reviewing = shallowRef(false);
const editLocked = computed(
  () => props.disabled || props.submitting || (loading.value && !reviewing.value),
);
const formChanged = computed(() => JSON.stringify(form.value) !== formBaseline.value);
const dirty = computed(() => yamlText.value !== savedText.value || formChanged.value);
const canSubmit = computed(() =>
  Boolean(file.value && report.value?.valid && !dirty.value && !blocked.value),
);
const canDownload = computed(
  () => rewrittenFile.value !== null && rewrittenFile.value === file.value && canSubmit.value,
);
const archiveBlocked = computed(() =>
  report.value?.issues.some(
    (item) =>
      item.severity === "error" &&
      (item.category === "archive" || item.code === "metadata_too_large"),
  ),
);
const categoryOptions = ZIP_PLUGIN_CATEGORIES.map((value) => ({
  label: value,
  value,
})) satisfies Array<{ label: PluginCategory | "other"; value: string }>;

watch([canSubmit, report], ([ready, current]) => emit("ready", ready, current));
watch([options, () => props.pluginId, () => props.mode], () => {
  operationSeq++;
  reviewing.value = false;
  loading.value = false;
  file.value = null;
  rewrittenFile.value = null;
  report.value = null;
  error.value = "";
  editing.value = false;
  resetDraft(null);
});
onBeforeUnmount(() => {
  operationSeq++;
});

function setForm(draft: ZipMetadataDraft | null) {
  form.value = draft;
  formBaseline.value = JSON.stringify(draft);
}

function resetDraft(current: ZipPrecheckReport | null) {
  savedText.value = current?.metadata_raw_text ?? "";
  yamlText.value = savedText.value;
  yamlError.value = "";
  setForm(current?.metadata ? zipMetadataDraft(current.metadata) : null);
  yamlMode.value = !form.value;
  if (current?.structure.metadata_file && !form.value && !archiveBlocked.value) {
    editing.value = true;
    yamlError.value =
      current.issues.find((item) => item.category === "metadata")?.message ?? "请先修复 YAML";
  }
}

function editYaml(text: string) {
  yamlText.value = text;
  try {
    setForm(parseZipMetadataDraft(text));
    yamlError.value = "";
  } catch (reason) {
    setForm(null);
    yamlError.value = reason instanceof Error ? reason.message : "请先修复 YAML";
  }
}

function draftText(): string {
  return formChanged.value && form.value
    ? updateZipMetadata(yamlText.value, form.value)
    : yamlText.value;
}

function switchMode(source: boolean) {
  if (source === yamlMode.value || blocked.value) return;
  if (!source && !form.value) {
    yamlError.value ||= "请先修复 YAML";
    return;
  }
  if (source) {
    try {
      editYaml(draftText());
    } catch (reason) {
      error.value = reason instanceof Error ? reason.message : "无法更新 YAML";
      return;
    }
  }
  yamlMode.value = source;
}

function acceptFile(current: File, result: ZipPrecheckReport, rewritten: boolean) {
  file.value = current;
  rewrittenFile.value = rewritten ? current : null;
  report.value = result;
  resetDraft(result);
  emit("fileUpdated", current);
  if (rewritten) emit("resetIdempotencyKey");
}

async function inspect(currentFile: File) {
  if (blocked.value) return;
  const seq = ++operationSeq;
  emit("resetIdempotencyKey");
  file.value = currentFile;
  report.value = null;
  rewrittenFile.value = null;
  error.value = "";
  loading.value = true;
  editing.value = false;
  resetDraft(null);
  inputKey.value++;
  try {
    const result = await precheckZipPackage(currentFile, options.value);
    if (seq !== operationSeq) return;
    acceptFile(currentFile, result, false);
  } catch (reason) {
    if (seq !== operationSeq) return;
    error.value = reason instanceof Error ? reason.message : "ZIP 预检失败";
  } finally {
    if (seq === operationSeq) loading.value = false;
  }
}

function chooseFile(event: Event) {
  const selected = (event.target as HTMLInputElement).files?.[0];
  if (selected) void inspect(selected);
}

function dropFile(event: DragEvent) {
  dragActive.value = false;
  const dropped = event.dataTransfer?.files?.[0];
  if (dropped) void inspect(dropped);
}

async function applyRewrite(flatten = false) {
  const currentFile = file.value;
  if (!currentFile || blocked.value || archiveBlocked.value) return;
  if (
    flatten
      ? dirty.value || !report.value?.structure.detected_wrapper_dir
      : !form.value || !dirty.value
  )
    return;
  const seq = ++operationSeq;
  loading.value = true;
  error.value = "";
  try {
    const result = flatten
      ? await flattenZipWrapper(currentFile, options.value)
      : await rewriteZipMetadata(currentFile, draftText(), options.value);
    if (seq !== operationSeq) return;
    acceptFile(result.file, result.report, true);
  } catch (reason) {
    if (seq !== operationSeq) return;
    error.value = reason instanceof Error ? reason.message : "ZIP 回写失败";
  } finally {
    if (seq === operationSeq) loading.value = false;
  }
}

function downloadCurrent() {
  if (canDownload.value && rewrittenFile.value) downloadZipFile(rewrittenFile.value);
}

function issueLocation(item: ZipPrecheckIssue): string {
  return [item.path, item.field].filter(Boolean).join(" · ");
}

function applyServerDiagnostics(reason: unknown): void {
  const diagnostics = reason as {
    issues?: ZipPrecheckIssue[];
    structure?: ZipPrecheckReport["structure"];
  };
  if (!report.value || !diagnostics?.issues || !diagnostics.structure) return;
  report.value = {
    ...report.value,
    valid: false,
    issues: diagnostics.issues,
    structure: diagnostics.structure,
  };
}

watch(
  () => props.serverError,
  (reason) => {
    if (!reason || submittedSeq !== operationSeq) return;
    applyServerDiagnostics(reason);
    error.value = reason instanceof Error ? reason.message : "服务端 ZIP 复核失败";
  },
);

async function submitPackage() {
  const currentFile = file.value;
  if (!currentFile || !canSubmit.value) return;
  const seq = ++operationSeq;
  loading.value = true;
  reviewing.value = true;
  error.value = "";
  try {
    const authoritative = props.serverPrecheck
      ? await props.serverPrecheck(currentFile)
      : report.value;
    if (seq !== operationSeq || !authoritative) return;
    report.value = authoritative;
    if (!authoritative.valid || dirty.value || props.disabled || props.submitting) return;
    submittedSeq = seq;
    emit("submit", currentFile, authoritative);
  } catch (reason) {
    if (seq !== operationSeq) return;
    applyServerDiagnostics(reason);
    error.value = reason instanceof Error ? reason.message : "服务端 ZIP 复核失败";
  } finally {
    if (seq === operationSeq) {
      loading.value = false;
      reviewing.value = false;
    }
  }
}
</script>

<template>
  <NCard class="zip-upload-card" size="small" title="ZIP 插件包预检">
    <NAlert
      v-if="hostingMode === 'zip'"
      type="info"
      :bordered="false"
      class="zip-upload-card__notice"
    >
      纯 ZIP 托管不绑定 Git 仓库，社区源 CDN 会固定开启；后续更新请继续上传 ZIP。
    </NAlert>
    <label
      class="zip-upload-card__dropzone"
      :class="{ 'zip-upload-card__dropzone--active': dragActive }"
      @dragover.prevent="dragActive = !blocked"
      @dragleave.prevent="dragActive = false"
      @drop.prevent="dropFile"
    >
      <CloudUploadOutline class="zip-upload-card__icon" />
      <strong>{{ file?.name || "拖入 ZIP 文件，或点击选择" }}</strong>
      <span>浏览器会先检查目录结构和 metadata.yaml，再允许提交。</span>
      <input
        :key="inputKey"
        type="file"
        :aria-label="mode === 'rereview-upload' ? '选择新 ZIP 重审包' : '选择 ZIP 插件包'"
        accept=".zip,application/zip"
        :disabled="blocked"
        @change="chooseFile"
      />
    </label>
    <NAlert v-if="error" type="error" :bordered="false">{{ error }}</NAlert>
    <template v-if="report">
      <div class="zip-upload-card__summary">
        <NTag :type="report.valid ? 'success' : 'error'">
          {{ report.valid ? "本地预检通过" : "存在阻断问题" }}
        </NTag>
        <span>{{ report.structure.file_count }} 个文件</span>
        <span>{{ report.structure.unpacked_bytes }} bytes 解压体积</span>
        <span>{{ report.structure.metadata_file || "缺少 metadata.yaml" }}</span>
        <span>{{ report.structure.has_root_main_py ? "main.py 已找到" : "缺少 main.py" }}</span>
      </div>
      <NAlert v-if="report.structure.detected_wrapper_dir" type="warning" :bordered="false">
        检测到外层目录 {{ report.structure.detected_wrapper_dir }}。
        <NButton
          text
          type="warning"
          :disabled="blocked || dirty || archiveBlocked"
          @click="applyRewrite(true)"
          >一键平铺根目录</NButton
        >
      </NAlert>
      <div v-if="report.issues.length" class="zip-upload-card__issues">
        <NAlert
          v-for="(item, index) in report.issues"
          :key="`${item.code}:${item.path || ''}:${item.field || ''}:${index}`"
          :type="item.severity"
          :bordered="false"
        >
          <strong>{{ item.code }}</strong
          ><span v-if="issueLocation(item)">（{{ issueLocation(item) }}）</span>：{{ item.message }}
          <small v-if="item.hint">{{ item.hint }}</small>
        </NAlert>
      </div>
      <NAlert v-if="dirty" type="warning" :bordered="false">请先点击应用修改并重新打包 ZIP</NAlert>
      <div class="zip-upload-card__actions">
        <NButton
          secondary
          :disabled="blocked || archiveBlocked || !!report.structure.detected_wrapper_dir"
          @click="editing = true"
        >
          <template #icon><RefreshOutline /></template>在线编辑 metadata.yaml
        </NButton>
        <NButton secondary :disabled="!canDownload" @click="downloadCurrent">
          <template #icon><DownloadOutline /></template>下载修正版 ZIP
        </NButton>
        <NButton
          v-if="report.valid"
          type="primary"
          :loading="loading || submitting"
          :disabled="!canSubmit"
          @click="submitPackage"
        >
          {{ submitLabel }}
        </NButton>
      </div>
      <div v-if="editing" class="zip-upload-card__editor">
        <div class="zip-upload-card__editor-tabs">
          <NButton
            size="small"
            :disabled="blocked"
            :type="!yamlMode ? 'primary' : 'default'"
            @click="switchMode(false)"
            >结构化表单</NButton
          >
          <NButton
            size="small"
            :disabled="blocked"
            :type="yamlMode ? 'primary' : 'default'"
            @click="switchMode(true)"
            >原始 YAML</NButton
          >
        </div>
        <NAlert v-if="yamlError" type="error" :bordered="false"
          >请先修复 YAML：{{ yamlError }}</NAlert
        >
        <NInput
          v-if="yamlMode"
          :value="yamlText"
          type="textarea"
          :disabled="editLocked"
          :autosize="{ minRows: 10, maxRows: 28 }"
          @update:value="editYaml"
        />
        <div v-else-if="form" class="zip-upload-card__form">
          <NInput
            v-model:value="form.name"
            placeholder="name"
            :disabled="editLocked || Boolean(expectedName)"
          />
          <NInput
            v-model:value="form.display_name"
            :disabled="editLocked"
            placeholder="display_name"
          />
          <NInput
            v-model:value="form.desc"
            :disabled="editLocked"
            type="textarea"
            placeholder="desc"
          />
          <NInput v-model:value="form.short_desc" :disabled="editLocked" placeholder="short_desc" />
          <NInput v-model:value="form.version" :disabled="editLocked" placeholder="version" />
          <NInput
            v-model:value="form.author"
            placeholder="author"
            :disabled="editLocked || Boolean(expectedAuthor)"
          />
          <NInput
            v-model:value="form.repo"
            :disabled="editLocked"
            placeholder="repo（纯 ZIP 可留空）"
          />
          <NSelect
            v-model:value="form.category"
            :disabled="editLocked"
            :options="categoryOptions"
            clearable
            placeholder="category"
          />
          <NDynamicTags v-model:value="form.tags" :disabled="editLocked" />
          <NInput
            v-model:value="form.astrbot_version"
            :disabled="editLocked"
            placeholder="astrbot_version"
          />
          <NInput
            v-model:value="form.social_link"
            :disabled="editLocked"
            placeholder="social_link"
          />
        </div>
        <NButton
          type="primary"
          :loading="loading"
          :disabled="blocked || !dirty || !form || archiveBlocked"
          @click="applyRewrite()"
        >
          应用修改并重新打包 ZIP
        </NButton>
      </div>
      <NAlert
        v-if="!report.valid"
        type="error"
        :bordered="false"
        class="zip-upload-card__submit-hint"
      >
        解决上面的阻断问题后才能提交。
      </NAlert>
    </template>
  </NCard>
</template>

<style scoped>
.zip-upload-card {
  margin-top: 12px;
}
.zip-upload-card__notice,
.zip-upload-card__submit-hint {
  margin-bottom: 12px;
}
.zip-upload-card__dropzone {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 6px;
  padding: 28px 16px;
  border: 1px dashed var(--border-base);
  border-radius: 8px;
  cursor: pointer;
  color: var(--text-secondary);
  text-align: center;
}
.zip-upload-card__dropzone--active {
  border-color: var(--primary-color);
  background: var(--hover-color);
}
.zip-upload-card__dropzone input {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
}
.zip-upload-card__icon {
  width: 28px;
  height: 28px;
  color: var(--primary-color);
}
.zip-upload-card__summary,
.zip-upload-card__actions,
.zip-upload-card__editor-tabs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 12px;
}
.zip-upload-card__summary {
  color: var(--text-secondary);
  font-size: 13px;
}
.zip-upload-card__issues {
  display: grid;
  gap: 8px;
  margin-top: 12px;
}
.zip-upload-card__issues small {
  display: block;
  margin-top: 4px;
}
.zip-upload-card__editor {
  display: grid;
  gap: 10px;
  margin-top: 14px;
}
.zip-upload-card__form {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
.zip-upload-card__form :deep(.n-input:nth-child(3)) {
  grid-column: span 2;
}
@media (max-width: 640px) {
  .zip-upload-card__form {
    grid-template-columns: 1fr;
  }
  .zip-upload-card__form :deep(.n-input:nth-child(3)) {
    grid-column: auto;
  }
}
</style>
